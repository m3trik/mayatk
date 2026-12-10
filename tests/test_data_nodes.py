# !/usr/bin/python
# coding=utf-8
"""Tests for ``DataNodes`` -- the Maya scene store behind ``ptk.SceneStoreBase``.

Covers the carrier lifecycle (creation, idempotency, protection, the keep-alive
input), the store contract (``read`` / ``write`` / ``values`` per scope and
the inherited ``dump``), and the record layer on top of it.
"""

import json
import os
import pathlib
import unittest
from unittest import mock

try:
    import maya.cmds as cmds
except ImportError:
    cmds = None

import pythontk as ptk
from base_test import MayaTkTestCase
from mayatk.core_utils._core_utils import CoreUtils
from mayatk.node_utils.data_nodes import DataNodes

PRIVATE, DELIVERABLE = ptk.Scope.PRIVATE, ptk.Scope.DELIVERABLE


# -- ensure_internal ------------------------------------------------------------


class TestEnsureInternal(MayaTkTestCase):
    """DataNodes.ensure_internal() creates and returns the network node."""

    def test_creates_network_node(self):
        node = DataNodes.ensure_internal()
        self.assertTrue(cmds.objExists(DataNodes.INTERNAL))
        self.assertEqual(cmds.nodeType(str(node)), "network")

    def test_idempotent(self):
        self.assertEqual(DataNodes.ensure_internal(), DataNodes.ensure_internal())

    def test_name_is_locked(self):
        DataNodes.ensure_internal()
        self.assertTrue(cmds.lockNode(DataNodes.INTERNAL, q=True, lockName=True)[0])

    def test_node_is_not_fully_locked(self):
        DataNodes.ensure_internal()
        self.assertFalse(cmds.lockNode(DataNodes.INTERNAL, q=True, lock=True)[0])

    def test_migrates_fully_locked_node(self):
        node = cmds.createNode("network", name=DataNodes.INTERNAL)
        cmds.lockNode(str(node), lock=True)
        result = DataNodes.ensure_internal()
        self.assertFalse(cmds.lockNode(str(result), q=True, lock=True)[0])

    def test_an_undo_never_deletes_the_carrier_with_other_records(self):
        """The carrier is bookkeeping, created outside the undo queue. A tool
        that first touched ``data_internal`` inside its own undo chunk used to
        own the node's lifetime: undoing that chunk deleted it with every record
        written outside the queue since (measured 2026-09-15).
        Added: 2026-09-15
        """
        cmds.undoInfo(state=True, infinity=True)
        self.assertFalse(cmds.objExists(DataNodes.INTERNAL))
        with CoreUtils.undo_chunk("Tool Edit"):
            DataNodes.write(PRIVATE, "tool_record", "tool")
        with CoreUtils.undo_disabled():
            DataNodes.write(PRIVATE, "shot_store", "shots")
        cmds.undo()
        self.assertEqual(DataNodes.read(PRIVATE, "shot_store"), "shots")
        self.assertIsNone(DataNodes.read(PRIVATE, "tool_record"))
        cmds.redo()
        self.assertEqual(DataNodes.read(PRIVATE, "tool_record"), "tool")

    def test_deleting_the_only_keyed_curve_does_not_delete_the_carrier(self):
        """Maya deletes a network node when the source of its ONLY input is
        deleted. A keyed audio-track enum whose animCurve was the carrier's
        sole input took the carrier -- and every record on it -- with it when
        that curve was cut (measured 2026-09-18, fresh mayapy 2025). The
        keep-alive input from ``time1`` makes the rule unreachable.
        Added: 2026-09-18
        """
        node = DataNodes.ensure_internal()
        DataNodes.write(PRIVATE, "shot_store", '{"shots": []}')
        cmds.addAttr(
            node,
            longName="audio_clip_probe",
            attributeType="enum",
            enumName="off:on",
            keyable=True,
        )
        cmds.setKeyframe(node, attribute="audio_clip_probe", time=1, value=1)
        curves = cmds.listConnections(f"{node}.audio_clip_probe", type="animCurve")
        self.assertTrue(curves, "the probe must be keyed through an animCurve")
        cmds.delete(curves)
        self.assertTrue(cmds.objExists(DataNodes.INTERNAL), "carrier survived")
        self.assertEqual(DataNodes.read(PRIVATE, "shot_store"), '{"shots": []}')

    def test_keep_alive_is_hidden_from_the_store(self):
        DataNodes.ensure_internal()
        self.assertNotIn(DataNodes._KEEP_ALIVE_ATTR, DataNodes.values(PRIVATE))
        self.assertEqual(DataNodes.dump()[DataNodes.INTERNAL], {})


# -- ensure_export --------------------------------------------------------------


class TestEnsureExport(MayaTkTestCase):
    """DataNodes.ensure_export() creates and returns the locked transform."""

    def test_creates_transform(self):
        node = DataNodes.ensure_export()
        self.assertTrue(cmds.objExists(DataNodes.EXPORT))
        self.assertEqual(cmds.nodeType(str(node)), "transform")

    def test_idempotent(self):
        self.assertEqual(DataNodes.ensure_export(), DataNodes.ensure_export())

    def test_creating_either_carrier_keeps_the_selection(self):
        """A record written mid-tool creates its carrier; the carrier is
        bookkeeping and must not become the user's selection (``cmds.group``
        selected the new transform)."""
        cube = cmds.polyCube(name="picked")[0]
        cmds.select(cube, replace=True)
        DataNodes.ensure_export()
        DataNodes.ensure_internal()
        self.assertEqual(cmds.ls(selection=True), [cube])

    def test_has_stamped_locator_shape(self):
        DataNodes.ensure_export()
        shapes = cmds.listRelatives(DataNodes.EXPORT, shapes=True) or []
        self.assertTrue(shapes, "Should have a locator shape")
        self.assertEqual(cmds.nodeType(shapes[0]), "locator")
        self.assertTrue(
            cmds.attributeQuery(DataNodes._LOCATOR_ATTR, node=shapes[0], exists=True)
        )

    def test_transform_channels_locked(self):
        DataNodes.ensure_export()
        for attr in ("tx", "ty", "tz", "rx", "ry", "rz", "sx", "sy", "sz"):
            self.assertTrue(cmds.getAttr(f"{DataNodes.EXPORT}.{attr}", lock=True), attr)

    def test_name_is_locked(self):
        DataNodes.ensure_export()
        self.assertTrue(cmds.lockNode(DataNodes.EXPORT, q=True, lockName=True)[0])

    def test_hidden_in_outliner(self):
        DataNodes.ensure_export()
        self.assertTrue(cmds.getAttr(f"{DataNodes.EXPORT}.hiddenInOutliner"))
        for shape in cmds.listRelatives(DataNodes.EXPORT, shapes=True) or []:
            self.assertTrue(cmds.getAttr(f"{shape}.hiddenInOutliner"), shape)

    def test_heals_unprotected_existing_node(self):
        """A pre-existing plain transform (hand-authored or imported) heals to
        the full protection contract on ensure."""
        cmds.group(empty=True, name=DataNodes.EXPORT)
        cmds.setAttr(f"{DataNodes.EXPORT}.hiddenInOutliner", 0)
        DataNodes.ensure_export()
        shapes = cmds.listRelatives(DataNodes.EXPORT, shapes=True) or []
        self.assertTrue(shapes, "Heal should add the protective locator shape")
        self.assertTrue(cmds.getAttr(f"{DataNodes.EXPORT}.hiddenInOutliner"))
        self.assertTrue(cmds.lockNode(DataNodes.EXPORT, q=True, lockName=True)[0])

    def test_migrates_fully_locked_node(self):
        node = cmds.group(empty=True, name=DataNodes.EXPORT)
        cmds.lockNode(str(node), lock=True)
        DataNodes.ensure_export()
        self.assertFalse(cmds.lockNode(DataNodes.EXPORT, q=True, lock=True)[0])
        DataNodes.write(DELIVERABLE, "probe_channel", "writable")
        self.assertEqual(DataNodes.read(DELIVERABLE, "probe_channel"), "writable")

    def test_a_nested_carrier_is_its_modules_and_the_scenes_is_made_at_the_root(self):
        """The scene's carrier is the root-level ``data_export``: one under a
        group is a grouped module's own, never adopted, written over or
        deleted (measured 2026-11-08: an export wrote the scene's records onto
        ``|Module|data_export`` and deleted it after the write)."""
        grp = cmds.group(empty=True, name="imported_grp")
        nested = cmds.ls(
            cmds.createNode("transform", name=DataNodes.EXPORT, parent=grp), long=True
        )[0]
        cmds.addAttr(nested, longName="probe", dataType="string")
        cmds.setAttr(f"{nested}.probe", "module", type="string")
        self.assertIsNone(DataNodes.get_export_node(create=False))
        self.assertIsNone(DataNodes.read(DELIVERABLE, "probe"))
        node = DataNodes.ensure_export()
        self.assertEqual(cmds.ls(node, long=True), ["|data_export"])
        DataNodes.write(DELIVERABLE, "probe", "scene")
        self.assertEqual(cmds.getAttr("|data_export.probe"), "scene")
        self.assertEqual(cmds.getAttr(f"{nested}.probe"), "module")
        DataNodes.write(DELIVERABLE, "probe", "")
        self.assertTrue(DataNodes.discard_if_empty(DELIVERABLE))
        self.assertEqual(cmds.ls(DataNodes.EXPORT, long=True), [nested])
        self.assertFalse(DataNodes.discard_if_empty(DELIVERABLE))
        self.assertEqual(cmds.getAttr(f"{nested}.probe"), "module")

    def test_hidden_carrier_still_exportable(self):
        DataNodes.write(DELIVERABLE, "probe_channel", "payload")
        self.assertEqual(cmds.ls(DataNodes.EXPORT), [DataNodes.EXPORT])
        cmds.select(DataNodes.EXPORT, replace=True)
        self.assertIn(DataNodes.EXPORT, cmds.ls(selection=True))


