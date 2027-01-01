# !/usr/bin/python
# coding=utf-8
"""Persistence and restore engine for SmartBake's nondestructive manifest.

A *bake session* is a JSON record of everything a ``SmartBake.bake()`` call
changed, persisted as a string attr on the ``data_internal`` node so it
survives scene save/reopen (and never rides into the FBX — export-facing
attrs live on ``data_export``, which is not touched here).

Restore data lives **in the scene**, not beside it:

- Anything bake mutates in place (SDK curves converted by ``bakeResults``,
  a child's own visibility curve keyed over by the inherited-visibility
  pass) is *stashed* first: a disconnected ``duplicate()`` of the animCurve,
  registered via a message connection on the ``stash_registry`` node (never
  ``data_internal``: see ``_ensure_stash_registry``) and locked so
  *Optimize Scene Size* cannot purge it.
- Everything else is recorded as node/plug references (name + UUID, so
  renames don't break restore) plus scalar state (``nodeState``,
  ``ikBlend``, static visibility values).

``restore_session()`` reverses the most recent (or a named) session:
deletes the override layer, unmutes drivers to their recorded states,
re-enables IK handles, restores visibility, deletes baked base-layer
curves, reconnects the recorded driver network, and unstashes curves.

Why a manifest when the override layer is already nondestructive?
The layer only isolates the *baked keys* in layer mode. Everything else
SmartBake touches has no layer to hide behind:

- **Base-layer mode** converts SDK curves in place (the original node is
  deleted) and disconnects driver networks — only the stash + connection
  snapshot can rebuild them.
- **Inherited-visibility bake** keys the BASE layer by necessity (FBX
  ``BakeComplexAnimation`` doesn't evaluate visibility through layer
  blend nodes) and merges into the child's own vis curve when one exists.
- **Muted drivers** (``mute_drivers=True``) need their prior ``nodeState``
  values back, and **ikBlend** needs re-enabling after base-layer DIC.
- **Cross-session identity**: the manifest records *which* layer/nodes
  were SmartBake artifacts, so Unbake works after scene save/reopen
  without guessing from names.
"""

import itertools
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import pythontk as ptk

try:
    import maya.cmds as cmds
except ImportError:
    cmds = None

logger = logging.getLogger(__name__)

_session_counter = itertools.count()


# ---------------------------------------------------------------------------
# Node / plug references (rename-safe via UUID)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Manifest store (JSON on data_internal)
# ---------------------------------------------------------------------------


