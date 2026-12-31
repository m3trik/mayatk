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
import re
import sys
from contextlib import suppress
from functools import partial
from typing import Any, ClassVar, Dict, Iterable, List, Mapping, Optional, Tuple


try:
    import maya.cmds as cmds
    import maya.mel as mel
except ImportError:
    cmds = None

import pythontk as ptk

# from this package:
from mayatk.display_utils._display_utils import DisplayUtils

_Scope = ptk.Scope
logger = logging.getLogger(__name__)
#: Tells this copy of the module from one a reload left behind, whose hook still runs.
_COPY = object()


class DataNodes(ptk.SceneStoreBase):
    """The two shared scene data nodes, as a ``ptk.SceneStoreBase``.

    Blender's ``btk.DataNodes`` is the name-and-behavior mirror; the record
    layer above both is shared, so a producer ported across DCCs changes
    nothing but the store it is handed.
    """

    #: The carriers' names, as ``ptk.SceneStoreBase.NAMES`` declares them.
    INTERNAL = ptk.SceneStoreBase.NAMES[_Scope.PRIVATE]
    EXPORT = ptk.SceneStoreBase.NAMES[_Scope.DELIVERABLE]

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
        """Every ``data_export`` carrier in the scene, the scene's own first (long
        paths): a referenced module's ``NS:data_export``, which ``cmds.ls`` of the bare
        name does not match, and a copy an import left, by its name and what it holds
        (:meth:`_shaped_as_export_carrier`).

        The plural of :meth:`get_export_node`, and a different question: a tool writes
        to one carrier, and a file states what all of them hold
        (``ptk.StoredEntries.composed``). The order is :meth:`get_export_node`'s:
        shallowest path, un-namespaced before namespaced, then lexical.
        """
        if cmds is None:
            return []
        name = cls.EXPORT
        found = cmds.ls(f"{name}*", f"*:{name}*", long=True, recursive=True, type="transform")
        return sorted(
            {
                node
                for node in found or []
                if cls.is_carrier(node)
                and (re.split(r"[|:]", node)[-1] == name or cls._shaped_as_export_carrier(node))
            },
            key=lambda path: (
                path.count("|"),
                re.split(r"[|:]", path)[-1] != name,
                ":" in path.rsplit("|", 1)[-1],
                path,
            ),
        )

    # ------------------------------------------------------------------
    # The store contract (ptk.SceneStoreBase)
    # ------------------------------------------------------------------

    @classmethod
    def nodes_named(cls, names, carrier: Optional[str] = None) -> Optional[Dict[str, Dict[str, str]]]:
        """The scene's transforms *carrier* means by each of *names*
        (``ptk.SceneStoreBase.nodes_named``): a module's are those of its namespace.
        Each by :meth:`_node_id`. Installs the scene hooks
        (:meth:`ensure_path_rebase`), whose open and new learn the next scene's nodes."""
        if cmds is None:
            return None
        cls.ensure_path_rebase()
        space = cls._space(carrier)
        # A name no node can have (another application's) is a syntax error to ``ls``.
        names = [n for n in names if re.fullmatch(r"[A-Za-z_]\w*(:[A-Za-z_]\w*)*", n, re.ASCII)]
        found: Dict[str, Dict[str, str]] = {}
        if not names:  # which asks for every node
            return found
        for path in cmds.ls([space + n for n in names], long=True, allPaths=True, type="transform") or []:
            name = path.rsplit("|", 1)[-1][len(space) :]
            found.setdefault(name, {})[path[1:]] = cls._node_id(path)
        return found

    @staticmethod
    def _space(carrier: Optional[str]) -> str:
        """The namespace of *carrier*'s module, its colon with it."""
        leaf = str(carrier or "").rsplit("|", 1)[-1]
        return leaf[: leaf.rfind(":") + 1]

    @classmethod
    def nodes_carrying(cls, carrier: Optional[str] = None) -> Dict[str, Dict[str, str]]:
        """The scene's transforms that carry an id of a delivery, but those in the
        namespace of another module (``ptk.SceneStoreBase.nodes_carrying``)."""
        key, found = ptk.SceneRecords.OBJECT_ID, {}
        spaces = sorted(filter(None, map(cls._space, cls.get_export_nodes())), key=len, reverse=True)
        nodes = cmds.ls(f"*.{key}", objectsOnly=True, recursive=True, long=True) if cmds is not None else []
        for path in cmds.ls(nodes, long=True, allPaths=True, type="transform") or [] if nodes else []:
            id = cmds.getAttr(f"{path}.{key}")
            inside = next((space for space in spaces if path.rsplit("|", 1)[-1].startswith(space)), "")
            if id and isinstance(id, str) and inside in ("", cls._space(carrier)):
                found.setdefault(id, {})[path[1:]] = cls._node_id(path)
        return found

    @classmethod
    def id_texts(cls, nodes, keys) -> list:
        """Each text of *nodes* under *keys*, and what writes another in its place, no
        undo step; none of a reference's (``ptk.SceneStoreBase.id_texts``)."""
        from mayatk.core_utils._core_utils import CoreUtils

        def write(plug: str, text: str) -> None:
            with CoreUtils.undo_disabled():
                cmds.setAttr(plug, text, type="string")

        came, out = set(cmds.ls(nodes, long=True, allPaths=True)), []
        for key in keys:
            having = partial(cmds.ls, f"*.{key}", objectsOnly=True, recursive=True, long=True)
            theirs = set(having(referencedNodes=True) or [])
            for node in having() or []:
                text = cmds.getAttr(f"{node}.{key}") if node in came and node not in theirs else None
                if text and isinstance(text, str):
                    out.append((text, partial(write, f"{node}.{key}")))
        return out

    @classmethod
    def nodes_with(cls, ids) -> Dict[str, List[str]]:
        """Where the scene's transforms of *ids* are now (``ptk.SceneStoreBase.nodes_with``)."""
        found: Dict[str, List[str]] = {}
        uuids = sorted({uid.split(" ", 1)[0] for uid in ids}) if cmds is not None else []
        for path in cmds.ls(uuids, long=True, allPaths=True, type="transform") or [] if uuids else []:
            found.setdefault(cls._node_id(path), []).append(path[1:])
        return {uid: paths for uid, paths in found.items() if uid in ids}

    @classmethod
    def places(cls, node) -> List[str]:
        """*node*'s DAG paths, an instance's every one (``ptk.SceneStoreBase.places``), each
        name as a file has it: the FBX plug-in decodes what it escaped of another
        application's (``fanFBXASC046001``: ``fan.001``)."""
        return [cls.place(path) for path in cmds.ls(node, long=True, allPaths=True) or []] if node else []

    @staticmethod
    def place(path: str) -> str:
        """Where the node at *path*, a whole one, stands (:meth:`places`)."""
        return ptk.RecordSpec.place(map(ptk.FbxFile.decoded, path[1:].split("|")))

    @classmethod
    def places_with(cls, ids) -> Dict[str, List[str]]:
        """:meth:`places` of the scene's transforms of *ids* (``ptk.SceneStoreBase.places_with``)."""
        return {uid: cls.places([f"|{path}" for path in paths]) for uid, paths in cls.nodes_with(ids).items()}

    @staticmethod
    def _node_id(path: str) -> str:
        """The node's UUID, which it keeps through a rename, an undo and a save; its
        reference node beside it, for two references of one file share their nodes'."""
        import maya.api.OpenMaya as om

        node = om.MFnDependencyNode(om.MSelectionList().add(path).getDependNode(0))
        uuid = node.uuid().asString()
        if not node.isFromReferencedFile:
            return uuid
        return f"{uuid} {cmds.referenceQuery(path, referenceNode=True)}"

    @classmethod
    def all_loaded(cls) -> bool:
        """Whether every reference is loaded (``ptk.SceneStoreBase.all_loaded``); one
        that cannot say is taken for one that is not."""
        for node in cmds.ls(type="reference") or [] if cmds is not None else []:
            if re.split(r"[|:]", node)[-1] in ("sharedReferenceNode", "_UNKNOWN_REF_NODE_"):
                continue
            try:
                if not cmds.referenceQuery(node, isLoaded=True):
                    return False
            except RuntimeError:
                return False
        return True

    @classmethod
    def _module_carriers(cls) -> List[ptk.SceneStoreBase.Carrier]:
        """Every carrier but the scene's own (:meth:`get_export_nodes`)."""
        own = cls.get_export_node(create=False)
        own = (cmds.ls(own, long=True) or [None])[0] if own else None
        return [
            cls.Carrier(
                node,
                cls._node_id(node),
                cls._node_values(node),
                not cmds.referenceQuery(node, isNodeReferenced=True),
            )
            for node in cls.get_export_nodes()
            if node != own
        ]

    @classmethod
    def write_module(cls, node: str, key: str, text: Optional[str]) -> None:
        """Store *text* on *key* of a module's carrier, a reference edit where its file
        is referenced (``ptk.SceneStoreBase.write_module``)."""
        cmds.setAttr(f"{node}.{key}", text or "", type="string")

    @classmethod
    def _settle_before_save(cls) -> None:
        """Say in the records about to be saved which nodes they still mean
        (``ptk.SceneStoreBase.settle_nodes``), no undo step. Never raises."""
        from mayatk.core_utils._core_utils import CoreUtils

        try:
            with CoreUtils.undo_disabled():
                cls.settle_nodes()
        except Exception:  # noqa: BLE001 - a save never fails on this
            logger.warning("The stored records were not settled for the save.", exc_info=True)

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
        is of :meth:`get_export_node`: a referenced module's ``NS:data_export``
        included, where ``dump`` reads only the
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
        # Their own records, declared there (``RECORDS``).
        "substance_sent_mesh": (
            "mayatk.mat_utils.substance_bridge._substance_engine",
            "SubstanceEngine",
        ),
        "texture_combine_sets": (
            "mayatk.uv_utils.texture_combine.texture_combine",
            "TextureCombine",
        ),
        "texture_combine_writers": (
            "mayatk.uv_utils.texture_combine.texture_combine",
            "TextureCombine",
        ),
        "texture_combine_hashes": (
            "mayatk.uv_utils.texture_combine.texture_combine",
            "TextureCombine",
        ),
        "shadow_hashes": (
            "mayatk.rig_utils.shadow_rig._shadow_rig",
            "ShadowRig",
        ),
        "shadow_writers": (
            "mayatk.rig_utils.shadow_rig._shadow_rig",
            "ShadowRig",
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
        """Whether *node* is made as the ``data_export`` carrier is: a plain transform (a
        joint is not one) with no shape but locators, that has one
        (:meth:`ensure_export`) or holds a record (the carrier a write made in its file,
        imported). A name alone is no carrier: a user's mesh or joint may be called
        ``data_export1``."""
        if cmds.nodeType(node) != "transform":
            return False
        shapes = cmds.listRelatives(node, shapes=True, fullPath=True) or []
        if any(cmds.nodeType(s) != "locator" for s in shapes):
            return False
        keys = ptk.SceneRecords.carried_keys()
        return bool(shapes) or any(cmds.attributeQuery(k, node=node, exists=True) for k in keys)

    @classmethod
    def _carrier_values(cls, carrier: str) -> Dict[str, object]:
        return cls._node_values(carrier)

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
    # ``ptk.SceneStoreBase``'s (``scene_workspace``, ``set_scene_source``): here
    # are what it asks of Maya, and how a stand-in's save leaves temp.

    #: The scratch twin a redirected save is writing (:meth:`_redirect_twin_save`),
    #: forgotten once that save is written (:meth:`_forget_saved_twin`).
    _saving_twin: ClassVar[Optional[str]] = None

    @classmethod
    def _redirect_twin_save(cls) -> Optional[str]:
        """The before-save hook: a save of a scratch twin is renamed to its
        :meth:`twin_save_target` first, so Maya writes THAT file (the twin
        stays the untouched copy, discarded as such). Returns the new path;
        None, and nothing done, once the scene has it (:meth:`_rebase_before_save`
        asks too).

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
            cls.set_scene_source(twin, None)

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

    #: The files a copy of the scene carries its private records in: Maya
    #: scenes. An FBX or an OBJ export writes no network node, so there is
    #: nothing to spell for it.
    _SCENE_EXTENSIONS = (".ma", ".mb")

    @staticmethod
    def _rebase_state() -> dict:
        """The re-base hook's ids, the project and file the scene had at its
        last open, new or save (``base``, ``scene``), and what each copy being
        written must hand back (``copies``, :meth:`_respell_copy`) -- kept where
        a reload cannot reach (``__main__``, as ``FbxUtils`` keeps its bracket)."""
        import __main__

        state = getattr(__main__, "_mayatk_record_path_rebase", None)
        if state is None:
            state = {"ids": [], "base": None}
            __main__._mayatk_record_path_rebase = state
        state.setdefault("scene", "")  # a state an older copy of this made
        state.setdefault("copies", [])
        state.setdefault("imports", [])  # the path of each import about to begin (_note_file)
        state.setdefault("exports", [])  # and of each export
        state.setdefault("standing", [])  # what _note_standing notes, for each import under way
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

        What an import brings is known by its nodes from then on, renamed or not
        (``ptk.SceneStoreBase.note_nodes``). A plain save normalizes (an entry
        that arrived absolute is spelled relative). Session-scoped, idempotent and
        reload-proof: a reinstall first removes whatever a previous copy of this
        module registered, by id. The UI handler installs it at its runtime init point
        (``MayaUiHandler``); any other session at its first touch of the
        private carrier (:meth:`ensure_path_rebase`); never on import.
        Returns False without Maya's API.
        """
        try:
            import maya.api.OpenMaya as om
        except ImportError:
            return False
        state = cls._rebase_state()
        if not state["ids"]:  # else as the copy this one replaces remembered it
            cls._remember_project()
        cls.remove_path_rebase()
        state["copy"] = _COPY
        message = om.MSceneMessage
        state["ids"] = [
            message.addCallback(message.kAfterOpen, cls._after_open),
            message.addCallback(message.kAfterNew, cls._after_new),
            message.addCallback(message.kBeforeSave, cls._rebase_before_save),
            message.addCallback(message.kAfterSave, cls._after_save),
            message.addCheckFileCallback(message.kBeforeExportCheck, cls._note_file, "exports"),
            message.addCallback(message.kBeforeExport, cls._rebase_before_export),
            message.addCallback(message.kAfterExport, cls._restore_after_copy),
            message.addCheckFileCallback(message.kBeforeImportCheck, cls._note_file, "imports"),
            message.addCallback(message.kBeforeImport, cls._before_import),
            message.addCallback(message.kBeforeImportReference, cls._note_standing),
            message.addCallback(message.kAfterImport, cls._after_import),
            message.addCallback(message.kAfterImportReference, cls._after_import),
        ]
        return True

    @classmethod
    def ensure_path_rebase(cls) -> bool:
        """:meth:`install_path_rebase` unless this copy of the module did.

        What the private carrier's first touch calls (:meth:`_carrier`), so
        every session that reads or writes a record keeps the path records
        spelled for where its saves go -- a mayapy script or a batch job as
        much as a session the UI handler started, where a save into another
        project used to leave every entry spelled from the old one.
        """
        if cmds is None:
            return False
        state = cls._rebase_state()
        if state["ids"] and state.get("copy") is _COPY:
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
        cls._none_under_way()

    @classmethod
    def _none_under_way(cls) -> None:
        """No import and no export is about to begin or under way: what one that was refused,
        or an older copy of this module, left behind is not the next one's."""
        cls._rebase_state().update(imports=[], exports=[], standing=[])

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
        state["copies"] = []

    @classmethod
    def _spelled_from(cls) -> Optional[str]:
        """The project the path records are spelled from now -- what a write
        re-spells them from. A saved scene's is the one its file had at its
        last open or save: a Save As names the scene before the save hook
        runs, while the records are still the old file's. An unsaved scene's
        is its own (:meth:`project_root`), what every writer spells from: none
        until it is named, its name's project once it is -- never the none
        remembered at its new, which left a named scene's entries unresolved
        at its first save. While a copy is written, the copy's."""
        state = cls._rebase_state()
        if state["copies"]:
            return state["copies"][-1]["base"]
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
        cls._none_under_way()
        cls._discard_pending()
        cls._come_back(stood=True)
        try:
            cls.migrate()
        except Exception:  # noqa: BLE001 -- see above
            logger.debug("Scene records not migrated on open.", exc_info=True)
        cls.note_nodes(opened=True)

    @classmethod
    def _after_new(cls, *_args) -> None:
        """A new scene: remember its project, and drop the files the scene
        closed unsaved was reading from the session (:meth:`_discard_pending`),
        and the nodes its records named (``ptk.SceneStoreBase.note_nodes``)."""
        cls._remember_project()
        cls._none_under_way()
        cls._discard_pending()
        cls.note_nodes(opened=True)

    @classmethod
    def _note_file(cls, file, kind: str) -> bool:
        """Which file an import or an export (*kind*: ``"imports"``, ``"exports"``) is about
        to read or write, for the callback after this one, which is not told
        (:meth:`_noted_file`) and never comes where the file is not there. Never refuses
        one: Maya takes a check that raises for a refusal."""
        with suppress(Exception):
            path = file.resolvedFullName()
            if path:
                cls._rebase_state()[kind].append(path)
        return True

    @classmethod
    def _noted_file(cls, kind: str) -> str:
        """The file of *kind* :meth:`_note_file` noted last; ``""`` with none: another's
        where a tool's own export, refused, came between. Asked for it instead
        (``MFileIO.beforeImportFilename``, ``beforeExportFilename``), Maya can crash once
        another tool's callback has exported a file (``upstream_patches.EXPORT_NAME``)."""
        files = cls._rebase_state()[kind]
        return files.pop() if files else ""

    @classmethod
    def _before_import(cls, *_args) -> None:
        """A file is about to be imported."""
        cls._note_standing(stood=cls._stand_aside(cls._noted_file("imports")))

    #: What a data node of the scene's bears after its name while an FBX is merged
    #: (:meth:`_stand_aside`): the name it goes back to is read off the node, so none is
    #: remembered or told by an identity, which two nodes of a scene may share. And what
    #: one that came under such a name bears until all are back.
    ASIDE, CAME = "__aside", "__came"

    @classmethod
    def _marked(cls, mark: str) -> List[str]:
        """The scene's data nodes whose name ends in *mark*, the deepest first: a rename
        changes the path of what is under a node."""
        nodes = cmds.ls(f"{cls.EXPORT}*{mark}*", long=True, recursive=True, type="transform") or []
        ends = re.compile(rf"[|:]{cls.EXPORT}\d*{mark}\d*$")
        own = [node for node in nodes if ends.search(node) and not cmds.referenceQuery(node, isNodeReferenced=True)]
        return sorted(own, key=lambda node: -node.count("|"))

    @classmethod
    def _stand_aside(cls, path: str) -> bool:
        """Keep the scene's data nodes from a file that the FBX importer merges: in its default
        mode it writes a node of the file over the scene's of that name, records and keys. No
        other importer does, and ours have this one add. (``FBXImport``, the plug-in's own
        command, tells no one that it begins.) Never raises: an import never fails on this.

        Returns:
            Whether any did, for the file at *path*.
        """
        stood = False
        try:
            if not path.lower().endswith(".fbx") or mel.eval("FBXImportMode -q") == "add":
                return False
            for node in reversed(cls.get_export_nodes()):  # the deepest first, as _marked
                if not cmds.referenceQuery(node, isNodeReferenced=True):
                    stood = True
                    cls._rename(node, f"{re.split('[|:]', node)[-1]}{cls.ASIDE}")
        except Exception:  # noqa: BLE001 -- see above
            logger.warning("A data node could not stand aside: the file's records may take its place.", exc_info=True)
        return stood

    @classmethod
    def _come_back(cls, stood: bool) -> None:
        """Give each data node that stood aside its name back. Never raises.

        Parameters:
            stood: They stood aside here, for what came in or in a session that ended in
                the middle, so what bears such a name now is numbered. Else one was
                brought in by a file such a session saved: it is numbered where its name
                is taken.
        """
        try:
            for node in cls._marked(cls.ASIDE):
                name = re.split("[|:]", node)[-1].split(cls.ASIDE)[0]
                there = f"{node.rpartition('|')[0]}|{cls._space(node)}{name}"
                if stood and cmds.objExists(there):
                    cls._rename(there, f"{name}{cls.CAME}")
                cls._rename(node, name)
            for node in cls._marked(cls.CAME):  # once every name is given back
                cls._rename(node, f"{cls.EXPORT}1")
        except Exception:  # noqa: BLE001 -- see above
            logger.warning("A data node did not get its name back.", exc_info=True)

    @classmethod
    def _rename(cls, node: str, name: str) -> str:
        """*node* under *name*, a number after it where that is taken, in the namespace it is
        in (``cmds.rename`` alone takes it into the current one), locked as it was, no undo
        step; its new path."""
        from mayatk.core_utils._core_utils import CoreUtils

        with CoreUtils.undo_disabled():
            locks = {kind: cmds.lockNode(node, query=True, **{kind: True})[0] for kind in ("lock", "lockName")}
            cmds.lockNode(node, lock=False, lockName=False)
            node = cmds.ls(cmds.rename(node, f":{cls._space(node)}{name}"), long=True)[0]
            cmds.lockNode(node, **locks)
        return node

    @classmethod
    def _note_standing(cls, *_args, stood: bool = False) -> None:
        """A file is about to come in, or a reference to be made local: what bears the name an
        import gives a data node already is a person's, and stays. And whether the scene's
        own *stood* aside for it."""
        named = {"recursive": True, "uuid": True}
        standing = set(cmds.ls(f"*_{cls.EXPORT}*", **named) or [])
        referenced = cmds.ls(f"*_{cls.EXPORT}*", referencedNodes=True, **named) or []
        cls._rebase_state()["standing"].append((standing.difference(referenced), stood))

    @classmethod
    def _after_import(cls, *_args) -> None:
        """A file was imported, or a reference made local: its data node bears a name it is
        known by, and its records mean the nodes they name now."""
        under_way = cls._rebase_state()["standing"]
        standing, stood = under_way.pop() if under_way else ((), False)
        if stood or not any(aside for _, aside in under_way):  # else they do for the import this one was made in
            cls._come_back(stood)
        cls._name_carriers(standing)
        cls.note_nodes()

    @classmethod
    def _name_carriers(cls, standing: Iterable[str]) -> None:
        """Number each ``data_export`` this import named after its file, beside the scene's own
        (``<file>_data_export``), as Maya numbers any other copy: under that name no reader
        knows it for one (:meth:`is_carrier`); those of the UUIDs *standing* were there before.
        Never raises: an import never fails on this."""
        from mayatk.core_utils._core_utils import CoreUtils

        keys = ptk.SceneRecords.carried_keys()
        with CoreUtils.undo_disabled():
            for node in cmds.ls(f"*_{cls.EXPORT}*", long=True, recursive=True, type="transform") or []:
                try:
                    if (
                        re.search(rf"_{cls.EXPORT}\d*$", node)
                        and cls._shaped_as_export_carrier(node)
                        and any(cmds.attributeQuery(key, node=node, exists=True) for key in keys)
                        and not cmds.referenceQuery(node, isNodeReferenced=True)
                        and cmds.ls(node, uuid=True)[0] not in standing
                    ):
                        cmds.rename(node, f":{cls._space(node)}{cls.EXPORT}1")
                except Exception:  # noqa: BLE001 -- see above
                    logger.warning(f"An imported data node was not given its name: {node}", exc_info=True)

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
            cls._restore_after_copies()  # one whose after-callback never came
            # Maya calls two callbacks of one message in an order that differs
            # from session to session (measured, mayapy 2025), and a twin's save
            # must have its name in the project before anything is spelled for it.
            cls._redirect_twin_save()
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

            cls._settle_before_save()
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
        cls._restore_after_copies()
        cls._remember_project()

    @classmethod
    def _rebase_before_export(cls, *_args) -> None:
        """An export into a Maya scene is a copy (:meth:`_respell_copy`) --
        an autosave included, which Maya writes as an export (measured: its
        path comes to :meth:`_note_file`). Any export may name the files
        written for the scene, so they are the project's from then on
        (``ptk.PendingFiles.settle``). Never raises: an export must not fail on
        this."""
        target = cls._noted_file("exports")
        ptk.PendingFiles.session().settle()
        try:
            cls._respell_copy(target, cls._spelled_from())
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
        scene's first save. Each is held on the one before it, whatever it needs:
        another tool's callback may write a file while one is written."""
        copies = cls._rebase_state()["copies"]
        copies.append({"records": None, "clean": False, "base": spelled_from})
        if os.path.splitext(target or "")[1].lower() not in cls._SCENE_EXTENSIONS:
            return
        new_base = cls.project_root_of(target)
        if new_base is None or (
            spelled_from and cls._same_path(spelled_from, new_base)
        ):
            return
        from mayatk.core_utils._core_utils import CoreUtils

        with CoreUtils.undo_disabled():
            clean = not cmds.file(query=True, modified=True)
            records = cls.respell_for_write(target, spelled_from)
        copies[-1] = {"records": records, "clean": clean, "base": new_base}

    @classmethod
    def _restore_after_copies(cls) -> None:
        """:meth:`_restore_after_copy` for every copy held: a save is written in none."""
        while cls._rebase_state()["copies"]:
            cls._restore_after_copy()

    @classmethod
    def _restore_after_copy(cls, *_args) -> None:
        """Once a copy is written, the spelling the records had before it back, exactly
        (:meth:`restore_path_records`); nothing after any other write. A scene
        that had no unsaved change before the copy has none after: the
        re-spelling and this hand-back are not edits. Never raises."""
        copies = cls._rebase_state()["copies"]
        copy = copies.pop() if copies else {}
        if not copy.get("records"):
            return
        try:
            from mayatk.core_utils._core_utils import CoreUtils

            with CoreUtils.undo_disabled():
                cls.restore_path_records(copy["records"])
            if copy["clean"]:
                cmds.file(modified=False)
        except Exception:  # noqa: BLE001 - the write already happened
            logger.warning(
                "Scene-record paths were not restored after a copy.", exc_info=True
            )