# -- node access ------------------------------------------------------------------


class TestGetNode(MayaTkTestCase):
    def test_no_create_returns_none_on_empty_scene(self):
        self.assertIsNone(DataNodes.get_internal_node(create=False))
        self.assertIsNone(DataNodes.get_export_node(create=False))
        self.assertFalse(cmds.objExists(DataNodes.INTERNAL))
        self.assertFalse(cmds.objExists(DataNodes.EXPORT))

    def test_create_delegates_to_ensure(self):
        self.assertEqual(DataNodes.get_internal_node(), DataNodes.INTERNAL)
        self.assertEqual(DataNodes.get_export_node(), DataNodes.EXPORT)

    def test_no_create_resolves_duplicate_to_root(self):
        DataNodes.ensure_export()
        grp = cmds.group(empty=True, name="imported_grp")
        cmds.createNode("transform", name=DataNodes.EXPORT, parent=grp)
        node = DataNodes.get_export_node(create=False)
        self.assertEqual(cmds.ls(node, long=True), ["|data_export"])


class TestGetExportNodes(MayaTkTestCase):
    """EVERY carrier, including a reference's namespaced one."""

    def test_empty_scene_has_none(self):
        self.assertEqual(DataNodes.get_export_nodes(), [])

    def test_finds_the_namespaced_carrier_a_reference_brings(self):
        DataNodes.ensure_export()
        cmds.namespace(add="MODULE")
        cmds.createNode("transform", name="MODULE:data_export")
        self.assertEqual(
            DataNodes.get_export_nodes(), ["|data_export", "|MODULE:data_export"]
        )
        self.assertEqual(DataNodes.get_export_node(create=False), DataNodes.EXPORT)

    def test_does_not_match_the_locator_shape(self):
        DataNodes.ensure_export()
        for node in DataNodes.get_export_nodes():
            self.assertEqual(cmds.nodeType(node), "transform")

    def test_dump_export_nodes_reads_every_carrier(self):
        """The plural dump: one entry per shipped carrier -- the namespaced one
        ``dump`` cannot see included -- decoded, cleared channels skipped."""
        self.assertEqual(DataNodes.dump_export_nodes(), {})
        DataNodes.write(ptk.Scope.DELIVERABLE, "own", '{"a": [1, 2]}')
        DataNodes.write(ptk.Scope.DELIVERABLE, "cleared", "x")
        DataNodes.write(ptk.Scope.DELIVERABLE, "cleared", "")
        cmds.namespace(add="MODULE")
        module = cmds.createNode("transform", name="MODULE:data_export")
        cmds.addAttr(module, longName="lightmaps", dataType="string")
        cmds.setAttr(f"{module}.lightmaps", '{"b": 3}', type="string")

        dumped = DataNodes.dump_export_nodes()
        self.assertEqual(list(dumped), ["|data_export", "|MODULE:data_export"])
        self.assertEqual(dumped["|data_export"], {"own": {"a": [1, 2]}})
        self.assertEqual(dumped["|MODULE:data_export"], {"lightmaps": {"b": 3}})
        self.assertEqual(
            DataNodes.dump_export_nodes(decode=False)["|data_export"],
            {"own": '{"a": [1, 2]}'},
        )
        # dump() sees only the canonical carrier -- why the plural exists.
        self.assertNotIn("lightmaps", DataNodes.dump()[DataNodes.EXPORT])


# -- the store contract -----------------------------------------------------------


class TestStoreContract(MayaTkTestCase):
    """read / write / values per scope -- what ``ptk.SceneStoreBase`` asks of
    a DCC, and all the record layer ever calls."""

    def test_write_creates_carrier_and_attr_and_round_trips(self):
        self.assertEqual(DataNodes.write(PRIVATE, "probe", "hello"), DataNodes.INTERNAL)
        self.assertEqual(DataNodes.read(PRIVATE, "probe"), "hello")
        self.assertEqual(
            DataNodes.write(DELIVERABLE, "probe", "there"), DataNodes.EXPORT
        )
        self.assertEqual(DataNodes.read(DELIVERABLE, "probe"), "there")

    def test_scopes_do_not_mix(self):
        DataNodes.write(PRIVATE, "probe", "secret")
        self.assertIsNone(DataNodes.read(DELIVERABLE, "probe"))
        if cmds.objExists(DataNodes.EXPORT):
            self.assertFalse(
                cmds.attributeQuery("probe", node=DataNodes.EXPORT, exists=True)
            )

    def test_read_missing_or_cleared_is_none(self):
        self.assertIsNone(DataNodes.read(PRIVATE, "never_set"))
        DataNodes.ensure_internal()
        self.assertIsNone(DataNodes.read(PRIVATE, "never_set"))
        DataNodes.write(PRIVATE, "probe", "x")
        DataNodes.write(PRIVATE, "probe", None)
        self.assertIsNone(DataNodes.read(PRIVATE, "probe"))
        # The attr itself stays (carrier not torn down), only the value clears.
        self.assertTrue(
            cmds.attributeQuery("probe", node=DataNodes.INTERNAL, exists=True)
        )

    def test_clear_never_creates_a_carrier(self):
        self.assertIsNone(DataNodes.write(PRIVATE, "probe", ""))
        self.assertIsNone(DataNodes.write(DELIVERABLE, "probe", None))
        self.assertFalse(cmds.objExists(DataNodes.INTERNAL))
        self.assertFalse(cmds.objExists(DataNodes.EXPORT))

    def test_clear_of_an_unknown_key_on_an_existing_carrier_is_none(self):
        DataNodes.ensure_export()
        self.assertIsNone(DataNodes.write(DELIVERABLE, "probe", ""))

    def test_a_non_string_attr_is_not_a_channel_but_is_a_value(self):
        """The audio tool keys enums on the carrier; ``read`` says they are not
        channels, ``values`` (and so ``dump``) still reports them."""
        internal = DataNodes.ensure_internal()
        cmds.addAttr(
            internal,
            longName="audio_clip_voice",
            attributeType="enum",
            enumName="off:on",
            keyable=True,
            hidden=True,
        )
        cmds.setAttr(f"{internal}.audio_clip_voice", 1)
        DataNodes.write(PRIVATE, "payload", "keep")
        self.assertIsNone(DataNodes.read(PRIVATE, "audio_clip_voice"))
        self.assertEqual(
            DataNodes.values(PRIVATE), {"audio_clip_voice": 1, "payload": "keep"}
        )
        self.assertEqual(DataNodes.dump()[DataNodes.INTERNAL]["audio_clip_voice"], 1)
        self.assertEqual(
            json.loads(DataNodes.format_dump())[DataNodes.INTERNAL]["audio_clip_voice"],
            1,
        )

    def test_duplicate_carrier_short_name_resolves_to_root(self):
        """An imported copy of ``data_export`` under a group makes every
        bare-name plug query ambiguous; the shallowest path is canonical."""
        DataNodes.ensure_export()
        grp = cmds.group(empty=True, name="imported_grp")
        dup = cmds.createNode("transform", name=DataNodes.EXPORT, parent=grp)
        dup = cmds.ls(dup, long=True)[0]
        DataNodes.write(DELIVERABLE, "probe", "payload")
        self.assertEqual(cmds.getAttr("|data_export.probe"), "payload")
        self.assertFalse(cmds.attributeQuery("probe", node=dup, exists=True))
        self.assertEqual(DataNodes.read(DELIVERABLE, "probe"), "payload")
        self.assertEqual(DataNodes.dump()[DataNodes.EXPORT], {"probe": "payload"})
        DataNodes.write(DELIVERABLE, "probe", "")
        self.assertIsNone(DataNodes.read(DELIVERABLE, "probe"))

    def _retired_proxy_pair(self, key: str = "probe") -> None:
        """The shape the retired ``mirror_attr`` left: a record authored on
        the internal carrier and Maya-proxied onto the export carrier."""
        internal = DataNodes.ensure_internal()
        cmds.addAttr(internal, longName=key, dataType="string")
        cmds.addAttr(DataNodes.ensure_export(), longName=key, proxy=f"{internal}.{key}")
        cmds.setAttr(f"{internal}.{key}", "1:legacy", type="string")

    def test_a_write_replaces_a_retired_proxy_with_a_plain_channel(self):
        self._retired_proxy_pair()
        DataNodes.write(DELIVERABLE, "probe", "fresh")
        self.assertEqual(DataNodes.read(DELIVERABLE, "probe"), "fresh")
        self.assertFalse(
            cmds.addAttr(f"{DataNodes.EXPORT}.probe", query=True, usedAsProxy=True)
        )
        self.assertFalse(
            cmds.attributeQuery("probe", node=DataNodes.INTERNAL, exists=True),
            "the proxy's private source goes with it",
        )

    def test_a_clear_drops_a_retired_proxy_pair(self):
        self._retired_proxy_pair()
        self.assertEqual(DataNodes.write(DELIVERABLE, "probe", None), DataNodes.EXPORT)
        self.assertIsNone(DataNodes.read(DELIVERABLE, "probe"))
        for node in (DataNodes.EXPORT, DataNodes.INTERNAL):
            self.assertFalse(cmds.attributeQuery("probe", node=node, exists=True))

    def test_a_remove_drops_a_retired_proxy_pair(self):
        """``migrate`` removes a renamed key: a proxied one must not leave its
        private source behind, read by nothing."""
        self._retired_proxy_pair()
        self.assertTrue(DataNodes.remove(DELIVERABLE, "probe"))
        for node in (DataNodes.EXPORT, DataNodes.INTERNAL):
            self.assertFalse(cmds.attributeQuery("probe", node=node, exists=True))

    def test_dump_groups_by_node_and_decodes(self):
        self.assertEqual(
            DataNodes.dump(), {DataNodes.INTERNAL: {}, DataNodes.EXPORT: {}}
        )
        self.assertEqual(DataNodes.format_dump(), "")
        DataNodes.write(PRIVATE, "app_state", '{"open": true}')
        DataNodes.write(DELIVERABLE, "wire", "abc")
        DataNodes.write(PRIVATE, "dead", "y")
        DataNodes.write(PRIVATE, "dead", "")
        data = DataNodes.dump()
        self.assertEqual(data[DataNodes.INTERNAL], {"app_state": {"open": True}})
        self.assertEqual(data[DataNodes.EXPORT], {"wire": "abc"})
        self.assertEqual(
            DataNodes.dump(decode=False)[DataNodes.INTERNAL]["app_state"],
            '{"open": true}',
        )
        self.assertEqual(
            json.loads(DataNodes.format_dump())[DataNodes.INTERNAL]["app_state"],
            {"open": True},
        )