class _BakeSessionStoreInternal(object):
    """Internal helpers for BakeSessionStore."""

    @staticmethod
    def _trace_out_of_conversion(src_plug: str) -> str:
        """If *src_plug* sits on a unitConversion, return its real upstream plug.

        ``connectAttr`` re-inserts unit conversions automatically on restore, so
        recording the conversion node itself would only create a dangling
        reference once bake deletes it. It re-inserts them at the CURRENT
        working unit's factor, though, which is why the factor is recorded
        separately by :meth:`_conversion_factor` and pinned by
        :meth:`_pin_conversion`.
        """
        node = src_plug.partition(".")[0]
        if cmds.nodeType(node) == "unitConversion":
            upstream = (
                cmds.listConnections(
                    f"{node}.input", source=True, destination=False, plugs=True
                )
                or []
            )
            if upstream:
                return upstream[0]
        return src_plug

    @staticmethod
    def _trace_into_conversion(dst_plug: str) -> str:
        """If *dst_plug* sits on a unitConversion, return its real downstream plug."""
        node = dst_plug.partition(".")[0]
        if cmds.nodeType(node) == "unitConversion":
            downstream = (
                cmds.listConnections(
                    f"{node}.output", source=False, destination=True, plugs=True
                )
                or []
            )
            if downstream:
                return downstream[0]
        return dst_plug

    @staticmethod
    def _conversion_factor(plug: str) -> float:
        """``conversionFactor`` when *plug* IS a unitConversion's plug, else ``1.0``.

        For a SOURCE plug, which is how a traced connection reports one
        (``unitConversionN.output``). Recorded alongside every traced connection
        so :meth:`_pin_conversion` can put the graph's arithmetic back exactly
        as it was. To ask the same question of a DESTINATION plug — whose node
        is the driven transform, not the conversion — use
        :meth:`_incoming_factor`.
        """
        node = plug.partition(".")[0]
        if cmds.nodeType(node) == "unitConversion":
            return float(cmds.getAttr(f"{node}.conversionFactor"))
        return 1.0

    @staticmethod
    def _incoming_factor(plug: str) -> float:
        """``conversionFactor`` of the unitConversion FEEDING *plug*, else ``1.0``.

        The destination-plug counterpart of :meth:`_conversion_factor`, and the
        one an override-layer snapshot needs: it records driven channels
        (``mid_autoBend_GRP.translateY``), whose own node is a transform, so
        asking whether the PLUG is a conversion always answers "no" and would
        record a flat 1.0 — wiping a legitimately converted channel on restore
        (measured: an authored deg->rad angle came back at 1.0, ~57x off).
        """
        conv = _BakeSessionStoreInternal._feeding_conversion(plug)
        return float(cmds.getAttr(f"{conv}.conversionFactor")) if conv else 1.0

    @staticmethod
    def _reconnect(src: str, dst: str, factor: Optional[float] = None) -> None:
        """Connect *src* to *dst*, restoring the recorded conversion *factor*.

        Maya inserts a unitConversion whenever a unitless output meets a
        unit-typed (linear/angular) input, and sizes it from the working unit
        **at connect time** — which a restore has no reason to share with the
        moment the connection was authored: a rig authored in centimeters in
        a scene now worked in meters (the scene exporter's retired
        ``set_linear_unit`` task once made that gap routine, its revert
        staged to the END of the run). Reconnecting a rig's
        ``multiplyDivide.outputX -> transform.translateY`` link under meters
        then yields cf=100 where the scene had a direct connection, scaling
        that channel by 100 permanently once the scene is saved.

        Passing ``factor=None`` (a manifest written before this was recorded)
        leaves Maya's choice alone rather than guessing.
        """

        cmds.connectAttr(src, dst, force=True)
        _BakeSessionStoreInternal._pin_conversion(dst, factor)

    @staticmethod
    def _feeding_conversion(plug: str) -> str:
        """Name of the unitConversion feeding *plug*, or ``""`` if it is direct."""
        conns = (
            cmds.listConnections(plug, source=True, destination=False, plugs=True) or []
        )
        node = conns[0].partition(".")[0] if conns else ""
        return node if node and cmds.nodeType(node) == "unitConversion" else ""

    @staticmethod
    def _pin_conversion(dst: str, factor: Optional[float]) -> None:
        """Force the arithmetic feeding *dst* back to *factor* (``1.0`` = direct).

        Split out of :meth:`_reconnect` because the restore does not perform
        every reconnect itself: deleting an override animation layer makes MAYA
        re-establish the driver link, and it sizes any implicit unitConversion
        from the working unit in force at that moment. Layer mode therefore has
        to re-pin the factors it recorded, with no ``connectAttr`` of its own.

        ``factor=None`` (a manifest written before this was recorded) leaves
        Maya's choice alone rather than guessing.

        A pinned cf=1 node is left in place ON PURPOSE. It is arithmetically the
        direct link the scene authored, and deleting it to "tidy up" reintroduces
        the bug: measured under the export's meter unit, deleting the inert node
        makes Maya immediately insert a fresh one at cf=100 (driver 3.0 arrived
        as 300.0). Only a delete performed under centimeters comes back clean,
        and the restore does not control the working unit.
        """
        if factor is None:
            return

        inserted = _BakeSessionStoreInternal._feeding_conversion(dst)
        if inserted:
            if abs(cmds.getAttr(f"{inserted}.conversionFactor") - factor) > 1e-12:
                cmds.setAttr(f"{inserted}.conversionFactor", factor)
            return
        if abs(factor - 1.0) <= 1e-12:
            return

        # The connection carried a conversion but Maya declined to insert one,
        # because the working unit no longer matches the one it was authored
        # under. Rebuild it explicitly rather than silently dropping the factor.
        upstream = (
            cmds.listConnections(dst, source=True, destination=False, plugs=True) or []
        )
        if not upstream:
            return
        conv = cmds.createNode("unitConversion", name="restoredUnitConversion#")
        cmds.connectAttr(upstream[0], f"{conv}.input", force=True)
        cmds.connectAttr(f"{conv}.output", dst, force=True)
        # wiring the rebuilt node can itself trip Maya's implicit insertion; a
        # second conversion in the chain is neutralized so the net factor holds
        extra = _BakeSessionStoreInternal._feeding_conversion(dst)
        if extra and extra != conv:
            cmds.setAttr(f"{extra}.conversionFactor", 1.0)
        cmds.setAttr(f"{conv}.conversionFactor", factor)

    #: Every registry attr a stash was ever registered through: SmartBake's
    #: parked curves and Key Stash's clips. Scenes saved before the registries
    #: moved carry these ON ``data_internal`` (:meth:`_migrate_stash_registries`).
    _REGISTRY_ATTRS = ("smart_bake_stash", "key_stash_curves")

    @staticmethod
    def _ensure_stash_registry(attr: Optional[str] = None) -> str:
        """Get or create the stash registry node with a message-multi *attr*;
        return the node.

        The registries keep the parked curve copies alive, and they live on a
        node of their OWN rather than on ``data_internal``: Maya deletes a
        network node whose last input's source is deleted, so a registry on the
        records carrier took the shot store, audio maps and bake manifests with
        it when the one registered curve went -- unlocked by hand, or discarded
        by SmartBake itself after a no-op bake (measured 2026-09-18). Here an
        orphan delete takes an empty registry, which the next stash recreates.
        What a saved scene still registers on the carrier moves over first.

        Parameters:
            attr: Registry attribute name.  Defaults to SmartBake's
                :attr:`BakeSessionStore.STASH_REGISTRY_ATTR`; the key stash
                keeps its parked curves alive through a registry of its own on
                the same node.
        """
        _BakeSessionStoreInternal._migrate_stash_registries()
        node = _BakeSessionStoreInternal._registry_node()
        _BakeSessionStoreInternal._add_registry_attr(
            node, attr or BakeSessionStore.STASH_REGISTRY_ATTR
        )
        return node

    #: Marks the registry node, which is found by what it is rather than by a
    #: name: another node can hold the name (Maya then suffixes ours), and a
    #: name lookup would create a fresh registry on every call after that.
    _REGISTRY_MARKER = "stashRegistry"

    @staticmethod
    def _registry_node() -> str:
        """The stash registry network node, created on first use -- outside the
        undo queue, like the carrier: it is infrastructure, not a tool's edit --
        and name-locked, as the carrier is. A registration still rides the
        tool's own chunk: undoing a stash deletes the node WITH its connections
        and a redo restores both (measured, so the registry never strands a
        redo)."""
        from mayatk.core_utils._core_utils import CoreUtils

        marker, name = (
            _BakeSessionStoreInternal._REGISTRY_MARKER,
            BakeSessionStore.REGISTRY_NODE,
        )
        # By its own name first: a pattern is matched against every node of the
        # scene, once for each curve a stash parks.
        for pattern in (name, f"{name}*"):
            for node in cmds.ls(pattern, type="network") or []:
                if cmds.attributeQuery(marker, node=node, exists=True):
                    return node
        with CoreUtils.undo_disabled():
            node = cmds.createNode(
                "network", name=BakeSessionStore.REGISTRY_NODE, skipSelect=True
            )
            cmds.addAttr(node, longName=marker, attributeType="bool")
            cmds.lockNode(node, lock=False, lockName=True)
        return node

    @staticmethod
    def _add_registry_attr(node: str, attr: str) -> None:
        """Add the message-multi registry *attr* to *node* when it is missing."""
        from mayatk.core_utils._core_utils import CoreUtils

        if cmds.attributeQuery(attr, node=node, exists=True):
            return
        with CoreUtils.undo_disabled():
            cmds.addAttr(
                node,
                longName=attr,
                attributeType="message",
                multi=True,
                indexMatters=False,
            )

    @staticmethod
    def _migrate_stash_registries(node: Optional[str] = None) -> int:
        """Move every stash a saved scene registers on ``data_internal`` onto the
        registry node; return how many moved.

        Idempotent -- nothing is left to move once the carrier has no registry
        attr -- and cheap enough for every read path. Never creates the carrier,
        and leaves a REFERENCED one alone (its file owns that fix). Run outside
        the undo queue: undoing it would put the hazard back. Each stash is
        registered on the new node BEFORE it leaves the old one, so it is never
        without a registration.

        Parameters:
            node: The carrier to empty; this scene's ``data_internal`` by
                default. A merge passes an imported module's carrier, whose
                stashes must be registered here before that carrier goes.
        """
        from mayatk.core_utils._core_utils import CoreUtils
        from mayatk.node_utils.data_nodes import DataNodes

        internal = node or DataNodes.get_internal_node(create=False)
        if not internal or not cmds.objExists(str(internal)):
            return 0
        internal = str(internal)
        legacy = [
            attr
            for attr in _BakeSessionStoreInternal._REGISTRY_ATTRS
            if cmds.attributeQuery(attr, node=internal, exists=True)
        ]
        if not legacy or cmds.referenceQuery(internal, isNodeReferenced=True):
            return 0
        moved = 0
        with CoreUtils.undo_disabled():
            registry = _BakeSessionStoreInternal._registry_node()
            for attr in legacy:
                # A layout fix must never cost the stash or bake it rides on: a
                # registry that will not move stays where it is, and says so.
                try:
                    _BakeSessionStoreInternal._add_registry_attr(registry, attr)
                    wires = (
                        cmds.listConnections(
                            f"{internal}.{attr}",
                            source=True,
                            destination=False,
                            plugs=True,
                            connections=True,
                        )
                        or []
                    )
                    for dst, src in zip(wires[0::2], wires[1::2]):
                        cmds.connectAttr(src, f"{registry}.{attr}", nextAvailable=True)
                        cmds.disconnectAttr(src, dst)
                        moved += 1
                    cmds.deleteAttr(f"{internal}.{attr}")
                except RuntimeError as error:
                    logger.warning(
                        f"Could not move the {attr!r} registry off {internal} "
                        f"({error}); its parked curves stay registered there."
                    )
        if moved:
            logger.info(
                f"Moved {moved} parked curve registration(s) off {internal} onto "
                f"{registry}."
            )
        return moved

    @staticmethod
    def _deregister(node: str) -> None:
        """Take *node* out of every stash registry it is in -- always BEFORE the
        node is deleted, so no registry ever loses a source to a delete."""
        for dst in (
            cmds.listConnections(
                f"{node}.message", source=False, destination=True, plugs=True
            )
            or []
        ):
            attr = dst.partition(".")[2].split("[")[0]
            if attr in _BakeSessionStoreInternal._REGISTRY_ATTRS:
                cmds.disconnectAttr(f"{node}.message", dst)

    @staticmethod
    def _numbers(plug: str) -> List[str]:
        """The plugs of the numbers a compound *plug* is made of, in their order
        (``b.t.translateX``...); none for a single number."""
        node, _, attr = plug.partition(".")
        leaf = attr.rpartition(".")[2].partition("[")[0]
        try:
            numbers = cmds.attributeQuery(leaf, node=node, listChildren=True) or []
        except RuntimeError:  # an alias (a blend shape's weight) cannot be asked
            numbers = []
        return [f"{plug}.{number}" for number in numbers]

    @staticmethod
    def _drop_unread(conversions: Iterable[str]) -> None:
        """Delete each of *conversions* (``unitConversion`` nodes) nothing reads; one
        of a referenced file, or locked, stays."""
        for node in filter(None, conversions):
            if (
                cmds.objExists(node)
                and not cmds.referenceQuery(node, isNodeReferenced=True)
                and not cmds.lockNode(node, query=True, lock=True)[0]
                and not cmds.listConnections(f"{node}.output", source=False, destination=True)
            ):
                cmds.delete(node)

    @staticmethod
    def _delete_plug_curves(plug: str) -> int:
        """Delete animCurves directly connected to *plug*. Returns count."""
        curves = (
            cmds.listConnections(plug, source=True, destination=False, type="animCurve")
            or []
        )
        existing = [c for c in curves if cmds.objExists(c)]
        if existing:
            cmds.delete(existing)
        return len(existing)


