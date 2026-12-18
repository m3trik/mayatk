# !/usr/bin/python
# coding=utf-8
"""The Maya scene store: two carrier nodes behind ``ptk.SceneStoreBase``.

Every tool-authored scene record (``ptk.SceneRecords``) is stored here as a
string attribute on one of two nodes, and nothing else about a record --
its key, version, encoding, clear semantics -- is decided in this module:

- ``data_internal`` (:attr:`ptk.Scope.PRIVATE`), a ``network`` node.  A
  network node never serializes into an FBX, so what lives here persists
  with the scene and cannot leak into a deliverable.
- ``data_export`` (:attr:`ptk.Scope.DELIVERABLE`), a locked, hidden
  transform.  Its attrs ride into the FBX as user properties -- the one
  in-band metadata surface every consumer reads.

Producers and consumers never call this class for a record: they go through
the record's declaration (``ptk.SceneRecords.LIGHTMAPS.load(DataNodes)``,
``ptk.ExportSnapshot.publish(DataNodes, {...})``) and this class only answers
``read`` / ``write`` / ``values`` per scope, plus the carrier lifecycle a Maya
scene needs (resolution of a duplicate short name, the protection set, and a
keep-alive input so no keyed attribute's curve is ever the carrier's last
input) and the crossings -- another scene's records meeting this scene's
(``ptk.RecordTransfer``): a hand-off's sidecar sections, and the carriers a
referenced module brings along when its reference is imported.
"""

import logging
import os
import sys
from typing import Any, ClassVar, Dict, List, Mapping, Optional, Tuple


try:
    import maya.cmds as cmds
except ImportError:
    cmds = None

import pythontk as ptk

# from this package:
from mayatk.display_utils._display_utils import DisplayUtils

_Scope = ptk.Scope
logger = logging.getLogger(__name__)