# -- the record layer over the store ------------------------------------------------


class TestRecords(MayaTkTestCase):
    """What producers and consumers actually call: ``ptk.SceneRecords`` over
    ``DataNodes``, and ``ptk.ExportSnapshot`` committing to it."""

    def test_save_load_round_trip_with_the_declared_version(self):
        ptk.SceneRecords.LIGHTMAPS.save(DataNodes, {"objects": [{"name": "a"}]})
        payload = ptk.SceneRecords.LIGHTMAPS.load(DataNodes)
        self.assertEqual(payload["objects"], [{"name": "a"}])
        self.assertEqual(payload["version"], ptk.SceneRecords.LIGHTMAPS.version)
        self.assertEqual(
            json.loads(cmds.getAttr(f"{DataNodes.EXPORT}.lightmaps"))[
                "version"
            ],
            ptk.SceneRecords.LIGHTMAPS.version,
        )

    def test_falsy_payload_clears_and_never_creates(self):
        self.assertIsNone(ptk.SceneRecords.LIGHTMAPS.save(DataNodes, {}))
        self.assertFalse(cmds.objExists(DataNodes.EXPORT))
        ptk.SceneRecords.LIGHTMAPS.save(DataNodes, {"objects": []})
        self.assertEqual(
            ptk.SceneRecords.LIGHTMAPS.save(DataNodes, None), DataNodes.EXPORT
        )
        self.assertIsNone(ptk.SceneRecords.LIGHTMAPS.load(DataNodes))

    def test_a_private_record_stays_on_the_private_carrier(self):
        ptk.SceneRecords.EMISSIVE_REGISTRY.save(DataNodes, {"slots": {"a": 0}})
        self.assertIsNone(
            DataNodes.read(ptk.Scope.DELIVERABLE, ptk.SceneRecords.EMISSIVE_REGISTRY.key)
        )
        self.assertEqual(
            ptk.SceneRecords.EMISSIVE_REGISTRY.load(DataNodes)["slots"], {"a": 0}
        )
        self.assertFalse(cmds.objExists(DataNodes.EXPORT))

    def test_non_native_value_is_recorded_as_its_string(self):
        ptk.SceneRecords.LIGHTMAPS.save(
            DataNodes,
            {"objects": [{"name": "a", "map": pathlib.PurePosixPath("maps/a.exr")}]},
        )
        (entry,) = ptk.SceneRecords.LIGHTMAPS.load(DataNodes)["objects"]
        self.assertEqual(entry["map"], "maps/a.exr")

    def test_publish_commits_and_stamps_the_handoff(self):
        ptk.ExportSnapshot.publish(
            DataNodes,
            {
                ptk.SceneRecords.LIGHTMAPS: {"objects": []},
                ptk.SceneRecords.SHADOWS: None,
            },
        )
        handoff = ptk.SceneRecords.HANDOFF.load(DataNodes)
        # The note (v4): the approved scene part by part, each with the data it
        # is built from -- the lightmaps record's own row, and the lighting
        # rows that read it and the ``rendering`` record -- and each record
        # the carrier holds by name.
        lightmaps, rendering = "data_export.lightmaps", "data_export.rendering"
        self.assertEqual(
            [(row["part"], row["data"]) for row in handoff["assembly"]],
            [
                ("geometry", []),
                ("lightmaps", [lightmaps]),
                ("environment", [f"{rendering}.environment", lightmaps]),
                ("key_light", [f"{rendering}.keyLight"]),
                ("lightmapped_materials", [f"{rendering}.lightmappedMaterials", lightmaps]),
                ("renderer", [f"{rendering}.renderer"]),
            ],
        )
        self.assertEqual(sorted(handoff["records"]), ["lightmaps", "rendering"])
        self.assertTrue(ptk.SceneRecords.RENDERING.is_present(DataNodes))
        self.assertNotIn("extras", handoff, "no provenance was given")
        ptk.ExportSnapshot.publish(DataNodes, {ptk.SceneRecords.LIGHTMAPS: None})
        self.assertFalse(ptk.SceneRecords.HANDOFF.is_present(DataNodes))


# -- crossings: another scene's carriers meeting this scene's -----------------------