class BakeSessionStore(_BakeSessionStoreInternal):
    """LIFO stack of bake-session manifests on the ``data_internal`` node."""

    ATTR = ptk.SceneRecords.SMART_BAKE_SESSIONS.key
    STASH_REGISTRY_ATTR = "smart_bake_stash"
    #: The network node the stash registries live on (never ``data_internal``;
    #: see ``_ensure_stash_registry``).
    REGISTRY_NODE = "stash_registry"
    SCHEMA_VERSION = 4  # 2: adds the 'matrix' (offsetParentMatrix) bucket;
    # 3: adds 'flatten' (sheared matrix drives world-fitted under a shear-free
    # ancestor -- WorldFitBake records); 4: a 'matrix' entry may hold the
    # 'offset' an UNCONNECTED offsetParentMatrix had (SmartBake.fold_offsets)
    # in place of the 'source' plug a drive is reconnected to

    @classmethod
    def load(cls) -> List[dict]:
        """Return all persisted sessions (oldest first)."""
        from mayatk.node_utils.data_nodes import DataNodes

        _BakeSessionStoreInternal._migrate_stash_registries()
        spec = ptk.SceneRecords.SMART_BAKE_SESSIONS
        if not spec.is_present(DataNodes):
            return []
        sessions = spec.load(DataNodes)
        if sessions is None:
            logger.warning("SmartBake: session manifest is corrupt; ignoring.")
            return []
        return sessions if isinstance(sessions, list) else []

    @classmethod
    def save(cls, sessions: List[dict]) -> None:
        from mayatk.node_utils.data_nodes import DataNodes

        ptk.SceneRecords.SMART_BAKE_SESSIONS.save(DataNodes, sessions)

    @classmethod
    def push(cls, session: dict) -> None:
        sessions = cls.load()
        sessions.append(session)
        cls.save(sessions)

    @classmethod
    def peek(cls, session_id: Optional[str] = None) -> Optional[dict]:
        """Return the latest session (or the one matching *session_id*;
        ``ptk.SceneRecords.peek_entry``)."""
        return ptk.SceneRecords.peek_entry(cls.load(), session_id)

    @classmethod
    def pop(cls, session_id: Optional[str] = None) -> Optional[dict]:
        """Remove and return the latest session (or the matching one;
        ``ptk.SceneRecords.pop_entry``), saving only when one was taken."""
        sessions = cls.load()
        count = len(sessions)
        session = ptk.SceneRecords.pop_entry(sessions, session_id)
        if len(sessions) != count:
            cls.save(sessions)
        return session

    @classmethod
    def list_ids(cls) -> List[str]:
        return [s.get("id") for s in cls.load() if s.get("id")]

    # ---- scene-record crossings (``DataNodes.OWNERS``) -----------------

    @classmethod
    def merge_carrier(cls, carriers, other, ctx) -> None:
        """Another scene's carriers merged here: the stashes a scene saved
        before the registries moved still registers on its ``data_internal``
        move to this scene's stash registry before that carrier is deleted
        (a stash is never without a registration)."""
        node = carriers.get(ptk.Scope.PRIVATE)
        if node:
            _BakeSessionStoreInternal._migrate_stash_registries(node)

    @classmethod
    def discard_carrier(cls, carriers, other, ctx) -> None:
        """Another scene's bake sessions were dropped: delete the curves they
        parked, which no session can restore any more."""
        deleted = 0
        for session in other.get(ptk.SceneRecords.SMART_BAKE_SESSIONS) or []:
            for record in cls._stash_records(session):
                if BakeSessionStore.resolve_ref(record.get("stash")):
                    cls.discard_stash(record)
                    deleted += 1
        if deleted:
            ctx.note(
                f"SmartBake: {deleted} parked curve(s) of the other scene deleted."
            )

    @staticmethod
    def _stash_records(value: Any) -> List[dict]:
        """Every stash record in a session, wherever its bucket keeps it
        (``stashed_curves``, a visibility entry's, a matrix entry's): a dict
        whose ``stash`` is a node reference."""
        found: List[dict] = []
        if isinstance(value, dict):
            stash = value.get("stash")
            if isinstance(stash, dict) and "uuid" in stash:
                found.append(value)
            for item in value.values():
                found.extend(BakeSessionStore._stash_records(item))
        elif isinstance(value, list):
            for item in value:
                found.extend(BakeSessionStore._stash_records(item))
        return found

    @classmethod
    def new_session_id(cls) -> str:
        stamp = time.strftime("%Y%m%d%H%M%S")
        return f"sb_{stamp}_{next(_session_counter)}"

    @staticmethod
    def node_ref(node: str) -> Dict[str, Optional[str]]:
        """Return a rename-safe reference ``{"name", "uuid"}`` for *node*."""
        uuids = cmds.ls(node, uuid=True) or []
        return {"name": str(node), "uuid": uuids[0] if uuids else None}

    @staticmethod
    def resolve_ref(ref: Optional[Dict[str, Optional[str]]]) -> Optional[str]:
        """Resolve a :func:`node_ref` back to a live node name, or ``None``."""
        if not ref:
            return None
        uuid = ref.get("uuid")
        if uuid:
            found = cmds.ls(uuid)
            if found:
                return found[0]
        name = ref.get("name")
        if name and cmds.objExists(name):
            return name
        return None

    @staticmethod
    def plug_ref(plug: str) -> Dict[str, Optional[str]]:
        """Return a rename-safe reference ``{"name", "uuid", "attr"}`` for *plug*.

        Callers that record a CONNECTION additionally stamp ``"conv"`` onto the
        returned dict — the conversion factor that edge carried — so that
        :meth:`_reconnect` can restore the graph's arithmetic.
        """
        node, _, attr = plug.partition(".")
        ref = BakeSessionStore.node_ref(node)
        ref["attr"] = attr
        return ref

    @staticmethod
    def resolve_plug(ref: Optional[Dict[str, Optional[str]]]) -> Optional[str]:
        """Resolve a :func:`plug_ref` back to ``"node.attr"``, or ``None``."""
        if not ref:
            return None
        node = BakeSessionStore.resolve_ref(ref)
        if not node:
            return None
        return f"{node}.{ref['attr']}"

    @staticmethod
    def stash_curve(curve: str) -> dict:
        """Duplicate *curve* into a locked, registered stash node.

        Records the curve's live input/output wiring (traced through
        unitConversion nodes, which ``connectAttr`` recreates on demand) so
        :func:`unstash_curve` can rebuild the original network.

        Returns:
            The stash record for the session manifest.
        """
        record: Dict[str, Any] = {
            "original_name": str(curve),
            "inputs": [],  # [[src plug_ref, attr-on-curve], ...]
            "outputs": [],  # [[attr-on-curve, dst plug_ref], ...]
        }

        in_pairs = (
            cmds.listConnections(
                curve, source=True, destination=False, plugs=True, connections=True
            )
            or []
        )
        for i in range(0, len(in_pairs), 2):
            dest_on_curve = in_pairs[i].partition(".")[2]
            src = _BakeSessionStoreInternal._trace_out_of_conversion(in_pairs[i + 1])
            src_ref = BakeSessionStore.plug_ref(src)
            src_ref["conv"] = _BakeSessionStoreInternal._conversion_factor(
                in_pairs[i + 1]
            )
            record["inputs"].append([src_ref, dest_on_curve])

        out_pairs = (
            cmds.listConnections(
                curve, source=False, destination=True, plugs=True, connections=True
            )
            or []
        )
        for i in range(0, len(out_pairs), 2):
            src_on_curve = out_pairs[i].partition(".")[2]
            dst = _BakeSessionStoreInternal._trace_into_conversion(out_pairs[i + 1])
            if src_on_curve == "message":
                continue
            dst_ref = BakeSessionStore.plug_ref(dst)
            dst_ref["conv"] = _BakeSessionStoreInternal._conversion_factor(
                out_pairs[i + 1]
            )
            record["outputs"].append([src_on_curve, dst_ref])

        dup = cmds.duplicate(curve, name=f"{curve}__smartBakeStash")[0]
        registry = _BakeSessionStoreInternal._ensure_stash_registry()
        cmds.connectAttr(
            f"{dup}.message",
            f"{registry}.{BakeSessionStore.STASH_REGISTRY_ATTR}",
            nextAvailable=True,
        )
        cmds.lockNode(dup, lock=True)
        record["stash"] = BakeSessionStore.node_ref(dup)
        return record

    @staticmethod
    def unstash_curve(
        record: dict,
        warnings: Optional[List[str]] = None,
        fallback_dst: Optional[str] = None,
    ) -> Optional[str]:
        """Reconnect a stashed curve into its recorded network.

        Unlocks and deregisters the stash node, renames it back to the original
        curve name (when free), then reconnects recorded inputs and outputs.
        If a recorded output destination no longer exists (e.g. bake deleted a
        pairBlend), *fallback_dst* is used when given, otherwise a warning is
        appended.

        Returns:
            The restored curve name, or ``None`` if the stash node is gone.
        """
        warnings = warnings if warnings is not None else []
        stash = BakeSessionStore.resolve_ref(record.get("stash"))
        if not stash:
            warnings.append(
                f"Stashed curve for '{record.get('original_name')}' not found — "
                "was it deleted manually?"
            )
            return None

        cmds.lockNode(stash, lock=False)
        _BakeSessionStoreInternal._deregister(stash)

        original = record.get("original_name")
        if original and not cmds.objExists(original):
            try:
                stash = cmds.rename(stash, original.rpartition("|")[2])
            except RuntimeError:
                # e.g. the original namespace no longer exists — reconnecting
                # under the stash name is still a full restore of the data.
                pass

        for src_ref, curve_attr in record.get("inputs", []):
            src = BakeSessionStore.resolve_plug(src_ref)
            if not src:
                warnings.append(
                    f"Input '{src_ref.get('name')}.{src_ref.get('attr')}' for restored "
                    f"curve '{stash}' no longer exists."
                )
                continue
            try:
                if not cmds.isConnected(src, f"{stash}.{curve_attr}"):
                    _BakeSessionStoreInternal._reconnect(
                        src, f"{stash}.{curve_attr}", src_ref.get("conv")
                    )
            except RuntimeError as e:
                warnings.append(
                    f"Could not reconnect '{src}' -> '{stash}.{curve_attr}': {e}"
                )

        connected_out = False
        for curve_attr, dst_ref in record.get("outputs", []):
            dst = BakeSessionStore.resolve_plug(dst_ref)
            if not dst:
                warnings.append(
                    f"Destination '{dst_ref.get('name')}.{dst_ref.get('attr')}' for "
                    f"restored curve '{stash}' no longer exists."
                )
                continue
            try:
                if not cmds.isConnected(f"{stash}.{curve_attr}", dst):
                    _BakeSessionStoreInternal._reconnect(
                        f"{stash}.{curve_attr}", dst, dst_ref.get("conv")
                    )
                connected_out = True
            except RuntimeError as e:
                warnings.append(
                    f"Could not reconnect '{stash}.{curve_attr}' -> '{dst}': {e}"
                )

        if not connected_out and fallback_dst:
            try:
                cmds.connectAttr(f"{stash}.output", fallback_dst, force=True)
                connected_out = True
            except RuntimeError as e:
                warnings.append(
                    f"Fallback reconnect '{stash}.output' -> '{fallback_dst}' failed: {e}"
                )

        return stash

    @staticmethod
    def discard_stash(record: dict) -> None:
        """Delete a stash node that is no longer needed (bake was a no-op).

        Deregistered first, as :meth:`unstash_curve` does: deleting a registry's
        last source deletes the registry with it, which on the old carrier took
        every record in the scene (measured on this exact path, 2026-09-18).
        """
        stash = BakeSessionStore.resolve_ref(record.get("stash"))
        if not stash:
            return
        try:
            cmds.lockNode(stash, lock=False)
            _BakeSessionStoreInternal._deregister(stash)
            cmds.delete(stash)
        except RuntimeError:
            pass

    @staticmethod
    def collect_upstream_curves(plug: str, passthrough_types: Set[str]) -> List[str]:
        """Return all animCurves feeding *plug*, traced through passthrough nodes.

        Walks source connections breadth-first: animCurves are collected
        (SDK curves, keys blending through a pairBlend, …); nodes whose type is
        in *passthrough_types* are traversed; anything else (constraints,
        expressions, motion paths) terminates the walk — those drivers survive
        bake and are handled by the connection snapshot instead.
        """
        from mayatk.node_utils.attributes._attributes import Attributes

        return Attributes.upstream_anim_curves(
            plug, passthrough_types=passthrough_types, plug_precise=False
        )

    @staticmethod
    def trace_source(plug: str) -> Tuple[Optional[str], Optional[float]]:
        """The driver feeding *plug* as ``(source plug, conversion factor)``,
        looking THROUGH a unitConversion -- the plug a restore reconnects, and
        the factor it pins (Maya sizes a re-inserted conversion from the
        working unit at connect time, see :meth:`reconnect`).  ``(None,
        None)`` for a plug nothing drives.  The one answer every recorder of a
        cut connection should take: recording the conversion node itself
        leaves a dangling name once the cut orphans it."""
        direct = (
            cmds.listConnections(plug, source=True, destination=False, plugs=True)
            or [None]
        )[0]
        if not direct:
            return None, None
        return (
            _BakeSessionStoreInternal._trace_out_of_conversion(direct),
            _BakeSessionStoreInternal._conversion_factor(direct),
        )

    @staticmethod
    def reconnect(src: str, dst: str, factor: Optional[float] = None) -> None:
        """Connect *src* to *dst* and put the recorded conversion *factor*
        back (:meth:`trace_source`'s) -- ``None`` leaves Maya's choice."""
        _BakeSessionStoreInternal._reconnect(src, dst, factor)

    @staticmethod
    def split_whole_wire(plug: str, wires: List[List[dict]]) -> Optional[List[str]]:
        """Wire the numbers of a compound one by one, where one wire drives it whole.

        An animation layer and ``bakeResults`` key a number's own plug, and leave
        one whose compound (``translate``) is wired as a whole alone. A number that
        has a wire of its own beside the whole's (a key, a layer) plays that one, and
        keeps it.

        Parameters:
            plug: The compound's plug (``b.t``).
            wires: Gets the wire's ``[src plug_ref, dst plug_ref]`` before the scene
                changes, for :meth:`join_whole_wire`.

        Returns:
            The numbers' short names, each with its own wire now. Empty where *plug*
            is a single number, or no wire drives it whole. ``None`` where that wire
            cannot be split (a locked number, a source of another shape, a referenced
            node: Maya then writes the bake into the reference's edits): it is left as
            it was.
        """
        into = _BakeSessionStoreInternal._numbers(plug)
        source, factor = BakeSessionStore.trace_source(plug) if into else (None, None)
        if not source:
            return []
        out = _BakeSessionStoreInternal._numbers(source)
        node = plug.partition(".")[0]
        if (
            len(into) != len(out)
            or cmds.referenceQuery(node, isNodeReferenced=True)
            or any(cmds.getAttr(number, lock=True) for number in into)
        ):
            return None
        conversion = _BakeSessionStoreInternal._feeding_conversion(plug)
        wire = [BakeSessionStore.plug_ref(source), BakeSessionStore.plug_ref(plug)]
        wire[1].update(conv=factor, split=[])  # which numbers it wires
        wires.append(wire)
        try:
            cmds.disconnectAttr(f"{conversion}.output" if conversion else source, plug)
            for i, number in enumerate(into):
                if not cmds.listConnections(number, source=True, destination=False):
                    _BakeSessionStoreInternal._reconnect(out[i], number, factor)
                    wire[1]["split"].append(i)
        except RuntimeError:  # a locked wire
            BakeSessionStore.join_whole_wire(*wire)
            wires.remove(wire)
            return None
        _BakeSessionStoreInternal._drop_unread([conversion])
        return [
            cmds.attributeQuery(number.rpartition(".")[2], node=node, shortName=True)
            for number in into
        ]

    @staticmethod
    def join_whole_wire(src_ref: dict, dst_ref: dict) -> str:
        """Wire a compound whole again (:meth:`split_whole_wire`'s record), in place of
        the wires the split gave its numbers. Returns what it joined, ``"src -> dst"``.

        Raises:
            RuntimeError: Maya refused the wire, an end of it is gone, or one of those
                numbers is driven otherwise since (keyed, on a layer): all is left so.
        """
        source = BakeSessionStore.resolve_plug(src_ref)
        plug = BakeSessionStore.resolve_plug(dst_ref)
        if not source or not plug:
            gone = src_ref if not source else dst_ref
            raise RuntimeError(f"'{gone.get('name')}.{gone.get('attr')}' no longer exists")
        out, into = map(_BakeSessionStoreInternal._numbers, (source, plug))
        singles = []
        for i in dst_ref["split"]:
            if not cmds.isConnected(out[i], into[i], ignoreUnitConversion=True):
                raise RuntimeError(f"'{into[i]}' is driven otherwise since the bake")
            wired = cmds.listConnections(into[i], source=True, destination=False, plugs=True)
            singles.append((wired[0], into[i]))
        # The numbers first: Maya cannot undo a wire onto a compound whose numbers were
        # wired by it. Their conversions go last, so the source always has a reader.
        for wired, number in singles:
            cmds.disconnectAttr(wired, number)
        _BakeSessionStoreInternal._reconnect(source, plug, dst_ref.get("conv"))
        nodes = {wired.partition(".")[0] for wired, _ in singles}
        _BakeSessionStoreInternal._drop_unread(
            node for node in nodes if cmds.nodeType(node) == "unitConversion"
        )
        return f"{source} -> {plug}"

    @staticmethod
    def snapshot_connections(plug: str) -> List[List[dict]]:
        """Record incoming connection pairs for *plug* (and its parent compound).

        animCurve sources are skipped — they are handled by the stash mechanism.
        unitConversion sources are traced through to the real driver plug.

        Returns:
            List of ``[src plug_ref, dst plug_ref]`` pairs.
        """
        pairs: List[List[dict]] = []
        plugs_to_check = [plug]

        node, _, attr = plug.partition(".")
        try:
            parents = cmds.attributeQuery(attr, node=node, listParent=True) or []
        except RuntimeError:
            parents = []  # alias attrs (e.g. blendShape weight names) can't be queried
        if parents:
            plugs_to_check.append(f"{node}.{parents[0]}")

        for p in plugs_to_check:
            conns = (
                cmds.listConnections(
                    p, source=True, destination=False, plugs=True, connections=True
                )
                or []
            )
            for i in range(0, len(conns), 2):
                dst = conns[i]
                src = _BakeSessionStoreInternal._trace_out_of_conversion(conns[i + 1])
                src_node = src.partition(".")[0]
                if cmds.nodeType(src_node).startswith("animCurve"):
                    continue
                dst_ref = BakeSessionStore.plug_ref(dst)
                dst_ref["conv"] = _BakeSessionStoreInternal._conversion_factor(
                    conns[i + 1]
                )
                pairs.append([BakeSessionStore.plug_ref(src), dst_ref])
        return pairs

    @staticmethod
    def snapshot_conversions(node: str, channels: Iterable[str]) -> Dict[str, Any]:
        """Record the unit-conversion factor on each of *node*'s *channels*.

        The override-layer bake leaves the original wiring live under the
        layer's blend node, so :meth:`snapshot_connections` has nothing to
        record — but deleting that layer makes Maya rebuild the direct link and
        re-derive any implicit unitConversion from the working unit then in
        force. Recording the factors up front lets the restore put the graph's
        arithmetic back regardless of who performed the reconnect.

        Returns:
            ``{"ref": node_ref, "conv": {channel: factor}}``.
        """
        return {
            "ref": BakeSessionStore.node_ref(node),
            "conv": {
                channel: _BakeSessionStoreInternal._incoming_factor(f"{node}.{channel}")
                for channel in channels
            },
        }

    @staticmethod
    def remove_override_layer(
        session: dict,
        layer: Optional[str] = None,
        warnings: Optional[List[str]] = None,
    ) -> Optional[str]:
        """Delete a bake's override layer and put back the conversions it hid.

        Deleting the layer makes MAYA rebuild each driver link, sizing any
        implicit unitConversion from the CURRENT working unit -- meters during
        an export, where the scene authored them in centimeters (a cf=100 on
        the loom auto-bend channels). So the factors the session recorded
        before the bake (``layer_conversions``) are re-pinned right after.
        The root layer Maya made with the bake's (marked as the bake's when the
        scene had no layer before) goes once no layer is under it, however its
        layer went, so a scene with no layers has none again; a root that stood
        before the bake is the scene's own.
        Step 1 of :meth:`restore_session`, and the whole of what a caller
        holding only the layer has left to do when that restore fails.

        Parameters:
            session: The bake's manifest, or ``{}`` when none was recorded (the
                layer is then deleted with nothing to re-pin).
            layer: The layer to delete. Default: the session's
                ``override_layer``, whose absence is warned about.
            warnings: Appended to, one line per item that could not be put back.

        Returns:
            The deleted layer's name, or None when there was none to delete.
        """
        from mayatk.anim_utils._anim_utils import AnimUtils

        warnings = warnings if warnings is not None else []
        layer_ref = session.get("override_layer")
        if layer is None:
            if not layer_ref:
                return None
            layer = BakeSessionStore.resolve_ref(layer_ref)
            if not layer or not cmds.objExists(layer):
                warnings.append(
                    f"Override layer '{layer_ref.get('name')}' not found — "
                    "already deleted?"
                )
                AnimUtils._drop_made_root()  # gone by hand: its root goes still
                return None
        if not cmds.objExists(layer):
            AnimUtils._drop_made_root()
            return None
        cmds.delete(layer)
        AnimUtils._drop_made_root()
        for entry in session.get("layer_conversions", []):
            obj = BakeSessionStore.resolve_ref(entry.get("ref"))
            if not obj:
                warnings.append(
                    f"Layer-baked object '{entry.get('ref', {}).get('name')}' not "
                    "found — unit conversions on it were not restored."
                )
                continue
            for channel, factor in (entry.get("conv") or {}).items():
                try:
                    _BakeSessionStoreInternal._pin_conversion(
                        f"{obj}.{channel}", factor
                    )
                except RuntimeError as e:
                    warnings.append(
                        f"Could not restore the unit conversion on "
                        f"'{obj}.{channel}': {e}"
                    )
        return layer

    @staticmethod
    def restore_session(session: dict) -> "RestoreResult":
        """Reverse everything recorded in *session*. See module docstring."""
        result = RestoreResult(session_id=session.get("id"))

        # A newer writer's session holds buckets this reader does not know
        # (schema 3 added the flatten -- reparented, re-wired nodes): silently
        # skipping them would report success with the hierarchy still moved.
        written = int(session.get("version") or 1)
        if written > BakeSessionStore.SCHEMA_VERSION:
            msg = (
                f"Bake session '{result.session_id}' was written by a newer "
                f"mayatk (session schema {written}, this one reads up to "
                f"{BakeSessionStore.SCHEMA_VERSION}); restoring it here would "
                "leave part of the bake in place. Update mayatk to restore it."
            )
            result.refused = True
            result.warnings.append(msg)
            logger.warning(msg)
            return result

        if not session.get("restorable", True):
            msg = (
                f"Bake session '{result.session_id}' was destructive "
                "(delete_inputs=True) — driver nodes were deleted and cannot be "
                "rebuilt from the manifest."
            )
            backup = session.get("backup_path")
            if backup:
                msg += f" A pre-bake backup was saved: {backup}"
            result.warnings.append(msg)
            logger.warning(msg)
            return result

        # 1. Override layer — deleting it removes the baked layer curves and
        # blend nodes; Maya restores the direct driver connections.
        result.restored_layer = BakeSessionStore.remove_override_layer(
            session, warnings=result.warnings
        )

        # 2. Base-layer baked curves — delete before reconnecting so orphaned
        # baked curves don't linger after force-connects.
        for entry in session.get("baked_plugs", []):
            node = BakeSessionStore.resolve_ref(entry.get("ref"))
            if not node:
                result.warnings.append(
                    f"Baked object '{entry.get('ref', {}).get('name')}' not found."
                )
                continue
            for channel in entry.get("channels", []):
                _BakeSessionStoreInternal._delete_plug_curves(f"{node}.{channel}")

        # 2b. Matrix drives — drop the baked t/r/s, put back whatever those
        # channels held before, and reconnect the offsetParentMatrix network
        # the bake neutralized. Order matters: the baked curves must go first,
        # or the restored static values would be overridden by them.
        for entry in session.get("matrix", []):
            obj = BakeSessionStore.resolve_ref(entry.get("object"))
            if not obj:
                result.warnings.append(
                    f"Matrix-baked object "
                    f"'{entry.get('object', {}).get('name')}' not found."
                )
                continue
            for channel in entry.get("channels", []):
                _BakeSessionStoreInternal._delete_plug_curves(f"{obj}.{channel}")
            for record in entry.get("stashes", []):
                restored = BakeSessionStore.unstash_curve(
                    record, warnings=result.warnings
                )
                if restored:
                    result.unstashed.append(restored)
            for channel, value in (entry.get("originals") or {}).items():
                try:
                    cmds.setAttr(f"{obj}.{channel}", value)
                except RuntimeError as e:
                    result.warnings.append(f"Could not reset '{obj}.{channel}': {e}")
            # Optional fields (additive, absent in older manifests): the bake
            # neutralizes segmentScaleCompensate with the OPM and zeroes the
            # stale shear channel its xform writes leave behind.
            if entry.get("ssc") is not None:
                try:
                    cmds.setAttr(f"{obj}.segmentScaleCompensate", entry["ssc"])
                except RuntimeError as e:
                    result.warnings.append(f"Could not reset SSC on '{obj}': {e}")
            if entry.get("shear_was") is not None:
                try:
                    cmds.setAttr(f"{obj}.shear", *entry["shear_was"])
                except RuntimeError as e:
                    result.warnings.append(f"Could not reset shear on '{obj}': {e}")
            dst = f"{obj}.offsetParentMatrix"
            if entry.get("offset") is not None:
                # An unconnected offset (a write's fold): its value goes back.
                try:
                    cmds.setAttr(dst, entry["offset"], type="matrix")
                    result.matrix_restored.append(obj)
                except RuntimeError as e:
                    result.warnings.append(f"Could not reset '{dst}': {e}")
                continue
            src = BakeSessionStore.resolve_plug(entry.get("source"))
            if not src:
                result.warnings.append(
                    f"offsetParentMatrix source for '{obj}' no longer exists."
                )
                continue
            try:
                cmds.connectAttr(src, dst, force=True)
                result.matrix_restored.append(obj)
            except RuntimeError as e:
                result.warnings.append(f"Could not reconnect '{src}' -> '{dst}': {e}")

        # 2c. Flattened drives -- sheared folds the bake world-fitted under a
        # shear-free ancestor (WorldFitBake records, reversed LIFO): the fitted
        # curves go, each node returns to its parent, and its orients, values
        # and wiring (offsetParentMatrix included) come back.
        flatten = session.get("flatten") or []
        if flatten:
            from mayatk.anim_utils.world_fit_bake import WorldFitBake

            result.flatten_restored, errors = WorldFitBake.restore(flatten)
            result.warnings.extend(f"Could not unflatten a node: {e}" for e in errors)

        # 3. Reconnect the recorded driver network (constraints, expressions,
        # motion paths — anything bake disconnected).
        for src_ref, dst_ref in session.get("connections", []):
            src = BakeSessionStore.resolve_plug(src_ref)
            dst = BakeSessionStore.resolve_plug(dst_ref)
            if not src or not dst:
                missing = src_ref if not src else dst_ref
                result.warnings.append(
                    f"Recorded connection endpoint "
                    f"'{missing.get('name')}.{missing.get('attr')}' no longer exists."
                )
                continue
            try:
                if not cmds.isConnected(src, dst):
                    _BakeSessionStoreInternal._reconnect(src, dst, dst_ref.get("conv"))
                result.reconnected.append(f"{src} -> {dst}")
            except RuntimeError as e:
                result.warnings.append(f"Could not reconnect '{src}' -> '{dst}': {e}")

        # 3b. The compounds the bake wired number by number: whole again. Additive:
        # a reader that does not know the bucket leaves the numbers' own wires, which
        # carry the same motion.
        for src_ref, dst_ref in session.get("whole_wires", []):
            try:
                result.reconnected.append(
                    BakeSessionStore.join_whole_wire(src_ref, dst_ref)
                )
            except RuntimeError as e:
                result.warnings.append(
                    f"Could not wire '{dst_ref.get('name')}.{dst_ref.get('attr')}' "
                    f"whole again: {e}"
                )

        # 4. Unstash curves (SDKs, pairBlend-fed key curves).
        for record in session.get("stashed_curves", []):
            restored = BakeSessionStore.unstash_curve(record, warnings=result.warnings)
            if restored:
                result.unstashed.append(restored)

        # 5. Visibility.
        for entry in session.get("visibility", []):
            obj = BakeSessionStore.resolve_ref(entry.get("object"))
            if not obj:
                result.warnings.append(
                    f"Visibility object '{entry.get('object', {}).get('name')}' not found."
                )
                continue
            vis_plug = f"{obj}.visibility"
            _BakeSessionStoreInternal._delete_plug_curves(vis_plug)
            stash_record = entry.get("stash")
            if stash_record:
                restored = BakeSessionStore.unstash_curve(
                    stash_record, warnings=result.warnings, fallback_dst=vis_plug
                )
                if restored:
                    result.visibility_restored.append(obj)
            else:
                try:
                    cmds.setAttr(vis_plug, entry.get("original_value", 1.0))
                    result.visibility_restored.append(obj)
                except RuntimeError as e:
                    result.warnings.append(f"Could not restore '{vis_plug}': {e}")

        # 6. IK handles -- the bake hands each baked chain to its keys
        # (ikBlend 0), on a layer as on the base; put it back.
        for entry in session.get("ik_handles", []):
            handle = BakeSessionStore.resolve_ref(entry.get("ref"))
            if not handle:
                result.warnings.append(
                    f"IK handle '{entry.get('ref', {}).get('name')}' not found."
                )
                continue
            try:
                if not entry.get("had_incoming", False):
                    _BakeSessionStoreInternal._delete_plug_curves(f"{handle}.ikBlend")
                cmds.setAttr(f"{handle}.ikBlend", entry.get("ik_blend", 1.0))
                result.ik_restored.append(handle)
            except RuntimeError as e:
                result.warnings.append(f"Could not restore ikBlend on '{handle}': {e}")

        # 7. Unmute drivers to their recorded states.
        for entry in session.get("muted_drivers", []):
            node = BakeSessionStore.resolve_ref(entry.get("ref"))
            if not node:
                result.warnings.append(
                    f"Muted driver '{entry.get('ref', {}).get('name')}' not found."
                )
                continue
            try:
                if cmds.attributeQuery("nodeState", node=node, exists=True):
                    cmds.setAttr(f"{node}.nodeState", entry.get("prior_state", 0))
                    result.unmuted.append(node)
            except RuntimeError as e:
                result.warnings.append(f"Could not unmute '{node}': {e}")

        result.success = True
        return result