class DataNodes(ptk.SceneStoreBase):
    """The two shared scene data nodes, as a ``ptk.SceneStoreBase``.

    Blender's ``btk.DataNodes`` is the name-and-behavior mirror; the record
    layer above both is shared, so a producer ported across DCCs changes
    nothing but the store it is handed.
    """

    #: The carriers' names, as ``ptk.SceneStoreBase.NAMES`` declares them.
    INTERNAL = ptk.SceneStoreBase.NAMES[_Scope.PRIVATE]
    EXPORT = ptk.SceneStoreBase.NAMES[_Scope.DELIVERABLE]

    _LOCATOR_ATTR = "data_export_locator"
    #: Message attr on ``data_internal`` fed by an undeletable default node.
    #: Maya deletes a ``network`` node when the source of its ONLY input
    #: connection is deleted -- measured 2026-09-18: a keyed audio-track enum
    #: whose animCurve was the carrier's sole input took the carrier, and every
    #: record on it, with it when that curve was cut. A permanent second input
    #: from ``time1`` makes the rule unreachable.
    _KEEP_ALIVE_ATTR = "keepAlive"
    _KEEP_ALIVE_SOURCE = "time1.message"

    # ------------------------------------------------------------------
    # Name resolution
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve(name: str) -> Optional[str]:
        """The scene's node for *name*, or ``None`` when it has none.

        The scene's carrier is the **root-level** node of the name, the one
        ``ensure_*`` creates (a DG node has no path, so it is always root
        level): one parented under a group is a grouped module's own, as a
        namespaced ``NS:data_export`` is a referenced module's, and is never
        adopted, written over or deleted (``ptk.SceneStoreBase.is_scene_carrier``,
        the rule every reader of a written file applies). A duplicate short
        name makes every bare-name plug query ambiguous (``attributeQuery`` and
        ``setAttr`` raise, ``getAttr`` returns a *list*), so the root one is
        then returned by its long path; the bare name when it is unique, so the
        public methods keep their stable short-name return values.
        """
        matches = cmds.ls(name, long=True) or []
        own = [path for path in matches if path.count("|") <= 1]
        if not own:
            return None
        return name if len(matches) == 1 else own[0]

    # ------------------------------------------------------------------
    # Node lifecycle
    # ------------------------------------------------------------------

    @classmethod
    def ensure_internal(cls) -> str:
        """Get or create the shared network node. Idempotent.

        The node's name is locked to prevent accidental renaming; the node
        itself stays unlocked so records can be written.  Created, locked and
        kept alive outside the undo queue: the carrier outlives any one tool's
        edit (created inside a tool's undo chunk, an undo of that chunk deleted
        it with every record other tools had written outside the queue since
        -- measured 2026-09-15).  A tool's own record writes still undo.

        Returns:
            str: Name of the ``data_internal`` network node.
        """
        from mayatk.core_utils._core_utils import CoreUtils

        name = cls.INTERNAL
        with CoreUtils.undo_disabled():
            node = cls._resolve(name)
            if node is None:
                # skipSelect: a data node is bookkeeping -- created mid-tool (a
                # record, a manifest), it must never steal the selection.
                node = cmds.createNode("network", name=name, skipSelect=True)
            node_str = str(node)
            # Migrate: older scenes may have the node fully locked.
            if cmds.lockNode(node_str, q=True, lock=True)[0]:
                cmds.lockNode(node_str, lock=False)
            cls._ensure_keep_alive(node_str)
            # Lock name only -- prevents rename, keeps attrs writable.
            cmds.lockNode(node_str, lock=False, lockName=True)
        return node_str

    @classmethod
    def _ensure_keep_alive(cls, node: str) -> None:
        """Give *node* its permanent input from an undeletable default node."""
        if not cmds.attributeQuery(cls._KEEP_ALIVE_ATTR, node=node, exists=True):
            cmds.addAttr(node, longName=cls._KEEP_ALIVE_ATTR, attributeType="message")
        plug = f"{node}.{cls._KEEP_ALIVE_ATTR}"
        if not cmds.listConnections(plug, source=True, destination=False):
            cmds.connectAttr(cls._KEEP_ALIVE_SOURCE, plug, force=True)

    @classmethod
    def ensure_export(cls) -> str:
        """Get or create the shared FBX export transform. Idempotent.

        A locked, hidden transform with a zero-scale locator shape (so
        *Optimize Scene Size* never deletes it as an empty transform), all nine
        transform channels locked and hidden, flagged ``hiddenInOutliner`` on
        transform and shape -- pipeline plumbing, not user content, while
        staying fully selectable and exportable by script.  The protection set
        is applied idempotently, so a pre-existing plain transform (hand-made
        or imported) heals to the same contract.  Created outside the undo
        queue for the reason :meth:`ensure_internal` gives.

        Returns:
            str: Name of the ``data_export`` transform.
        """
        from mayatk.core_utils._core_utils import CoreUtils

        # The WHOLE ensure runs outside the undo queue, like ensure_internal's:
        # creating only the transform outside it left the locator shape and the
        # locks inside the caller's chunk, so an undo stripped the carrier's
        # protection (Optimize Scene Size could delete it; it drew an Outliner
        # row again) while the node itself survived.
        with CoreUtils.undo_disabled():
            return cls._ensure_export(cls.EXPORT)

    @classmethod
    def _ensure_export(cls, name: str) -> str:
        """:meth:`ensure_export`'s body; the caller holds the undo guard."""
        node = cls._resolve(name)
        if node is None:
            # skipSelect, as ensure_internal: ``group -empty`` selected the new
            # transform, so the first record a tool wrote took the selection.
            node = cmds.createNode("transform", name=name, skipSelect=True)
        node_str = str(node)

        # Migrate: older scenes may have the node fully locked (attrs must
        # stay writable -- same migration ensure_internal performs).
        if cmds.lockNode(node_str, q=True, lock=True)[0]:
            cmds.lockNode(node_str, lock=False)

        shapes = cmds.listRelatives(node_str, shapes=True, fullPath=True) or []
        if not shapes:
            shape = cmds.createNode(
                "locator", name=f"{name}Shape", parent=node_str, skipSelect=True
            )
            for axis in "XYZ":
                cmds.setAttr(f"{shape}.localScale{axis}", 0)
            if not cmds.attributeQuery(cls._LOCATOR_ATTR, node=shape, exists=True):
                cmds.addAttr(shape, ln=cls._LOCATOR_ATTR, at="bool", dv=True)
                cmds.setAttr(f"{shape}.{cls._LOCATOR_ATTR}", True)

        for attr in ("translate", "rotate", "scale"):
            for axis in "XYZ":
                cmds.setAttr(
                    f"{node_str}.{attr}{axis}",
                    lock=True,
                    keyable=False,
                    channelBox=False,
                )

        # Keep the carrier out of the Outliner entirely (transform + shape).
        DisplayUtils.set_hidden_in_outliner(node_str)
        cmds.lockNode(node_str, lock=False, lockName=True)
        return node_str

    # ------------------------------------------------------------------
    # Node access (resolve without creating)
    # ------------------------------------------------------------------

    @classmethod
    def get_internal_node(cls, create: bool = True) -> Optional[str]:
        """The ``data_internal`` node (created when *create*), else ``None``.

        The sanctioned way to resolve the carrier without creating it -- a
        reader must never leave a stray node behind in a scene without data.
        """
        if create:
            return cls.ensure_internal()
        return cls._resolve(cls.INTERNAL) if cmds is not None else None

    @classmethod
    def get_export_node(cls, create: bool = True) -> Optional[str]:
        """The ``data_export`` node (created when *create*), else ``None``.

        The one place that applies the duplicate-name tie-break (see
        :meth:`_resolve`): a producer resolves WHERE TO WRITE here.
        """
        if create:
            return cls.ensure_export()
        return cls._resolve(cls.EXPORT) if cmds is not None else None

    @classmethod
    def get_export_nodes(cls) -> List[str]:
        """Every ``data_export`` carrier in the scene, canonical first (long paths).

        The plural of :meth:`get_export_node`, and a different question.
        Resolving *which carrier to write to* must collapse to exactly one (a
        duplicate short name makes every plug query ambiguous), but deciding
        *what to ship* must not: a referenced module publishes onto its own
        namespaced carrier, and ``cmds.ls("data_export")`` does not match
        ``NS:data_export`` at all -- so the single-carrier resolver reported
        "one carrier, and it is the root's" for a scene whose entire lightmap
        manifest lived on ``PROD_ROOM:data_export``, and a selection export
        shipped a GLB with no manifest that previewed UNLIT.

        Safe to ship several: the GLB reader resolves a channel by walking
        nodes for the key, and the conversion strips every node's FBX handoff
        block before writing its own.  Transforms only (never the locator
        shape), deduped, the scene's OWN carrier first: shallowest path, then
        un-namespaced before namespaced, then lexical -- the same order
        :meth:`get_export_node` picks, so the two agree on the canonical one.
        """
        if cmds is None:
            return []
        matches = (
            cmds.ls(
                cls.EXPORT,
                f"*:{cls.EXPORT}",
                long=True,
                recursive=True,
                type="transform",
            )
            or []
        )
        return sorted(
            set(matches),
            key=lambda path: (
                path.count("|"),
                ":" in path.rsplit("|", 1)[-1],
                path,
            ),
        )

    # ------------------------------------------------------------------
    # The store contract (ptk.SceneStoreBase)
    # ------------------------------------------------------------------

    @classmethod
    def _carrier(cls, scope: ptk.Scope, create: bool = False) -> Optional[str]:
        """The carrier node of *scope*, created on demand when *create*. The
        private carrier's first touch in a session installs the path hook
        (:meth:`ensure_path_rebase`): its records are what the hook keeps
        spelled for where the scene is written."""
        if cmds is None:
            return None
        if _Scope(scope) is _Scope.PRIVATE:
            cls.ensure_path_rebase()
            return cls.get_internal_node(create)
        return cls.get_export_node(create)

    @classmethod
    def read(cls, scope: ptk.Scope, key: str) -> Optional[str]:
        """The string channel *key* in *scope*, or ``None`` when the carrier,
        the attr or a value is absent.  A cleared channel reads as ``None``;
        a non-string attribute (a keyed enum, a weight float) is not a
        channel and reads as ``None`` too."""
        node = cls._carrier(scope)
        if node is None or not cmds.attributeQuery(key, node=node, exists=True):
            return None
        try:
            value = cmds.getAttr(f"{node}.{key}")
        except (RuntimeError, ValueError):
            return None  # a message / connection-only attr is no channel
        return value if isinstance(value, str) and value else None

    @classmethod
    def write(cls, scope: ptk.Scope, key: str, text: Optional[str]) -> Optional[str]:
        """Store *text* on *key* in *scope*.

        Creates the carrier and the attr on demand for a real *text*.  An
        empty *text* CLEARS: the attr is set to ``""`` when it exists and
        nothing is created otherwise -- a record can always be cleared without
        leaving an empty carrier behind.

        Returns:
            str | None: The carrier node, or ``None`` when a clear had nothing
            to clear.
        """
        if not text:
            node = cls._carrier(scope)
            if node is None:
                return None
            if cls._drop_retired_proxy(node, key):
                return node  # the retired pair IS the record; now it is gone
            if not cmds.attributeQuery(key, node=node, exists=True):
                return None
            cmds.setAttr(f"{node}.{key}", "", type="string")
            return node
        node = str(cls._carrier(scope, create=True))
        cls._drop_retired_proxy(node, key)
        if not cmds.attributeQuery(key, node=node, exists=True):
            cmds.addAttr(node, longName=key, dataType="string")
        cmds.setAttr(f"{node}.{key}", text, type="string")
        return node

    @classmethod
    def remove(cls, scope: ptk.Scope, key: str) -> bool:
        """Delete channel *key* from *scope*'s carrier outright -- the
        attribute itself, where :meth:`write` clears to ``""`` -- and say
        whether there was one (``ptk.SceneStoreBase.remove``): what
        ``migrate`` runs on a renamed or retired key, so no emptied old
        attribute is left behind. A locked or referenced attribute, which
        Maya will not delete, is cleared instead."""
        node = cls._carrier(scope)
        if node is None or not cmds.attributeQuery(key, node=node, exists=True):
            return False
        if cls._drop_retired_proxy(node, key):
            return True  # the pair, its private source included, is gone
        try:
            cmds.deleteAttr(f"{node}.{key}")
        except RuntimeError:
            return super().remove(scope, key)
        return True

    @classmethod
    def _drop_retired_proxy(cls, node: str, key: str) -> bool:
        """Drop a channel still stored the retired ``mirror_attr`` way;
        return whether one was there.

        Before 2026-07 a record could be authored on ``data_internal`` and
        exposed on ``data_export`` as a Maya PROXY of it.  A plain string attr
        cannot replace a proxy in place, and a write through the proxy lands on
        its private source while the FBX exports the proxy ambiguously -- so a
        write that finds one deletes it, and its now-purposeless private
        source, first.  Every record path heals this way, the export pipeline
        included; a no-op on every current scene.
        """
        plug = f"{node}.{key}"
        if not cmds.attributeQuery(key, node=node, exists=True) or not cmds.addAttr(
            plug, query=True, usedAsProxy=True
        ):
            return False
        cmds.deleteAttr(plug)
        # The retired mechanism named the source like the channel.
        internal = cls._resolve(cls.INTERNAL)
        if internal and cmds.attributeQuery(key, node=internal, exists=True):
            cmds.deleteAttr(f"{internal}.{key}")
        return True

    @classmethod
    def values(cls, scope: ptk.Scope) -> Dict[str, object]:
        """Every user-defined attribute value on the carrier of *scope* --
        string records and the non-string attrs some tools key on it (the
        audio tool's per-track enums, the emissive-group weights).  Message
        and connection-only attrs (the keep-alive, a registry) are skipped."""
        node = cls._carrier(scope)
        return {} if node is None else cls._node_values(node)

    @classmethod
    def _node_values(cls, node: str) -> Dict[str, object]:
        """:meth:`values` for one named carrier node."""
        result: Dict[str, object] = {}
        for attr in cmds.listAttr(node, userDefined=True) or []:
            if attr == cls._KEEP_ALIVE_ATTR:
                continue
            try:
                value = cmds.getAttr(f"{node}.{attr}")
            except (RuntimeError, ValueError):
                continue  # message / connection-only or unreadable attr
            if value is not None:
                result[attr] = value
        return result

    @classmethod
    def dump_export_nodes(cls, decode: bool = True) -> Dict[str, Dict[str, object]]:
        """Every ``data_export`` carrier's channels, keyed by node (long path).

        The plural of :meth:`dump`'s deliverable slice, as :meth:`get_export_nodes`
        is of :meth:`get_export_node`: an export ships every carrier, a referenced
        module's ``NS:data_export`` included, and ``dump`` reads only the
        canonical one. Same value rules as ``dump``: cleared channels skipped,
        strings JSON-decoded when *decode*. Creates nothing.
        """
        return {
            node: cls._dumped(cls._node_values(node), decode)
            for node in cls.get_export_nodes()
        }

    # ------------------------------------------------------------------
    # Crossings -- another scene's records meeting this scene's
    # ------------------------------------------------------------------

    #: The record owners (``ptk.SceneStoreBase.OWNERS``: what each hook means
    #: and when it runs) -- resolved lazily, like ``FbxUtils.PRODUCERS``.
    #: The host whose registered record owners join :attr:`OWNERS`
    #: (``ptk.SceneStoreBase.owner_rows``).
    HOST = "maya"
    OWNERS: Dict[str, Tuple[str, str]] = {
        ptk.SceneRecords.SHOT_STORE.key: (
            "mayatk.anim_utils.shots._shots",
            "ShotStore",
        ),
        ptk.SceneRecords.KEY_STASH.key: (
            "mayatk.anim_utils.key_stash._key_stash",
            "KeyStash",
        ),
        ptk.SceneRecords.SMART_BAKE_SESSIONS.key: (
            "mayatk.anim_utils.smart_bake.bake_session",
            "BakeSessionStore",
        ),
        ptk.SceneRecords.EMISSIVE_REGISTRY.key: (
            "mayatk.mat_utils.emissive_groups",
            "EmissiveGroups",
        ),
        # Its own record, declared there (``RECORDS``).
        "substance_sent_mesh": (
            "mayatk.mat_utils.substance_bridge._substance_engine",
            "SubstanceEngine",
        ),
    }

    @classmethod
    def carriers_in(cls, namespace: str) -> Dict[ptk.Scope, str]:
        """The carriers a referenced module keeps under *namespace*
        (``NS:data_internal`` / ``NS:data_export``), by scope; a scope it has
        none of is left out.  Creates nothing.  What ``merge_carriers`` /
        ``discard_carriers`` settle once the reference is imported."""
        ns = str(namespace or "").strip(":")
        found: Dict[ptk.Scope, str] = {}
        if cmds is None or not ns:
            return found
        for scope, name in cls.NAMES.items():
            kind = "network" if _Scope(scope) is _Scope.PRIVATE else "transform"
            matches = cmds.ls(f"{ns}:{name}", long=True, type=kind) or []
            if matches:
                found[_Scope(scope)] = matches[0]
        return found

    # -- the carrier hooks of ``ptk.SceneStoreBase``'s crossings --------------

    @classmethod
    def _live_carriers(cls, carriers: Mapping[Any, str]) -> Dict[ptk.Scope, str]:
        """*carriers* (node names) that exist, by scope, as long names."""
        found: Dict[ptk.Scope, str] = {}
        if cmds is None:
            return found
        for scope, node in (carriers or {}).items():
            live = cmds.ls(str(node), long=True) if node else []
            if live:
                found[_Scope(scope)] = live[0]
        return found

    @classmethod
    def _foreign_carriers(cls, carriers: Mapping[Any, str]) -> Dict[ptk.Scope, str]:
        """:meth:`_live_carriers` less this scene's own carrier of a scope --
        an import that stripped the namespace made the module's the scene's
        carrier when the scene had none."""
        found: Dict[ptk.Scope, str] = {}
        for scope, node in cls._live_carriers(carriers).items():
            own = cls._carrier(scope)
            if own and node == (cmds.ls(own, long=True) or [None])[0]:
                continue
            found[scope] = node
        return found

    @staticmethod
    def _shaped_as_export_carrier(node: str) -> bool:
        """Whether *node* has the ``data_export`` carrier's shape, as
        :meth:`ensure_export` makes it: a plain transform (a joint is not one)
        whose shapes are all locators, at least one. A name alone is no
        carrier: a user's mesh or joint may be called ``data_export1``."""
        if cmds.nodeType(node) != "transform":
            return False
        shapes = cmds.listRelatives(node, shapes=True, fullPath=True) or []
        return bool(shapes) and all(cmds.nodeType(s) == "locator" for s in shapes)

    @classmethod
    def _leftover_carriers(cls) -> Dict[str, Tuple[ptk.Scope, str]]:
        """Every carrier node beside the scene's own of its scope that no
        reference owns, by long name: what a plain import left -- a numbered
        ``data_export1``, a namespace it kept (``MOD:data_export``), a copy
        under a group. A copy is told by its name AND its shape: a
        ``data_export`` copy is a locator transform
        (:meth:`_shaped_as_export_carrier`), so a user's mesh or joint named
        like one is never offered. A referenced module's is its file's, and
        stays; so does one parenting other nodes, which are not a migration's
        to delete."""
        found: Dict[str, Tuple[ptk.Scope, str]] = {}
        if cmds is None:
            return found
        for scope, name in cls.NAMES.items():
            scope = _Scope(scope)
            kind = "network" if scope is _Scope.PRIVATE else "transform"
            own = cls._resolve(name)
            own = (cmds.ls(own, long=True) or [None])[0] if own else None
            nodes = cmds.ls(
                f"{name}*", f"*:{name}*", long=True, recursive=True, type=kind
            )
            for node in nodes or []:
                if node == own or not cls.is_carrier(node, scope):
                    continue
                if scope is _Scope.DELIVERABLE and not cls._shaped_as_export_carrier(
                    node
                ):
                    continue
                if cmds.referenceQuery(node, isNodeReferenced=True):
                    continue
                if cmds.listRelatives(node, children=True, type="transform"):
                    logger.warning(
                        "%s: a carrier an import left parents other nodes; "
                        "left as it is.",
                        node,
                    )
                    continue
                found[node] = (scope, node)
        return found

    @classmethod
    def _carrier_values(cls, carrier: str) -> Dict[str, object]:
        return cls._node_values(carrier)

    @classmethod
    def discard_if_empty(cls, scope: ptk.Scope) -> bool:
        """Delete the ``data_export`` carrier when every attribute it adds is
        an empty string, nothing drives one, and nothing hangs under it (a
        staged proxy) -- what an export leaves that made it only for a record
        it then cleared (the transient materials) -- so the scene is left as
        the export found it. A referenced carrier is its file's, and stays.
        Outside the undo queue, as :meth:`ensure_export` made it."""
        if cmds is None or _Scope(scope) is not _Scope.DELIVERABLE:
            return False
        node = cls._carrier(scope)
        if node is None or cmds.referenceQuery(node, isNodeReferenced=True):
            return False
        if cmds.listRelatives(node, children=True, type="transform"):
            return False
        for attr in cmds.listAttr(node, userDefined=True) or []:
            plug = f"{node}.{attr}"
            if cmds.listConnections(plug, source=True, destination=False):
                return False
            try:
                value = cmds.getAttr(plug)
            except (RuntimeError, ValueError):
                return False
            if not (isinstance(value, str) and not value):
                return False
        from mayatk.core_utils._core_utils import CoreUtils

        with CoreUtils.undo_disabled():
            cmds.lockNode(node, lock=False, lockName=False)
            cmds.delete(node)
        return True

    @classmethod
    def _rederive(cls, specs, ctx) -> None:
        """Produce *specs* again from the merged scene (authoring context,
        ``FbxUtils.publish``) -- the other copy spelled names as its own
        scene did."""
        from mayatk.env_utils.fbx_utils import FbxUtils

        try:
            FbxUtils.publish(
                FbxUtils.export_context(mode=ptk.ExportContext.AUTHORING), only=specs
            )
        except Exception as error:  # noqa: BLE001 - the merge stands without them
            logger.warning("Deliverable records not re-derived.", exc_info=True)
            ctx.note(f"Deliverable records were not produced again ({error}).")

    @classmethod
    def _delete_carrier(cls, carrier: str) -> None:
        """Delete another scene's carrier, its name unlocked first."""
        if not cmds.objExists(carrier):
            return
        try:
            cmds.lockNode(carrier, lock=False, lockName=False)
            cmds.delete(carrier)
        except RuntimeError:
            logger.warning("Could not delete the foreign carrier %s.", carrier)

    @classmethod
    def _drop_carrier_channels(cls, carrier: str, keys) -> None:
        """Delete the attributes *keys* from another scene's carrier -- what a
        merge brought in -- so it holds only the records that did not merge;
        a node lock is lifted first, its name lock kept."""
        if not cmds.objExists(carrier):
            return
        if (cmds.lockNode(carrier, query=True, lock=True) or [False])[0]:
            cmds.lockNode(carrier, lock=False, lockName=True)
        for key in keys:
            if cmds.attributeQuery(key, node=carrier, exists=True):
                cmds.deleteAttr(f"{carrier}.{key}")

    @classmethod
    def _crossing(cls):
        """One undo step for a settle."""
        from mayatk.core_utils._core_utils import CoreUtils

        return CoreUtils.undo_chunk()

    #: Attribute types :meth:`_carry_attributes` can recreate on another node.
    _MOVABLE_TYPES = (
        "bool",
        "long",
        "short",
        "byte",
        "enum",
        "float",
        "double",
        "doubleLinear",
        "doubleAngle",
        "time",
    )

    @classmethod
    def _carry_attributes(cls, carrier: str, scope: ptk.Scope, ctx) -> None:
        """Move *carrier*'s non-record user attributes -- a keyed audio-track
        enum, a group's keyed weight -- to this scene's carrier of *scope*,
        connections included; a name this scene's carrier already has stays
        behind, noted.  String channels are records (merged by rule), a
        message attribute is its owner's to carry (:attr:`OWNERS`), and a
        compound's children travel with nothing -- none is movable alone."""
        attrs = []
        for attr in cmds.listAttr(carrier, userDefined=True) or []:
            if attr == cls._KEEP_ALIVE_ATTR or cmds.attributeQuery(
                attr, node=carrier, listParent=True
            ):
                continue
            try:
                kind = cmds.getAttr(f"{carrier}.{attr}", type=True)
            except (RuntimeError, ValueError):
                continue
            if kind in cls._MOVABLE_TYPES:
                attrs.append(attr)
        if not attrs:
            return
        target = str(cls._carrier(scope, create=True))
        for attr in attrs:
            if cmds.attributeQuery(attr, node=target, exists=True):
                ctx.note(
                    f"{cls.name(scope)}.{attr}: this scene's own was kept; the "
                    "other scene's was not moved."
                )
                continue
            cls._clone_attribute(carrier, target, attr)
            cmds.copyAttr(
                carrier, target, attribute=[attr], values=True, inConnections=True
            )

    @staticmethod
    def _clone_attribute(src: str, dst: str, attr: str) -> None:
        """Add *attr* to *dst* shaped like *src*'s: type, enum names, hard and
        soft range, default and keyability."""
        plug = f"{src}.{attr}"
        kind = cmds.getAttr(plug, type=True)
        kwargs: Dict[str, Any] = {"longName": attr, "attributeType": kind}
        if kind == "enum":
            kwargs["enumName"] = ":".join(
                cmds.attributeQuery(attr, node=src, listEnum=True) or []
            )
        for exists, value, key in (
            ("minExists", "minimum", "minValue"),
            ("maxExists", "maximum", "maxValue"),
            ("softMinExists", "softMin", "softMinValue"),
            ("softMaxExists", "softMax", "softMaxValue"),
        ):
            if cmds.attributeQuery(attr, node=src, **{exists: True}):
                kwargs[key] = cmds.attributeQuery(attr, node=src, **{value: True})[0]
        default = cmds.attributeQuery(attr, node=src, listDefault=True)
        if default:
            kwargs["defaultValue"] = default[0]
        kwargs["keyable"] = bool(cmds.getAttr(plug, keyable=True))
        cmds.addAttr(dst, **kwargs)

    # ------------------------------------------------------------------
    # Project-relative paths
    # ------------------------------------------------------------------

    @classmethod
    def scene_path(cls) -> str:
        """The open scene's file, ``""`` while unsaved
        (``EnvUtils.saved_scene_path``) -- what the store's project root and
        writer stamp (``project_root`` / ``writer_stamp`` / ``written_here``,
        ``ptk.SceneStoreBase``) derive from: the project the scene FILE lives
        in, never the session's, which any other scene may have set."""
        from mayatk.env_utils._env_utils import EnvUtils

        return EnvUtils.saved_scene_path()

    # ------------------------------------------------------------------
    # The scene's project
    # ------------------------------------------------------------------
    # Here, beside the scene path, so every part that writes a file for the
    # scene resolves it without reaching up into env_utils -- and the one
    # owner of these names: a stand-in's save leaves temp from here too.

    #: Scene files opened in place of a source scene (the Reference Manager's
    #: open-as-new scratch twins in temp): normcased path -> that source
    #: (:meth:`set_scene_source`).
    _scene_sources: Dict[str, str] = {}

    @classmethod
    def set_scene_source(
        cls, scene: str, source: Optional[str] = None
    ) -> Optional[str]:
        """Record that the scene file *scene* stands in for the scene *source*;
        ``None`` forgets it. Returns the recorded source (absolute), or ``None``.

        A foreign scene the Reference Manager opens as new is a scratch copy in
        temp (``ptk.ScratchTwins``), but the work in it belongs to its source's
        project: :meth:`scene_project_root` resolves such a scene from its
        source. Held for the session. Recording one also arms the save that
        moves the copy out of temp: its FIRST save is a Save As into the source
        project's scenes folder (:meth:`twin_save_target`), so work never lands
        in temp. Twin of ``btk.DataNodes.set_scene_source``.
        """
        recorded = cls._record_scene_source(scene, source)
        if recorded:
            cls._arm_twin_save()
        return recorded

    @classmethod
    def _record_scene_source(
        cls, scene: str, source: Optional[str] = None
    ) -> Optional[str]:
        """The record alone (:meth:`set_scene_source` arms the save as well)."""
        if not scene:
            return None
        key = os.path.normcase(os.path.abspath(scene))
        if not source:
            cls._scene_sources.pop(key, None)
            return None
        cls._scene_sources[key] = os.path.abspath(source)
        return cls._scene_sources[key]

    @classmethod
    def scene_source(cls, scene: Optional[str] = None) -> Optional[str]:
        """The scene the scene file *scene* (default: the open one) stands in
        for (:meth:`set_scene_source`), or ``None``. Twin of
        ``btk.DataNodes.scene_source``."""
        if scene is None:
            scene = cls.scene_path()
        if not scene:
            return None
        return cls._scene_sources.get(os.path.normcase(os.path.abspath(scene)))

    @classmethod
    def twin_save_target(cls, scene: Optional[str] = None) -> Optional[str]:
        """Where a save of the stand-in *scene* (default: the open one) lands
        instead of temp, or ``None`` when it saves where it is.

        A scene opened in place of a source (:meth:`set_scene_source`) that
        lives in the temp root is a scratch twin: saved as it is, real work
        would sit in a folder the age sweep reclaims. Its first save goes to
        the source's project scenes folder under the twin's own name
        (``<stem>_<ext>.ma``: what it was converted from), never over a file
        already there. Twin of ``btk.DataNodes.twin_save_target``.

        Parameters:
            scene: The stand-in scene file.

        Returns:
            The path to save to, or ``None``.
        """
        if scene is None:
            scene = cls.scene_path()
        source = cls.scene_source(scene) if scene else None
        if not source or not ptk.TempArtifacts.contains(scene):
            return None
        ws = ptk.Workspace.for_scene(source, session_root=cls._session_root())
        if ws is None:
            return None
        folder = ws.scene_dir
        stem, ext = os.path.splitext(os.path.basename(scene))
        try:
            taken = os.listdir(folder)
        except OSError:
            taken = []
        return ptk.FileUtils.unique_path(folder, stem, ext, claims=taken)

    #: The scratch twin a redirected save is writing (:meth:`_redirect_twin_save`),
    #: forgotten once that save is written (:meth:`_forget_saved_twin`).
    _saving_twin: ClassVar[Optional[str]] = None

    @classmethod
    def _redirect_twin_save(cls) -> Optional[str]:
        """The before-save hook: a save of a scratch twin is renamed to its
        :meth:`twin_save_target` first, so Maya writes THAT file (the twin
        stays the untouched copy, discarded as such). Returns the new path.

        The twin's record is kept until the save is written
        (:meth:`_forget_saved_twin`, after the save): a save that fails leaves
        the twin standing in for its source as it did."""
        scene = cls.scene_path()
        target = cls.twin_save_target(scene)
        if not target:
            return None
        os.makedirs(os.path.dirname(target), exist_ok=True)
        cmds.file(rename=target)
        cls._saving_twin = scene
        import maya.api.OpenMaya as om

        om.MGlobal.displayInfo(
            f"Saved into the project instead of the temp copy: {target}"
        )
        return target

    @classmethod
    def _forget_saved_twin(cls) -> None:
        """The after-save hook: the twin a redirected save wrote into the
        project stands in for nothing any more. Maya calls it only for a save
        that was written."""
        twin, cls._saving_twin = cls._saving_twin, None
        if twin:
            cls._record_scene_source(twin, None)

    @staticmethod
    def _arm_twin_save() -> None:
        """Install the save hooks (:meth:`_redirect_twin_save` before a save,
        :meth:`_forget_saved_twin` after one) once a session; kept on
        ``__main__`` so a module reload does not add a second."""
        import __main__

        module = __name__

        def hooked(method):
            def hook(*_):
                # Resolved at call time: a reloaded module is a second class,
                # and the live one holds the redirect in progress.
                current = sys.modules.get(module)
                if current is not None:
                    getattr(current.DataNodes, method)()

            return hook

        try:
            import maya.api.OpenMaya as om
        except Exception:  # noqa: BLE001 - no Maya (mock tests, headless tooling)
            return
        message = om.MSceneMessage
        for attr, when, method in (
            ("_mayatk_twin_save_hook", message.kBeforeSave, "_redirect_twin_save"),
            ("_mayatk_twin_saved_hook", message.kAfterSave, "_forget_saved_twin"),
        ):
            if getattr(__main__, attr, None) is None:
                setattr(__main__, attr, message.addCallback(when, hooked(method)))

    @staticmethod
    def _session_root() -> Optional[str]:
        """Maya's active project root (``workspace -q -rd``), or ``None``."""
        try:
            root = cmds.workspace(q=True, rd=True) or ""
        except Exception:  # noqa: BLE001 - no Maya (headless tooling / mock tests)
            return None
        return os.path.normpath(root) if root and os.path.isdir(root) else None

    @classmethod
    def scene_workspace(cls) -> Optional[ptk.Workspace]:
        """The project the open scene's files belong to, as a ``ptk.Workspace``;
        ``None`` without one.

        ``ptk.Workspace.for_scene`` -- the one rule both DCCs share: the scene
        FILE's nearest ``workspace.mel``, else the active project when it holds
        the scene, else the scene's folder; while the scene is unsaved, the
        active project. A scene opened in place of a source scene
        (:meth:`scene_source`, the Reference Manager's open-as-new scratch in
        temp) is resolved as its source. Where every permanent file a tool
        writes for this scene resolves its folder (``.cache_dir(kind)``,
        ``.source_images_dir``, ``.images_dir()``), and the boundary a tool
        keeps when it writes, renames or retires files: a folder two projects
        share is the other one's too. Twin of ``btk.DataNodes.scene_workspace``.
        """
        scene = cls.scene_path()
        return ptk.Workspace.for_scene(
            cls.scene_source(scene) or scene, session_root=cls._session_root()
        )

    @classmethod
    def scene_project_root(cls) -> Optional[str]:
        """The root of :meth:`scene_workspace`, or ``None`` without a project.
        Twin of ``btk.DataNodes.scene_project_root``."""
        ws = cls.scene_workspace()
        return ws.root if ws is not None else None

    @classmethod
    def scene_source_images_dir(cls, subfolder: str = "", create: bool = False) -> str:
        """Where a tool's generated maps for the open scene go by default.

        The scene project's texture folder (its ``sourceImages`` rule,
        ``ptk.Workspace.source_images_dir``) plus *subfolder* -- one per output
        kind (``"baked"``, ``"uv_transfer"``) -- the same folder in both DCCs.
        Twin of ``btk.DataNodes.scene_source_images_dir``.

        Parameters:
            subfolder: A folder under the texture folder; ``""`` for the
                folder itself.
            create: Create the folder.

        Returns:
            The folder (absolute), or ``""`` when the scene has no project.
        """
        ws = cls.scene_workspace()
        if ws is None:
            return ""
        folder = os.path.normpath(os.path.join(ws.source_images_dir, subfolder))
        if create:
            os.makedirs(folder, exist_ok=True)
        return folder

    #: The files a copy of the scene carries its private records in: Maya
    #: scenes. An FBX or an OBJ export writes no network node, so there is
    #: nothing to spell for it.
    _SCENE_EXTENSIONS = (".ma", ".mb")

    @staticmethod
    def _rebase_state() -> dict:
        """The re-base hook's ids, the project and file the scene had at its
        last open, new or save (``base``, ``scene``), and the records a copy
        being written must hand back (``pending``) -- kept where a reload
        cannot reach (``__main__``, as ``FbxUtils`` keeps its bracket)."""
        import __main__

        state = getattr(__main__, "_mayatk_record_path_rebase", None)
        if state is None:
            state = {"ids": [], "base": None}
            __main__._mayatk_record_path_rebase = state
        state.setdefault("scene", "")  # a state an older copy of this made
        state.setdefault("pending", None)
        state.setdefault("clean", False)
        return state

    @classmethod
    def install_path_rebase(cls) -> bool:
        """Keep the path records spelled from the project of whichever file
        is written (:meth:`respell_for_write`). The project and file are
        remembered at every open, new and save -- an opened scene's records
        brought to the current keys too (:meth:`_after_open`) -- and:

        - a save of the open scene (a Save As renames it first) re-spells the
          records from the remembered project to the new file's, and the
          scene's FIRST save stamps every writer stamp still ``""`` with the
          file written (``ptk.SceneRecords.stamp_unsaved``) -- else whatever
          was baked before it was nobody's once saved -- and every stamp
          naming a scene file that is gone (a rename) is given the file the
          scene was saved from, or the one written
          (``ptk.SceneRecords.adopt_gone_stamps``) -- after the files written
          for the scene since its last save go home, through the tools' hooks
          (``ptk.PendingFiles.saving``); a new or opened scene drops them;
        - a COPY -- an Export All / Selection to a ``.ma`` / ``.mb``, and an
          autosave, which Maya writes as an export too (``kBeforeExport`` /
          ``kAfterExport``, never ``kBeforeSave``: measured in a fresh GUI
          Maya 2025) -- is written spelled for ITS project, and the open
          scene gets its own spelling back once it is written. A copy stamps
          nothing: an unsaved scene's export keeps ``""`` and owns nothing.

        A plain save normalizes (an entry that arrived absolute is spelled
        relative). Session-scoped, idempotent and reload-proof: a reinstall
        first removes whatever a previous copy of this module registered, by
        id. The UI handler installs it at its runtime init point
        (``MayaUiHandler``); any other session at its first touch of the
        private carrier (:meth:`ensure_path_rebase`); never on import.
        Returns False without Maya's API.
        """
        try:
            import maya.api.OpenMaya as om
        except ImportError:
            return False
        state = cls._rebase_state()
        cls.remove_path_rebase()
        cls._remember_project()
        message = om.MSceneMessage
        state["ids"] = [
            message.addCallback(message.kAfterOpen, cls._after_open),
            message.addCallback(message.kAfterNew, cls._after_new),
            message.addCallback(message.kBeforeSave, cls._rebase_before_save),
            message.addCallback(message.kAfterSave, cls._after_save),
            message.addCallback(message.kBeforeExport, cls._rebase_before_export),
            message.addCallback(message.kAfterExport, cls._restore_after_copy),
        ]
        return True

    @classmethod
    def ensure_path_rebase(cls) -> bool:
        """:meth:`install_path_rebase` unless a copy of it already is.

        What the private carrier's first touch calls (:meth:`_carrier`), so
        every session that reads or writes a record keeps the path records
        spelled for where its saves go -- a mayapy script or a batch job as
        much as a session the UI handler started, where a save into another
        project used to leave every entry spelled from the old one.
        """
        if cmds is None:
            return False
        if cls._rebase_state()["ids"]:
            return True
        return cls.install_path_rebase()

    @classmethod
    def remove_path_rebase(cls) -> None:
        """Remove the re-base hook's callbacks (every copy's, by id)."""
        import maya.api.OpenMaya as om

        state = cls._rebase_state()
        for callback in state["ids"]:
            try:
                om.MMessage.removeCallback(callback)
            except (RuntimeError, ValueError):
                pass  # already gone with its session
        state["ids"] = []

    @classmethod
    def _remember_project(cls, *_args) -> None:
        """The scene's project and file now, and no copy pending: another
        scene is open, or this one was just written. A name with no file
        behind it -- a scene named and not saved yet, where a session's first
        record installs the hook -- is no file: its next save is its first."""
        state = cls._rebase_state()
        scene = cls.scene_path()
        state["base"] = cls.project_root()
        state["scene"] = scene if scene and os.path.isfile(scene) else ""
        state["pending"] = None
        state["clean"] = False

    @classmethod
    def _spelled_from(cls) -> Optional[str]:
        """The project the path records are spelled from now -- what a write
        re-spells them from. A saved scene's is the one its file had at its
        last open or save: a Save As names the scene before the save hook
        runs, while the records are still the old file's. An unsaved scene's
        is its own (:meth:`project_root`), what every writer spells from: none
        until it is named, its name's project once it is -- never the none
        remembered at its new, which left a named scene's entries unresolved
        at its first save."""
        state = cls._rebase_state()
        return state["base"] if state["scene"] else cls.project_root()

    @staticmethod
    def _mark_open_workspace(target: str) -> None:
        """Write the ``workspace.mel`` of Maya's open workspace now, where the
        save of *target* is about to and it moves *target* into that project.

        Every save writes it -- between ``kBeforeSave`` and ``kAfterSave``,
        wherever the scene goes, rewriting it with its own rules (measured,
        mayapy 2025) -- so a target inside an unmarked open workspace, with
        no marked folder nearer, lives in that project once written: marked
        first, the records are spelled for it; a save that then fails leaves
        it marked, as Maya's next save would. Anywhere else nothing is
        written, since Maya's own write moves no record. Never raises: a root
        Maya cannot write (``Cannot Save Workspace.``) stays unmarked through
        the save too, which goes on as it would.
        """
        if not target:
            return  # no name is no path: read as one, it is the working directory
        try:
            root = cmds.workspace(query=True, rootDirectory=True) or ""
            if not os.path.isdir(root) or ptk.Workspace(root).is_marked:
                return
            if not ptk.FileUtils.is_under(os.path.abspath(target), os.path.abspath(root)):
                return
            nearest = ptk.Workspace.find_containing(target)
            if nearest is not None and ptk.FileUtils.is_under(
                os.path.abspath(nearest.root), os.path.abspath(root)
            ):
                return  # a marked folder nearer than the root: it stays the project
            cmds.workspace(saveWorkspace=True)
        except Exception:  # noqa: BLE001 - the save goes on unmarked
            logger.debug("The open workspace was not marked for the save.", exc_info=True)

    @classmethod
    def _after_open(cls, *_args) -> None:
        """A scene was opened: remember its project (:meth:`_remember_project`)
        and bring its records to the current keys (``migrate``), so what reads
        them before any export -- a bake panel, a preview push -- finds them
        where the declarations say. Never raises: a record left under an old
        key is moved by the next export's commit, and must not cost the open.
        The files the scene closed unsaved was reading from the session go
        (:meth:`_discard_pending`). The migration is neither an edit nor an
        undo step: Maya holds undo off and leaves the modified flag alone for
        the whole ``file -open``, this callback included (measured
        2026-10-24, mayapy and GUI Maya 2025)."""
        cls._remember_project()
        cls._discard_pending()
        try:
            cls.migrate()
        except Exception:  # noqa: BLE001 -- see above
            logger.debug("Scene records not migrated on open.", exc_info=True)

    @classmethod
    def _after_new(cls, *_args) -> None:
        """A new scene: remember its project, and drop the files the scene
        closed unsaved was reading from the session (:meth:`_discard_pending`)."""
        cls._remember_project()
        cls._discard_pending()

    @staticmethod
    def _discard_pending() -> None:
        """Drop the files the scene closed unsaved was reading from the session
        (``ptk.PendingFiles.discard``; mirror of blendertk's ``load_post``
        handler). Never raises: an open never fails on this."""
        try:
            ptk.PendingFiles.session().discard()
        except Exception:  # noqa: BLE001 -- see above
            logger.warning("Pending files were not discarded.", exc_info=True)

    @staticmethod
    def _same_path(a: str, b: str) -> bool:
        """Whether two spellings name one path (case and separators aside)."""
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(
            os.path.abspath(b)
        )

    @classmethod
    def _rebase_before_save(cls, *_args) -> None:
        """Re-spell the path records for the file about to be written. Never
        raises: a record left spelled from the old project must not cost the
        save."""
        try:
            cls._restore_after_copy()  # a copy whose after-callback never came
            # The file being written: Maya's own answer during the callback --
            # API 1.0's MFileIO; API 2.0 has no MFileIO at all (measured,
            # mayapy 2025) -- else the scene name (a Save As renamed it first).
            import maya.OpenMaya as om1

            before = getattr(om1.MFileIO, "beforeSaveFilename", None)
            current = cmds.file(query=True, sceneName=True) or ""
            target = (before() if before else "") or current
            # Read before the marking below: it can move a named scene's own
            # project, which is what the records are spelled from until saved.
            spelled_from = cls._spelled_from()
            cls._mark_open_workspace(target)
            if not current or not cls._same_path(target, current):
                # A save of the open scene names it first, so this writes a
                # copy and the open scene stays put. (Not an autosave: Maya
                # writes that as an export -- _rebase_before_export.)
                cls._respell_copy(target, spelled_from)
                return
            from mayatk.core_utils._core_utils import CoreUtils

            state = cls._rebase_state()
            saved_from = state["scene"]
            if cls.project_root_of(target) is not None:
                # Not an undo step: an undone re-spelling would name the files
                # from the project the scene no longer lives in.
                with CoreUtils.undo_disabled():
                    cls.respell_for_write(
                        target,
                        spelled_from,
                        first_save=not saved_from,
                        saved_from=saved_from or "",
                    )
                state["base"] = cls.project_root_of(target)
            # Then the files written for the scene since it was last saved go
            # home (ptk.PendingFiles), their records spelled from the target's
            # project -- after, not before: a Save As stamps them with the
            # target, which is not on disk yet and would read as a scene file
            # gone (``adopt_gone_stamps``). Not undo steps either.
            with CoreUtils.undo_disabled():
                ptk.PendingFiles.session().saving(target, saved_from=saved_from)
        except Exception:  # noqa: BLE001 - a save never fails on this
            logger.warning(
                "Scene-record paths were not re-spelled for the save.", exc_info=True
            )

    @classmethod
    def _after_save(cls, *_args) -> None:
        """After any save: a copy written through ``kBeforeSave`` hands the
        open scene its own spelling back, then the scene's project and file
        are remembered."""
        cls._restore_after_copy()
        cls._remember_project()

    @classmethod
    def _rebase_before_export(cls, *_args) -> None:
        """An export into a Maya scene is a copy (:meth:`_respell_copy`) --
        an autosave included, which Maya writes as an export (measured: the
        autosave path is ``beforeExportFilename``). Never raises: an export
        must not fail on this."""
        try:
            cls._restore_after_copy()
            import maya.OpenMaya as om1

            cls._respell_copy(om1.MFileIO.beforeExportFilename(), cls._spelled_from())
        except Exception:  # noqa: BLE001 - an export never fails on this
            logger.warning(
                "Scene-record paths were not re-spelled for the export.",
                exc_info=True,
            )

    @classmethod
    def _respell_copy(cls, target: str, spelled_from: Optional[str]) -> None:
        """Spell the path records for *target*, a copy of the open scene being
        written -- an autosave, an export to a Maya scene -- from
        *spelled_from* (:meth:`_spelled_from`), and hold what they were until
        it is (:meth:`_restore_after_copy`). A copy into the project they are
        spelled from needs nothing, and a copy stamps nothing: it is not the
        scene's first save."""
        if os.path.splitext(target or "")[1].lower() not in cls._SCENE_EXTENSIONS:
            return
        state = cls._rebase_state()
        new_base = cls.project_root_of(target)
        if new_base is None or (
            spelled_from and cls._same_path(spelled_from, new_base)
        ):
            return
        from mayatk.core_utils._core_utils import CoreUtils

        with CoreUtils.undo_disabled():
            state["clean"] = not cmds.file(query=True, modified=True)
            state["pending"] = cls.respell_for_write(target, spelled_from)

    @classmethod
    def _restore_after_copy(cls, *_args) -> None:
        """Once a copy is written, the open scene's own spelling back, exactly
        (:meth:`restore_path_records`); nothing after any other write. A scene
        that had no unsaved change before the copy has none after: the
        re-spelling and this hand-back are not edits. Never raises."""
        state = cls._rebase_state()
        pending, state["pending"] = state.get("pending"), None
        clean, state["clean"] = state.get("clean"), False
        if not pending:
            return
        try:
            from mayatk.core_utils._core_utils import CoreUtils

            with CoreUtils.undo_disabled():
                cls.restore_path_records(pending)
            if clean:
                cmds.file(modified=False)
        except Exception:  # noqa: BLE001 - the write already happened
            logger.warning(
                "Scene-record paths were not restored after a copy.", exc_info=True
            )