class TestCarrierCrossings(MayaTkTestCase):
    """``merge_carriers`` / ``discard_carriers``: an imported reference's own
    ``data_internal`` / ``data_export`` -- read by nothing once local -- merge
    into this scene's by each record's rule, or go; never stay behind."""

    @staticmethod
    def _carrier(kind, name, records):
        node = cmds.createNode(kind, name=name, skipSelect=True)
        for key, payload in records.items():
            cmds.addAttr(node, longName=key, dataType="string")
            cmds.setAttr(f"{node}.{key}", json.dumps(payload), type="string")
        return node

    def _foreign(self, private=None, deliverable=None):
        """Carriers as an import leaves them: clash-renamed, holding another
        scene's records."""
        carriers = {}
        if private is not None:
            carriers[PRIVATE] = self._carrier("network", "data_internal1", private)
        if deliverable is not None:
            carriers[DELIVERABLE] = self._carrier(
                "transform", "data_export1", deliverable
            )
        return carriers

    def test_records_merge_by_their_rules_and_the_carriers_go(self):
        SR = ptk.SceneRecords
        DataNodes.ensure_internal()
        SR.AUDIO_FILE_MAP.save(DataNodes, {"1": "mine.wav"})
        SR.HIERARCHY_BASELINE.save(DataNodes, {"format": 1, "paths": ["mine"]})
        carriers = self._foreign(
            private={
                "audio_file_map": {"1": "theirs.wav", "2": "b.wav"},
                "hierarchy_baseline": {"format": 1, "paths": ["theirs"]},
                "shot_store": {
                    "shots": [
                        {
                            "shot_id": 1,
                            "name": "door",
                            "start": 0,
                            "end": 5,
                            "objects": ["|door"],
                        }
                    ]
                },
            }
        )
        ctx = DataNodes.merge_carriers(
            carriers, rename={"|door": "|door1"}.get, source="MOD"
        )
        self.assertEqual(
            SR.AUDIO_FILE_MAP.load(DataNodes), {"1": "mine.wav", "2": "b.wav"}
        )
        self.assertEqual(SR.HIERARCHY_BASELINE.load(DataNodes)["paths"], ["mine"])
        (shot,) = SR.SHOT_STORE.load(DataNodes)["shots"]
        # Its members respell to where the import put them; its name is its own.
        self.assertEqual((shot["name"], shot["objects"]), ("door", ["|door1"]))
        self.assertFalse(cmds.objExists("data_internal1"))
        self.assertTrue(any("'1'" in n for n in ctx.notes), ctx.notes)

    def test_the_other_carriers_keyed_attributes_move_with_their_curves(self):
        node = DataNodes.ensure_internal()
        cmds.addAttr(node, longName="trackB", attributeType="enum", enumName="off:on")
        (foreign,) = self._foreign(private={}).values()
        for attr in ("trackA", "trackB"):
            cmds.addAttr(
                foreign,
                longName=attr,
                attributeType="enum",
                enumName="off:on",
                keyable=True,
            )
            cmds.setKeyframe(foreign, attribute=attr, t=1, v=1)
        # A ranged double: the clone keeps its hard AND soft range.
        cmds.addAttr(
            foreign,
            longName="gain",
            attributeType="double",
            minValue=0,
            maxValue=10,
            softMaxValue=5,
            defaultValue=2,
            keyable=True,
        )
        cmds.setKeyframe(foreign, attribute="gain", t=1, v=3)
        ctx = DataNodes.merge_carriers({PRIVATE: foreign}, source="MOD")
        self.assertTrue(
            cmds.listConnections(f"{node}.trackA", type="animCurve"),
            "the keyed attr arrives with its curve",
        )
        self.assertTrue(cmds.listConnections(f"{node}.gain", type="animCurve"))
        self.assertEqual(
            (
                cmds.attributeQuery("gain", node=node, minimum=True),
                cmds.attributeQuery("gain", node=node, maximum=True),
                cmds.attributeQuery("gain", node=node, softMax=True),
                cmds.attributeQuery("gain", node=node, listDefault=True),
            ),
            ([0.0], [10.0], [5.0], [2.0]),
        )
        self.assertFalse(cmds.objExists(foreign))
        self.assertTrue(any("trackB" in n for n in ctx.notes), ctx.notes)

    def test_deliverables_are_produced_again_never_merged(self):
        """The other copy spells names as its own scene did; the merged scene
        publishes afresh (here: no lightmap markers, so no manifest)."""
        carriers = self._foreign(
            deliverable={
                "lightmaps": {"version": 1, "objects": [{"name": "x"}]}
            }
        )
        plan = DataNodes.merge_plan(carriers)
        self.assertTrue(plan.is_empty, "a deliverable is no question to ask")
        DataNodes.merge_carriers(carriers, source="MOD")
        self.assertIsNone(ptk.SceneRecords.LIGHTMAPS.load(DataNodes))
        self.assertFalse(cmds.objExists("data_export1"))

    def test_a_record_that_does_not_merge_stays_on_its_carrier(self):
        """The carrier went with a record this build could not read (BACKLOG
        2026-12-04): it stays, holding that record alone, so a later merge
        brings in nothing twice."""
        carriers = self._foreign(private={"audio_file_map": {"2": "b.wav"}})
        node = carriers[PRIVATE]
        cmds.addAttr(node, longName="light_rigs", dataType="string")
        cmds.setAttr(f"{node}.light_rigs", "{written by a newer build", type="string")
        ctx = DataNodes.merge_carriers(carriers, source="MOD")
        self.assertEqual(
            ptk.SceneRecords.AUDIO_FILE_MAP.load(DataNodes), {"2": "b.wav"}
        )
        self.assertTrue(cmds.objExists(node))
        self.assertEqual(cmds.listAttr(node, userDefined=True), ["light_rigs"])
        self.assertTrue(any("light_rigs" in n for n in ctx.notes), ctx.notes)

    def test_the_plan_names_what_a_merge_would_keep(self):
        carriers = self._foreign(private={"audio_file_map": {"2": "b.wav"}})
        plan = DataNodes.merge_plan(carriers)
        self.assertFalse(plan.is_empty)
        self.assertEqual(plan.summary(), ["Audio Clips: 1 entry"])

    def test_a_carrier_the_import_adopted_is_merged_into_nothing(self):
        """This scene had no carrier, so the import's IS the scene's own now."""
        node = self._carrier("network", "data_internal", {"audio_file_map": {"2": "b"}})
        DataNodes.merge_carriers({PRIVATE: node}, source="MOD")
        self.assertTrue(cmds.objExists(node))
        self.assertEqual(ptk.SceneRecords.AUDIO_FILE_MAP.load(DataNodes), {"2": "b"})

    def test_discard_drops_the_records_with_their_carriers(self):
        carriers = self._foreign(private={"audio_file_map": {"2": "b.wav"}})
        ctx = DataNodes.discard_carriers(carriers, source="MOD")
        self.assertIsNone(ptk.SceneRecords.AUDIO_FILE_MAP.load(DataNodes))
        self.assertFalse(cmds.objExists("data_internal1"))
        self.assertTrue(any("Audio Clips" in n for n in ctx.notes), ctx.notes)
        # ...even the carrier an import adopted: dropping its data drops it.
        node = self._carrier("network", "data_internal", {"audio_file_map": {"3": "c"}})
        DataNodes.discard_carriers({PRIVATE: node}, source="MOD")
        self.assertFalse(cmds.objExists(node))

    def test_a_discard_leaves_none_of_its_records_in_the_session(self):
        """This scene had no carrier, so the import's WAS the scene's own: a
        panel that read the shot store or the key stash in between holds the
        module's shots and clips.  A discard takes them out of the session as
        well -- left cached, the next write would put them back."""
        from mayatk.anim_utils.key_stash._key_stash import KeyStash
        from mayatk.anim_utils.shots._shots import ShotStore
        from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore

        cube = cmds.polyCube()[0]
        cmds.setKeyframe(cube, attribute="tx", t=1, v=1)
        curve = cmds.listConnections(f"{cube}.tx", type="animCurve")[0]
        parked = cmds.duplicate(curve, name="parked__keyStash")[0]
        clip = {
            "clip_id": 1,
            "label": "a",
            "objects": [cube],
            "curves": [{"times": [1.0], "stash": BakeSessionStore.node_ref(parked)}],
        }
        shot = {"shot_id": 1, "name": "door", "start": 0, "end": 5, "objects": []}
        node = self._carrier(
            "network",
            "data_internal",
            {
                "shot_store": {"shots": [shot], "scene_fps": 24.0},
                "key_stash": {"schema": 1, "scene_fps": 24.0, "clips": [clip]},
            },
        )
        ShotStore.clear_active()
        KeyStash.invalidate()
        self.assertEqual([s.name for s in ShotStore.active().shots], ["door"])
        self.assertEqual(len(KeyStash.active().clips), 1)
        DataNodes.discard_carriers({PRIVATE: node}, source="MOD")
        self.assertFalse(cmds.objExists(node))
        self.assertEqual(ShotStore.active().shots, [])
        self.assertEqual(KeyStash.active().clips, [])

    def test_a_legacy_stash_registration_moves_before_the_carrier_goes(self):
        """A stash is never without a registration: one the other scene kept on
        its carrier (saved before the registries moved) re-registers here."""
        from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore

        (foreign,) = self._foreign(private={}).values()
        cmds.addAttr(
            foreign,
            longName=BakeSessionStore.STASH_REGISTRY_ATTR,
            attributeType="message",
            multi=True,
            indexMatters=False,
        )
        cube = cmds.polyCube()[0]
        cmds.setKeyframe(cube, attribute="tx", t=1, v=1)
        curve = cmds.listConnections(f"{cube}.tx", type="animCurve")[0]
        stash = cmds.duplicate(curve, name="parked")[0]
        cmds.connectAttr(
            f"{stash}.message",
            f"{foreign}.{BakeSessionStore.STASH_REGISTRY_ATTR}",
            nextAvailable=True,
        )
        cmds.lockNode(stash, lock=True)
        DataNodes.merge_carriers({PRIVATE: foreign}, source="MOD")
        self.assertFalse(cmds.objExists(foreign))
        registry = cmds.listConnections(f"{stash}.message", plugs=True) or []
        self.assertTrue(
            any(BakeSessionStore.STASH_REGISTRY_ATTR in p for p in registry), registry
        )

    def test_a_discarded_key_stash_takes_its_parked_curves(self):
        from mayatk.anim_utils.smart_bake.bake_session import BakeSessionStore

        cube = cmds.polyCube()[0]
        cmds.setKeyframe(cube, attribute="tx", t=1, v=1)
        curve = cmds.listConnections(f"{cube}.tx", type="animCurve")[0]
        parked = cmds.duplicate(curve, name="parked__keyStash")[0]
        cmds.lockNode(parked, lock=True)
        clip = {
            "clip_id": 1,
            "label": "a",
            "objects": [cube],
            "curves": [{"times": [1.0], "stash": BakeSessionStore.node_ref(parked)}],
        }
        carriers = self._foreign(
            private={"key_stash": {"schema": 1, "scene_fps": 24, "clips": [clip]}}
        )
        DataNodes.discard_carriers(carriers, source="MOD")
        self.assertFalse(cmds.objExists(parked))

    def test_carriers_in_a_namespace(self):
        cmds.namespace(add="MOD")
        self._carrier("network", "MOD:data_internal", {})
        self._carrier("transform", "MOD:data_export", {})
        found = DataNodes.carriers_in("MOD")
        self.assertEqual(sorted(s.value for s in found), ["deliverable", "private"])
        self.assertEqual(DataNodes.carriers_in("NOPE"), {})