# ---------------------------------------------------------------------------
# Curve stashing
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Restore engine
# ---------------------------------------------------------------------------


@dataclass
class RestoreResult:
    """Result container for ``SmartBake.restore()``."""

    success: bool = False
    """True if the session was found, restorable, and processed."""

    refused: bool = False
    """True when the session was not attempted at all -- written by a newer
    mayatk than this reader -- so it must stay in the store for one that can
    read it, where a processed session (success or not) is popped."""

    session_id: Optional[str] = None
    """The session that was restored (or attempted)."""

    warnings: List[str] = field(default_factory=list)
    """Per-item issues (missing nodes, failed reconnects). Restore continues
    past these — they flag partial fidelity, not failure."""

    restored_layer: Optional[str] = None
    unmuted: List[str] = field(default_factory=list)
    reconnected: List[str] = field(default_factory=list)
    unstashed: List[str] = field(default_factory=list)
    visibility_restored: List[str] = field(default_factory=list)
    matrix_restored: List[str] = field(default_factory=list)
    flatten_restored: int = 0
    """How many flatten records (world-fitted nodes, parked IK handles) found
    their node and were reversed."""
    ik_restored: List[str] = field(default_factory=list)


# -----------------------------------------------------------------------------

if __name__ == "__main__":
    pass