class TestRecordHandoff(MayaTkTestCase):
    """``transfer_sections`` / ``receive_sections``: the portable records as a
    hand-off sidecar's sections, landed through the same engine."""

    def _group_on_a_cube(self, group=True):
        from mayatk.mat_utils._mat_utils import MatUtils
        from mayatk.mat_utils.emissive_groups import EmissiveGroups

        cube = cmds.polyCube(name="cube")[0]
        base = cmds.shadingNode("standardSurface", asShader=True, name="glowMat")
        cmds.setAttr(f"{base}.emission", 1.0)
        MatUtils.assign_mat([cube], base)
        if group:
            EmissiveGroups.add_group("glow", [f"{cube}.f[1]", f"{cube}.f[3]"])
            EmissiveGroups.key_weight("glow", 0.5, frame=4)
        else:  # what an FBX brings: the copy as a plain material on its faces
            copy = cmds.shadingNode("standardSurface", asShader=True, name="glowMat_glow")
            MatUtils.assign_mat([f"{cube}.f[1]", f"{cube}.f[3]"], copy)
        return cube

    def _sections(self):
        leaf = lambda name: str(name).split("|")[-1]  # noqa: E731 - the FBX spelling
        return DataNodes.transfer_sections(spell=leaf)

    def test_an_emissive_group_crosses_as_its_copies(self):
        """The interchange file carries the copy as a plain material on its
        faces; the hand-off's record tags it again and keys it."""
        from mayatk.mat_utils.emissive_groups import EmissiveGroups

        self._group_on_a_cube()
        sections = json.loads(json.dumps(self._sections()))  # as the sidecar holds it
        cmds.file(new=True, force=True)
        cube = self._group_on_a_cube(group=False)
        ctx = DataNodes.receive_sections(
            sections, resolve={"cube": f"|{cube}"}.get, source="send"
        )
        groups = EmissiveGroups.list_groups()
        self.assertEqual(groups["glow"]["faces"], 2, ctx.notes)
        self.assertTrue(groups["glow"]["keyed"], ctx.notes)

    def test_a_copy_that_did_not_arrive_is_noted(self):
        """No material of the copy's name arrived: nothing is tagged, and the
        report says which."""
        from mayatk.mat_utils.emissive_groups import EmissiveGroups

        self._group_on_a_cube()
        sections = self._sections()
        cmds.file(new=True, force=True)
        cube = cmds.polyCube(name="cube")[0]
        ctx = DataNodes.receive_sections(sections, resolve={"cube": f"|{cube}"}.get)
        self.assertEqual(EmissiveGroups.list_groups(), {})
        self.assertTrue(any("glowMat_glow" in n for n in ctx.notes), ctx.notes)


class TestRecordMigration(MayaTkTestCase):
    """A record stored under a key it has since been renamed from moves to
    its current key, and a retired one goes (``ptk.SceneStoreBase.migrate``)
    -- at every commit, and when a scene is opened (the path hook's
    ``kAfterOpen``), so what reads the records before an export finds them.
    ``remove`` deletes the attribute itself, so no emptied old one is left.
    Added: 2026-10-20"""

    def test_remove_deletes_the_attribute(self):
        DataNodes.write(ptk.Scope.DELIVERABLE, "gone", "x")
        self.assertTrue(DataNodes.remove(ptk.Scope.DELIVERABLE, "gone"))
        self.assertFalse(cmds.attributeQuery("gone", node=DataNodes.EXPORT, exists=True))
        self.assertFalse(DataNodes.remove(ptk.Scope.DELIVERABLE, "gone"))

    def test_migrate_moves_a_renamed_record_and_removes_a_retired_one(self):
        text = '{"version": 2, "objects": []}'
        DataNodes.write(ptk.Scope.DELIVERABLE, "lightmap_metadata", text)
        DataNodes.write(ptk.Scope.DELIVERABLE, "fbx_takes", "[]")
        moved = DataNodes.migrate()
        self.assertEqual(
            DataNodes.read(ptk.Scope.DELIVERABLE, ptk.SceneRecords.LIGHTMAPS.key), text
        )
        for old in ("lightmap_metadata", "fbx_takes"):
            self.assertFalse(
                cmds.attributeQuery(old, node=DataNodes.EXPORT, exists=True), old
            )
        self.assertLessEqual({"lightmap_metadata", "fbx_takes"}, set(moved))
        self.assertEqual(DataNodes.migrate(), [], "a migrated scene has nothing to move")

    def test_opening_a_scene_migrates_its_records(self):
        store = ptk.TempArtifacts("mtk_dn_migrate", policy="scoped")
        self.addCleanup(store.cleanup)
        path = os.path.join(store.dir_path(), "old_keys.ma")
        text = '{"version": 1, "shots": []}'
        DataNodes.write(ptk.Scope.DELIVERABLE, "shot_metadata", text)
        cmds.file(rename=path)
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(new=True, force=True)
        DataNodes.install_path_rebase()
        cmds.file(path, open=True, force=True)
        self.assertEqual(
            DataNodes.read(ptk.Scope.DELIVERABLE, ptk.SceneRecords.SHOTS.key), text
        )
        self.assertFalse(
            cmds.attributeQuery("shot_metadata", node=DataNodes.EXPORT, exists=True)
        )

    def test_an_open_whose_discard_fails_still_migrates_and_never_raises(self):
        """``_after_open`` / ``_after_new`` never raise, and the pending files'
        discard sat outside the guard: a failure there raised out of Maya's
        callback and cost the open its migration. Added: 2026-10-24"""
        from unittest import mock

        text = '{"version": 1, "shots": []}'
        DataNodes.write(ptk.Scope.DELIVERABLE, "shot_metadata", text)
        with mock.patch.object(
            ptk.PendingFiles, "discard", side_effect=OSError("held open")
        ):
            DataNodes._after_open()
            DataNodes._after_new()
        self.assertEqual(
            DataNodes.read(ptk.Scope.DELIVERABLE, ptk.SceneRecords.SHOTS.key), text
        )

    def test_an_opened_scenes_migration_is_neither_an_edit_nor_an_undo_step(self):
        """The open's migration is bookkeeping: a pre-rename scene opens
        unmodified, and Ctrl+Z does not put its records back under the old
        keys. A pin, not a fix: Maya holds undo off and leaves the modified
        flag alone for the whole ``file -open``, its ``kAfterOpen`` callbacks
        included (measured 2026-10-24, mayapy and GUI Maya 2025), so the
        migration needs no guard of its own -- one deferred past the open
        would. Added: 2026-10-24"""
        store = ptk.TempArtifacts("mtk_dn_migrate_clean", policy="scoped")
        self.addCleanup(store.cleanup)
        self.addCleanup(cmds.file, new=True, force=True)  # off the file first
        path = os.path.join(store.dir_path(), "old_keys.ma")
        text = '{"version": 1, "shots": []}'
        DataNodes.write(ptk.Scope.DELIVERABLE, "shot_metadata", text)
        cmds.file(rename=path)
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(new=True, force=True)
        DataNodes.install_path_rebase()
        self.addCleanup(DataNodes.remove_path_rebase)
        was = cmds.undoInfo(query=True, state=True)
        cmds.undoInfo(state=True)
        self.addCleanup(cmds.undoInfo, stateWithoutFlush=was)
        cmds.file(path, open=True, force=True)
        key = ptk.SceneRecords.SHOTS.key
        self.assertEqual(DataNodes.read(ptk.Scope.DELIVERABLE, key), text)
        self.assertFalse(
            cmds.file(query=True, modified=True), "the open's migration is no edit"
        )
        try:
            cmds.undo()
        except RuntimeError:
            pass  # nothing to undo: what this asks
        self.assertEqual(
            DataNodes.read(ptk.Scope.DELIVERABLE, key), text, "an undo un-migrated it"
        )
        self.assertFalse(
            cmds.attributeQuery("shot_metadata", node=DataNodes.EXPORT, exists=True)
        )


class TestLeftoverCarriers(MayaTkTestCase):
    """A carrier a plain import left beside the scene's own -- never merged,
    so read and refreshed by nothing -- is settled by ``migrate``
    (``ptk.SceneStoreBase._drop_leftover_carriers``).

    REGRESSION (2026-10-28): a production assembly held ``data_export1``, an
    imported module's carrier with a pre-rename ``lightmap_metadata`` and a
    version-1 handoff; every export shipped both, and the deliverable
    verifier failed the file on them. Added: 2026-10-28"""

    STALE = {
        "lightmap_metadata": {"version": 1, "objects": [{"name": "BASEBOARD_A"}]},
        "handoff": {"version": 1, "reads": {}},
    }

    def _leftover(self, records=None, name="data_export1"):
        """A module's carrier as a plain import leaves it: name-locked, its
        locator shape below it."""
        node = TestCarrierCrossings._carrier(
            "transform", name, self.STALE if records is None else records
        )
        cmds.createNode("locator", name=f"{name}Shape", parent=node)
        cmds.lockNode(node, lock=False, lockName=True)
        return node

    def test_opening_a_scene_removes_a_copy_holding_derived_records(self):
        """What the production scene needed: the open's migration removes it
        and leaves the scene's own carrier as it was -- no edit, as the key
        moves are none."""
        store = ptk.TempArtifacts("mtk_dn_leftover", policy="scoped")
        self.addCleanup(store.cleanup)
        self.addCleanup(cmds.file, new=True, force=True)  # off the file first
        path = os.path.join(store.dir_path(), "assembly.ma")
        own = '{"version": 2, "objects": []}'
        DataNodes.write(DELIVERABLE, ptk.SceneRecords.LIGHTMAPS.key, own)
        self._leftover()
        cmds.file(rename=path)
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(new=True, force=True)
        DataNodes.install_path_rebase()
        self.addCleanup(DataNodes.remove_path_rebase)
        cmds.file(path, open=True, force=True)
        self.assertFalse(cmds.objExists("data_export1"))
        self.assertEqual(
            DataNodes.read(DELIVERABLE, ptk.SceneRecords.LIGHTMAPS.key), own
        )
        self.assertFalse(cmds.file(query=True, modified=True))

    def test_an_export_commit_removes_it_and_ships_none(self):
        DataNodes.write(DELIVERABLE, "lightmaps", '{"version": 2, "objects": []}')
        self._leftover()
        ptk.ExportSnapshot.publish(DataNodes, {})
        self.assertFalse(cmds.objExists("data_export1"))
        self.assertEqual(DataNodes.get_export_nodes(), ["|data_export"])

    def test_one_the_scene_has_no_own_carrier_beside_goes_too(self):
        """The scene's own was deleted after the import: the copy is still no
        carrier a tool writes, and the next publish makes the scene's own."""
        self._leftover()
        DataNodes.migrate()
        self.assertFalse(cmds.objExists("data_export1"))

    def test_a_private_copy_holding_what_a_merge_keeps_stays(self):
        DataNodes.ensure_internal()
        TestCarrierCrossings._carrier(
            "network", "data_internal1", {"audio_file_map": {"2": "b.wav"}}
        )
        with self.assertLogs("pythontk.core_utils.engines.scene_export", "WARNING"):
            DataNodes.migrate()
        self.assertTrue(cmds.objExists("data_internal1"))

    def test_a_copy_holding_a_keyed_weight_stays(self):
        DataNodes.ensure_export()
        node = self._leftover()
        cmds.addAttr(node, longName="emissive_glow", attributeType="double")
        cmds.setKeyframe(node, attribute="emissive_glow", time=1, value=0.5)
        with self.assertLogs("pythontk.core_utils.engines.scene_export", "WARNING"):
            DataNodes.migrate()
        self.assertTrue(cmds.objExists(node))

    def test_a_copy_parenting_other_nodes_stays(self):
        DataNodes.ensure_export()
        node = self._leftover()
        cmds.createNode("transform", name="ARTIST_GRP", parent=node)
        DataNodes.migrate()
        self.assertTrue(cmds.objExists(node))

    def test_a_mesh_or_joint_named_like_a_copy_is_no_carrier(self):
        """A copy is a carrier by its shape, not its name alone: a user's
        mesh and joint named as numbered copies survive the migration, while
        the real copy beside them goes.

        REGRESSION (review, 2026-11-03): ``_leftover_carriers`` took every
        transform-typed node named ``data_export<N>`` -- a joint is one -- and
        holding no record, a polyCube ``data_export1`` and a joint
        ``data_export2`` were deleted at open and at every export commit.
        Added: 2026-11-03"""
        DataNodes.ensure_export()
        mesh = cmds.polyCube(name="data_export1")[0]
        joint = cmds.createNode("joint", name="data_export2", skipSelect=True)
        copy = self._leftover(name="data_export3")
        DataNodes.migrate()
        self.assertTrue(cmds.objExists(mesh), "a mesh named like a copy was deleted")
        self.assertTrue(cmds.objExists(joint), "a joint named like a copy was deleted")
        self.assertFalse(cmds.objExists(copy), "the real copy was kept")

    def test_a_referenced_modules_carrier_is_its_files(self):
        store = ptk.TempArtifacts("mtk_dn_leftover_ref", policy="scoped")
        self.addCleanup(store.cleanup)
        self.addCleanup(cmds.file, new=True, force=True)
        path = os.path.join(store.dir_path(), "module.ma")
        # Shaped as a carrier, so only the reference keeps it from the list.
        node = TestCarrierCrossings._carrier("transform", "data_export", self.STALE)
        cmds.createNode("locator", name="data_exportShape", parent=node)
        cmds.file(rename=path)
        cmds.file(save=True, type="mayaAscii", force=True)
        cmds.file(new=True, force=True)
        DataNodes.ensure_export()
        cmds.file(path, reference=True, namespace="MOD")
        DataNodes.migrate()
        self.assertTrue(cmds.objExists("MOD:data_export"))
        self.assertEqual(DataNodes._leftover_carriers(), {})


class TestProjectRelativePaths(MayaTkTestCase):
    """BACKLOG 2026-09-22, decided 2026-09-23: the path records are spelled
    from the scene FILE's own project -- ``../`` chains included -- so a Save As
    into another project re-spells them (``DataNodes.install_path_rebase``)."""

    def setUp(self):
        super().setUp()
        self._tmp = ptk.TempArtifacts("mtk_dn_paths", policy="scoped")
        self.addCleanup(self._tmp.cleanup)
        root = self._tmp.dir_path()
        self.proj_a = os.path.join(root, "shows", "a")
        self.proj_b = os.path.join(root, "shows", "deeper", "b")
        for proj in (self.proj_a, self.proj_b):
            os.makedirs(os.path.join(proj, "scenes"), exist_ok=True)
            with open(os.path.join(proj, "workspace.mel"), "w") as fh:
                fh.write("//Maya 2025 Project Definition\n")
        self.lib = os.path.join(root, "library", "lm")
        self.maps = os.path.join(self.proj_a, "sourceimages", "lm")
        for folder in (self.lib, self.maps):
            os.makedirs(folder, exist_ok=True)
        DataNodes.install_path_rebase()
        self.addCleanup(DataNodes.remove_path_rebase)
        # Registered last, so it runs first: off the files before they go.
        self.addCleanup(cmds.file, new=True, force=True)

    @staticmethod
    def _save_as(path):
        cmds.file(rename=path)
        cmds.file(save=True, type="mayaAscii", force=True)

    @staticmethod
    def _same(a, b):
        return os.path.normcase(os.path.normpath(a)) == os.path.normcase(
            os.path.normpath(b)
        )

    def test_the_project_is_the_one_the_scene_file_lives_in(self):
        self.assertIsNone(DataNodes.project_root(), "unsaved: no project")
        self._save_as(os.path.join(self.proj_a, "scenes", "shot.ma"))
        self.assertTrue(self._same(DataNodes.project_root(), self.proj_a))

    def test_a_copy_saved_into_another_project_still_names_the_baselines_source(
        self,
    ):
        """The hierarchy baseline names the scene that recorded it (2026-09-24),
        and that stamp is a path: left spelled from the SOURCE's project, the
        copy resolved it to a file not there -- "renamed" -- and diffed its first
        export against the source's hierarchy, the bug the stamp exists for."""
        from mayatk.env_utils.hierarchy_sync.hierarchy_baseline import (
            HierarchyBaseline,
        )

        source = os.path.join(self.proj_a, "scenes", "source_module.ma")
        self._save_as(source)
        self.assertTrue(HierarchyBaseline.write({"GRP", "GRP|part"}))
        self.assertIsNone(HierarchyBaseline.inherited_from(), "the source's own")

        self._save_as(os.path.join(self.proj_b, "scenes", "copy_module.ma"))
        inherited = HierarchyBaseline.inherited_from()
        self.assertIsNotNone(inherited, "the copy must not own its source's")
        self.assertTrue(self._same(os.path.join(self.proj_b, inherited), source))
        self.assertEqual(HierarchyBaseline.read(), set())

    def test_a_save_as_into_another_project_respells_every_path(self):
        spec = ptk.SceneRecords.LIGHTMAP_DIRS
        self._save_as(os.path.join(self.proj_a, "scenes", "shot.ma"))
        spec.save(
            DataNodes,
            {
                "in.exr": ptk.FileUtils.portable_path(self.maps, self.proj_a),
                "lib.exr": ptk.FileUtils.portable_path(self.lib, self.proj_a),
            },
        )
        self.assertEqual(
            spec.load(DataNodes),
            {"in.exr": "sourceimages/lm", "lib.exr": "../../library/lm"},
        )
        moved_to = os.path.join(self.proj_b, "scenes", "shot.ma")
        self._save_as(moved_to)
        moved = spec.load(DataNodes)
        self.assertEqual(moved["lib.exr"], "../../../library/lm")
        self.assertTrue(
            self._same(os.path.join(self.proj_b, moved["in.exr"]), self.maps), moved
        )
        # What was written is the re-spelled record.
        cmds.file(new=True, force=True)
        cmds.file(moved_to, open=True, force=True)
        self.assertEqual(spec.load(DataNodes), moved)

    def test_a_plain_save_normalizes_an_entry_that_arrived_absolute(self):
        spec = ptk.SceneRecords.AUDIO_FILE_MAP
        self._save_as(os.path.join(self.proj_a, "scenes", "shot.ma"))
        spec.save(DataNodes, {"1": os.path.join(self.lib, "hit.wav")})
        cmds.file(save=True, force=True)
        self.assertEqual(spec.load(DataNodes), {"1": "../../library/lm/hit.wav"})

    def test_an_untitled_scenes_autosave_is_a_copy_spelled_for_its_folder(self):
        """An autosave writes an UNTITLED scene elsewhere without naming it: a
        copy (BACKLOG 2026-09-23). The file written reads its paths from ITS
        project, so they are spelled for it while it is written; the open
        scene still has no project, so its paths are absolute again after,
        and the remembered project stays none. Maya writes an autosave as an
        EXPORT -- measured in a fresh GUI Maya 2025: ``kBeforeExport`` with
        the autosave path as ``beforeExportFilename``, then ``kAfterExport``,
        never ``kBeforeSave`` -- so that is the sequence driven here. (The
        GUI's untitled scene name is empty; mocked alike here, since batch
        reports a phantom instead.)"""
        import maya.OpenMaya as om1

        spec = ptk.SceneRecords.LIGHTMAP_DIRS
        spelled = ptk.FileUtils.portable_path(self.lib, None)
        spec.save(DataNodes, {"lib.exr": spelled})
        autosave = os.path.join(self.proj_a, "autosave", "untitled.0001.ma")
        os.makedirs(os.path.dirname(autosave), exist_ok=True)
        real_file = cmds.file

        def scene_file(*args, **kwargs):
            if kwargs.get("query") and kwargs.get("sceneName"):
                return ""
            return real_file(*args, **kwargs)

        with (
            mock.patch.object(
                om1.MFileIO, "beforeExportFilename", return_value=autosave, create=True
            ),
            mock.patch.object(cmds, "file", side_effect=scene_file),
        ):
            DataNodes._rebase_before_export()
            written = spec.load(DataNodes)
            DataNodes._restore_after_copy()
        self.assertEqual(written, {"lib.exr": "../../library/lm"})
        self.assertEqual(spec.load(DataNodes), {"lib.exr": spelled})
        self.assertIsNone(DataNodes._rebase_state()["base"])

    def test_an_export_to_a_maya_scene_is_spelled_for_its_own_project(self):
        """BACKLOG 2026-09-23: Export All into another project wrote the
        records spelled from the SOURCE's project, so the exported scene
        resolved every map under ITS project -- a folder that is not there
        (measured: ``sourceimages/lm`` read from project b). Spelled for the
        export while it is written; the open scene keeps its own."""
        spec = ptk.SceneRecords.LIGHTMAP_DIRS
        self._save_as(os.path.join(self.proj_a, "scenes", "shot.ma"))
        spec.save(DataNodes, {"in.exr": "sourceimages/lm"})
        export = os.path.join(self.proj_b, "scenes", "export.ma")
        cmds.file(export, exportAll=True, type="mayaAscii", force=True)
        self.assertEqual(spec.load(DataNodes), {"in.exr": "sourceimages/lm"})
        cmds.file(export, open=True, force=True)
        moved = spec.load(DataNodes)
        self.assertTrue(
            self._same(os.path.join(self.proj_b, moved["in.exr"]), self.maps), moved
        )

    def test_an_export_leaves_a_saved_scene_unmodified(self):
        """The copy's re-spelling and the hand-back are writes to the open
        scene, which is exactly what it was once they are done: an Export All
        of a saved scene must not leave it asking to be saved."""
        spec = ptk.SceneRecords.LIGHTMAP_DIRS
        self._save_as(os.path.join(self.proj_a, "scenes", "shot.ma"))
        # Maya's own answer first: with mayaUsdPlugin loaded (an earlier module
        # of the chunk loads it), ANY Export All marks the scene modified --
        # measured 2026-10-13 with no record and no mayatk callback involved.
        cmds.file(
            os.path.join(self.proj_a, "scenes", "control.ma"),
            exportAll=True,
            type="mayaAscii",
            force=True,
        )
        if cmds.file(query=True, modified=True):
            self.skipTest("this Maya marks a scene modified on any Export All")
        spec.save(DataNodes, {"in.exr": "sourceimages/lm"})
        cmds.file(save=True, force=True)
        self.assertFalse(cmds.file(query=True, modified=True))
        export = os.path.join(self.proj_b, "scenes", "export.ma")
        cmds.file(export, exportAll=True, type="mayaAscii", force=True)
        self.assertEqual(spec.load(DataNodes), {"in.exr": "sourceimages/lm"})
        self.assertFalse(cmds.file(query=True, modified=True))

    def test_an_export_to_another_format_touches_no_record(self):
        """An FBX or an OBJ carries no private record: nothing to spell."""
        spec = ptk.SceneRecords.LIGHTMAP_DIRS
        self._save_as(os.path.join(self.proj_a, "scenes", "shot.ma"))
        spec.save(DataNodes, {"in.exr": "sourceimages/lm"})
        DataNodes._respell_copy(
            os.path.join(self.proj_b, "scenes", "shot.fbx"), DataNodes._spelled_from()
        )
        self.assertEqual(spec.load(DataNodes), {"in.exr": "sourceimages/lm"})
        self.assertIsNone(DataNodes._rebase_state()["pending"])

    def test_a_first_save_stamps_what_was_made_unsaved(self):
        """BACKLOG 2026-09-23: a writer stamp made while unsaved (``""``) is
        the scene's own only while it still is, so everything stamped before
        the first save was nobody's after it. The first save stamps the file
        it writes; a later Save As copy then names its source."""
        spec = ptk.SceneRecords.LIGHTMAP_WRITERS
        spec.save(DataNodes, {"a.exr": ""})
        self._save_as(os.path.join(self.proj_a, "scenes", "first.ma"))
        self.assertEqual(spec.load(DataNodes), {"a.exr": "scenes/first.ma"})
        self.assertTrue(DataNodes.written_here("scenes/first.ma"))
        self._save_as(os.path.join(self.proj_a, "scenes", "second.ma"))
        self.assertEqual(spec.load(DataNodes), {"a.exr": "scenes/first.ma"})
        self.assertFalse(DataNodes.written_here("scenes/first.ma"), "a copy's")

    def test_an_export_of_an_unsaved_scene_stamps_nothing(self):
        """A copy of an unsaved scene is not its first save: the export keeps
        ``""`` (owns nothing) and so does the open scene."""
        spec = ptk.SceneRecords.LIGHTMAP_WRITERS
        spec.save(DataNodes, {"a.exr": ""})
        export = os.path.join(self.proj_b, "scenes", "export.ma")
        cmds.file(export, exportAll=True, type="mayaAscii", force=True)
        self.assertEqual(spec.load(DataNodes), {"a.exr": ""})
        cmds.file(export, open=True, force=True)
        self.assertEqual(spec.load(DataNodes), {"a.exr": ""})

    def test_a_headless_session_installs_the_hook_at_its_first_record(self):
        """BACKLOG 2026-09-23: only the UI handler installed the hook, so a
        mayapy or batch session saving into another project left every entry
        spelled from the old one. The private carrier's first touch installs
        it now."""
        DataNodes.remove_path_rebase()
        self._save_as(os.path.join(self.proj_a, "scenes", "shot.ma"))
        spec = ptk.SceneRecords.LIGHTMAP_DIRS
        spec.save(DataNodes, {"in.exr": "sourceimages/lm"})
        self.assertTrue(DataNodes._rebase_state()["ids"], "installed by the write")
        self._save_as(os.path.join(self.proj_b, "scenes", "shot.ma"))
        moved = spec.load(DataNodes)
        self.assertTrue(
            self._same(os.path.join(self.proj_b, moved["in.exr"]), self.maps), moved
        )

    def _named_unsaved_scene_in_an_unmarked_workspace(self):
        """A scene named into ``<work>/scene`` and never saved, Maya's open
        workspace ``<work>`` not marked yet, one wav in ``<work>/sounds``.
        Returns ``(work, wav)``."""
        import wave

        work = os.path.join(self._tmp.dir_path(), "work")
        for folder in ("scene", "sounds"):
            os.makedirs(os.path.join(work, folder), exist_ok=True)
        wav = os.path.join(work, "sounds", "line_a.wav")
        with wave.open(wav, "wb") as fh:
            fh.setnchannels(1)
            fh.setsampwidth(2)
            fh.setframerate(8000)
            fh.writeframes(b"\x00\x00" * 800)
        previous = cmds.workspace(query=True, rootDirectory=True)
        self.addCleanup(cmds.workspace, previous, openWorkspace=True)
        cmds.workspace(work.replace(os.sep, "/"), openWorkspace=True)
        cmds.file(rename=os.path.join(work, "scene", "demo.ma"))
        return work, wav

    def test_a_clip_keyed_before_the_first_save_keeps_its_file(self):
        """REGRESSION (2026-11-27, demo recording): narration keyed in a scene
        named but not yet saved was stored relative to ``<work>/scene``; the
        first save marks Maya's open workspace (it writes ``workspace.mel``
        between ``kBeforeSave`` and ``kAfterSave``, measured mayapy 2025), the
        scene's project became ``<work>`` and the entry, never re-spelled,
        named a file one folder too high -- the FBX shipped without it. The
        hook here is installed before the scene was named, as the UI handler
        installs it: it re-spells from where the records are spelled now, to
        the project the file has once written."""
        from mayatk.audio_utils._audio_utils import AudioUtils

        work, wav = self._named_unsaved_scene_in_an_unmarked_workspace()
        track = AudioUtils.add_clip(wav, 1)
        cmds.file(save=True, type="mayaAscii", force=True)
        self.assertTrue(os.path.isfile(os.path.join(work, "workspace.mel")))
        self.assertTrue(self._same(DataNodes.project_root(), work))
        found = AudioUtils.track_files([track])
        self.assertEqual(len(found), 1, AudioUtils.load_file_map())
        self.assertTrue(self._same(found[0][1], wav))

    def test_a_session_whose_first_record_follows_the_naming_saves_it_first(self):
        """The same scene in a session whose first record installs the hook
        (mayapy): a name with no file behind it is not a saved scene, so the
        save is its first -- its clip keeps its file and what was stamped
        unsaved is stamped with the file written."""
        from mayatk.audio_utils._audio_utils import AudioUtils

        DataNodes.remove_path_rebase()
        work, wav = self._named_unsaved_scene_in_an_unmarked_workspace()
        writers = ptk.SceneRecords.LIGHTMAP_WRITERS
        writers.save(DataNodes, {"a.exr": ""})
        track = AudioUtils.add_clip(wav, 1)
        cmds.file(save=True, type="mayaAscii", force=True)
        self.assertEqual(len(AudioUtils.track_files([track])), 1)
        self.assertEqual(writers.load(DataNodes), {"a.exr": "scene/demo.ma"})

    def _spy_workspace_saves(self, fail=False):
        """``cmds.workspace`` as is, recording each ``saveWorkspace`` the hook
        asks for -- refused like an unwritable root's (``Cannot Save
        Workspace.``, measured mayapy 2025) when *fail*. Returns the record."""
        real, asked = cmds.workspace, []

        def workspace(*args, **kwargs):
            if kwargs.get("saveWorkspace"):
                asked.append(kwargs)
                if fail:
                    raise RuntimeError("Cannot Save Workspace.")
            return real(*args, **kwargs)

        patcher = mock.patch.object(cmds, "workspace", side_effect=workspace)
        patcher.start()
        self.addCleanup(patcher.stop)
        return asked

    def test_a_marker_maya_cannot_write_costs_the_save_nothing(self):
        """Review 2026-11-27: the marking ran inside the hook's one ``try``, so
        a root Maya cannot write -- where its own save still succeeds,
        unmarked -- skipped the re-spelling, the first save's stamps and the
        pending files. It is asked, refused, and the save goes on."""
        self._named_unsaved_scene_in_an_unmarked_workspace()
        writers = ptk.SceneRecords.LIGHTMAP_WRITERS
        writers.save(DataNodes, {"a.exr": ""})
        asked = self._spy_workspace_saves(fail=True)
        cmds.file(save=True, type="mayaAscii", force=True)
        self.assertEqual(len(asked), 1, "the marker was asked for")
        self.assertNotEqual(writers.load(DataNodes), {"a.exr": ""}, "stamped")

    def test_a_save_outside_the_open_workspace_marks_nothing(self):
        """Marking moves no record of a scene saved into another project:
        Maya's own write is left to Maya."""
        self._named_unsaved_scene_in_an_unmarked_workspace()
        asked = self._spy_workspace_saves()
        self._save_as(os.path.join(self.proj_a, "scenes", "shot.ma"))
        self.assertEqual(asked, [])
        self.assertTrue(self._same(DataNodes.project_root(), self.proj_a))

    def test_a_save_that_names_no_file_marks_nothing(self):
        """A target of no name is no path: read as the working directory, it
        marked the open workspace whenever the process ran inside it (found in
        review)."""
        self._named_unsaved_scene_in_an_unmarked_workspace()
        asked = self._spy_workspace_saves()
        inside = os.path.join(cmds.workspace(query=True, rootDirectory=True), "scenes")
        os.makedirs(inside, exist_ok=True)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(inside)
        DataNodes._mark_open_workspace("")
        self.assertEqual(asked, [])

    def test_an_open_workspace_already_marked_is_not_written(self):
        previous = cmds.workspace(query=True, rootDirectory=True)
        self.addCleanup(cmds.workspace, previous, openWorkspace=True)
        cmds.workspace(self.proj_a.replace(os.sep, "/"), openWorkspace=True)
        asked = self._spy_workspace_saves()
        self._save_as(os.path.join(self.proj_a, "scenes", "shot.ma"))
        self.assertEqual(asked, [])

    def test_install_is_idempotent_and_remove_takes_it_out(self):
        DataNodes.install_path_rebase()
        self.assertEqual(len(DataNodes._rebase_state()["ids"]), 6)
        DataNodes.remove_path_rebase()
        self.assertEqual(DataNodes._rebase_state()["ids"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
