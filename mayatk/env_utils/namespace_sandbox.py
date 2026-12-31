# !/usr/bin/python
# coding=utf-8
"""A file's objects in the open scene for a while, in a namespace of their own."""

import contextlib
import os
import re
import time
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple, Union

import pythontk as ptk

try:
    import maya.cmds as cmds
    import maya.api.OpenMaya as om
except Exception:
    cmds = om = None

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.core_utils.undo_recorder import UndoRecorder
from mayatk.env_utils._borrowed_nodes import BorrowedNodes
from mayatk.env_utils._reference_file import ReferenceFile
from mayatk.env_utils.ma_saving import MaSaving


class _Locks:
    """A step that no modifier of the API does: the locks on what is driven are off."""

    def __init__(self):
        self._plugs: List["om.MPlug"] = []

    def note(self, node: "om.MObject") -> None:
        """Note each lock on a channel of *node* that is driven, and on what that is part
        of: the API deletes no node that has one."""
        try:
            driven = om.MFnDependencyNode(node).getConnections()
        except RuntimeError:  # it has none
            return
        for plug in driven:
            if not plug.isDestination:
                continue
            chain = [plug]
            while plug.isElement or plug.isChild:
                plug = plug.array() if plug.isElement else plug.parent()
                chain.append(plug)
            for plug in reversed(chain):  # a lock is seen on all below it
                if plug.isLocked:
                    self._plugs.append(self._of(node, plug))
                    plug.isLocked = False

    @staticmethod
    def _of(node: "om.MObject", plug: "om.MPlug") -> "om.MPlug":
        """*plug*, made from its *node*. One that a connection answers is stale once an
        undo has deleted the node: the lock is not set then, or Maya crashes."""
        own = om.MPlug(node, plug.attribute())
        while plug.isElement or plug.isChild:
            if plug.isElement:
                index, plug = plug.logicalIndex(), plug.array()
                own.selectAncestorLogicalIndex(index, plug.attribute())
            else:
                plug = plug.parent()
        return own

    def doIt(self) -> None:
        for plug in self._plugs:
            plug.isLocked = False

    def undoIt(self) -> None:
        for plug in reversed(self._plugs):
            plug.isLocked = True


class _Values:
    """A step that does nothing: taken back, it sets the values noted, where they are
    others by then."""

    def __init__(self):
        self._noted: List[Tuple["om.MPlug", str, Any]] = []

    def note(self, node: "om.MObject", names: Iterable[str] = ()) -> None:
        """Note each value *node* has of its own, or those of the attributes *names*."""
        made = om.MFnDependencyNode(node)
        attributes = [made.attribute(name) for name in names] or [
            made.attribute(i) for i in range(made.attributeCount())
        ]
        plugs = [om.MPlug(node, attribute) for attribute in attributes]
        plugs = [
            plug for plug in plugs if om.MFnAttribute(plug.attribute()).parent.isNull()
        ]
        while plugs:
            plug = plugs.pop()
            attribute = plug.attribute()
            if plug.isArray:
                count = plug.evaluateNumElements()
                plugs += [plug.elementByPhysicalIndex(i) for i in range(count)]
            elif plug.isCompound:
                plugs += [plug.child(i) for i in range(plug.numChildren())]
            elif plug.isFreeToChange() == om.MPlug.kFreeToChange:
                stored = om.MFnAttribute(attribute)
                kind = (
                    "Double"
                    if attribute.hasFn(om.MFn.kNumericAttribute)
                    or attribute.hasFn(om.MFn.kUnitAttribute)
                    or attribute.hasFn(om.MFn.kEnumAttribute)
                    else "String"
                    if attribute.hasFn(om.MFn.kTypedAttribute)
                    and om.MFnTypedAttribute(attribute).attrType() == om.MFnData.kString
                    else ""
                )
                if kind and stored.storable and stored.writable:
                    self._noted.append((plug, kind, getattr(plug, f"as{kind}")()))

    def doIt(self) -> None:
        pass

    def undoIt(self) -> None:
        for plug, kind, value in self._noted:
            if getattr(plug, f"as{kind}")() != value:
                getattr(plug, f"set{kind}")(value)


class _ImportRemoval:
    """The undo of an import, of which Maya records none, and its redo.

    What came goes by steps of the API, planned as they first run: in the undo. A
    command run there would drop what else can be redone, and a removal tried on the
    import before would leave it short of what Maya does not give back (a motion path's
    markers, a fluid's grid). Only the namespaces go by command, for one that the API
    removes comes back as another, and Maya crashes on what was in it. Theirs is tried
    before the import, while they are empty.

    Nothing in it may hold it: it goes with Maya's undo queue. The step of a namespace
    that is freed when the next scene is open already crashes Maya.
    """

    #: The node types that come back with some of Maya's first values, no longer theirs:
    #: of which attributes, any when none is named.
    FORGETFUL = {
        "file": (),
        "fluidShape": (),
        "fluidTexture2D": (),
        "fluidTexture3D": (),
        "hairTubeShader": (),
        "mesh": ("allowTopologyMod",),
    }

    def __init__(self, namespaces: List[str]):
        """Make *namespaces*, each after the one it is in, for an import into them."""
        self._namespace = namespaces[0]
        self._steps: Optional[List[Any]] = None
        #: Whether nodes of a MASH network came. They rename, make and delete one
        #: another as they come back, so there is no redo; and no undo by the API alone.
        self.has_mash = False
        with CoreUtils.undo_disabled():
            for namespace in namespaces:
                cmds.namespace(add=f":{namespace}")
        self._spaces = []
        for namespace in reversed(namespaces):
            space = om.MDGModifier()
            space.commandToExecute(f'namespace -removeNamespace ":{namespace}"')
            space.doIt()
            self._spaces.append(space)
        for space in reversed(self._spaces):
            space.undoIt()

    def undo(self) -> None:
        """Take out all that is in the namespace, and it."""
        if self._steps is None:
            self._steps = []
            self._plan()
        else:
            for step in self._steps:
                step.doIt()
        for space in self._spaces:
            space.doIt()

    def redo(self) -> None:
        """Bring all of it back.

        Raises:
            RuntimeError: Nodes of a MASH network were in it. Maya then redoes none of
                the pull.
        """
        if self.has_mash:
            raise RuntimeError("Maya brings no MASH network back whole. Pull it again.")
        for step in (*reversed(self._spaces), *reversed(self._steps)):
            step.undoIt()

    def _run(self, step: "om.MDGModifier", node: Optional["om.MObject"] = None) -> None:
        """Do *step*, the deletion of *node* if one is given, and note it; one that fails
        halfway is taken back."""
        try:
            if node:
                step.deleteNode(node)
            step.doIt()
        except RuntimeError:
            step.undoIt()
        else:
            self._steps.append(step)

    def _plan(self) -> None:
        """Take out what is in the namespace, step by step, and note each."""
        nodes, count = self._nodes(), 0
        unlock = om.MDGModifier()
        for node in nodes:
            if om.MFnDependencyNode(node).isLocked:
                unlock.setNodeLockState(node, False)
        self._run(unlock)
        locks, values = _Locks(), _Values()
        for node in nodes:
            locks.note(node)
            names = self.FORGETFUL.get(om.MFnDependencyNode(node).typeName)
            if names is not None:
                values.note(node, names)
        self._steps += [locks, values]
        self._run(self._unlinked(nodes))
        while nodes and len(nodes) != count:  # one that would not go may, after others
            count = len(nodes)
            for handle in self._order(nodes):
                if handle.isValid():  # it may have gone with one before it
                    self._run(om.MDagModifier(), handle.object())
            nodes = self._nodes()
        if not nodes:
            return
        space, stays = f":{self._namespace}", [om.MObjectHandle(one) for one in nodes]
        self._spaces.clear()
        if self.has_mash:  # by command, their namespaces with them
            rest = om.MDGModifier()
            rest.pythonCommandToExecute(
                lambda: _NamespaceSandboxInternal._delete_namespace(space)
            )
            self._run(rest)
        else:  # that would cost what else can be redone: the next import removes them
            _NamespaceSandboxInternal._note_unfinished(space)
        names = [
            om.MFnDependencyNode(handle.object()).name()
            for handle in stays
            if handle.isValid()
        ]
        if names:
            om.MGlobal.displayWarning(
                f"{_NamespaceSandboxInternal._STAYS} {', '.join(names)}"
            )

    @staticmethod
    def _unlinked(nodes: List["om.MObject"]) -> "om.MDGModifier":
        """The step that takes *nodes* out of the scene's light links. They would go with
        them, and not come back."""
        step, taken = om.MDGModifier(), set()
        for node in nodes:
            message = om.MFnDependencyNode(node).findPlug("message", False)
            for plug in message.destinations():
                if plug.node().hasFn(om.MFn.kLightLink) and plug.isChild:
                    entry = plug.parent()
                    if entry.isElement and entry.name() not in taken:
                        taken.add(entry.name())
                        step.removeMultiInstance(entry, True)
        return step

    def _nodes(self) -> List["om.MObject"]:
        """All that is in the namespace."""
        nodes = om.MSelectionList()
        for name in _NamespaceSandboxInternal._held(f":{self._namespace}"):
            nodes.add(name)
        return [nodes.getDependNode(i) for i in range(nodes.length())]

    @staticmethod
    def _order(nodes: List["om.MObject"]) -> List["om.MObjectHandle"]:
        """*nodes* in the order they go in, less those that go with their parent. Maya
        crashes on a motion path that goes after its curve, or with it, and evaluates
        without end particles that go after a field of theirs. A MASH node makes again
        what goes before it."""
        handles = [om.MObjectHandle(node) for node in nodes]
        ours = {handle.hashCode() for handle in handles}
        order: List[List[Any]] = [[], [], []]
        for node, handle in zip(nodes, handles):
            if (
                node.hasFn(om.MFn.kMotionPath)
                or node.hasFn(om.MFn.kParticle)
                or om.MFnDependencyNode(node).typeName.startswith("MASH_")
            ):
                order[0].append(handle)
            elif node.hasFn(om.MFn.kDagNode):
                dag = om.MFnDagNode(node)
                above = (dag.parent(i) for i in range(dag.parentCount()))
                if not any(om.MObjectHandle(one).hashCode() in ours for one in above):
                    order[1].append(handle)
            else:
                order[2].append(handle)
        return sum(order, [])


class _NamespaceSandboxInternal(object):
    """Internal helpers for NamespaceSandbox."""

    _STAYS = "A plug-in keeps these from being deleted, so they stay in the scene:"
    #: The namespaces that a removal was begun of and, for a cancel, not finished, each
    #: with the UUIDs of its nodes, and of what relied on it by then: the import's own
    #: work, never the person's.
    _unfinished: Dict[str, Set[str]] = {}

    @classmethod
    def _note_unfinished(cls, namespace: str) -> None:
        """Note *namespace*, named from the root, as one a removal was begun of."""
        if namespace not in cls._unfinished:
            own = cls._unfinished[namespace] = set()
            if cmds.namespace(exists=namespace):
                with contextlib.suppress(Exception):  # the removal goes on all the same
                    own |= cls._ids(cls._held(namespace))
                    own |= cls._ids(cls._relying_on(namespace))

    @staticmethod
    def _ids(nodes: Iterable[str]) -> Set[str]:
        """The UUIDs of *nodes*."""
        return set(cmds.ls(sorted(nodes), uuid=True)) if nodes else set()

    @classmethod
    def _remove_unfinished(cls) -> None:
        """Remove the imports that a cancel left in the scene. One that the person has
        put something of theirs under, or on, is theirs by now."""
        for namespace, own in sorted(cls._unfinished.items()):
            if not cmds.namespace(exists=namespace):
                continue
            held = cls._ids(cls._held(namespace))
            if held and not held & own:  # noted in the scene before: the person's here
                cls._unfinished.pop(namespace)
                continue
            theirs = {
                node for node in cls._relying_on(namespace) if not cls._ids([node]) & own
            }
            if theirs:
                cls._unfinished.pop(namespace)
                cls.logger.warning(
                    f"What is left of a canceled import stays in the scene as "
                    f"'{namespace[1:]}', for the sake of {', '.join(sorted(theirs))}"
                )
                continue
            try:
                cls._remove_namespace(namespace)
            except Exception as e:
                cls.logger.warning(f"Could not remove '{namespace[1:]}': {e}")

    @classmethod
    def _relying_on(cls, namespace: str) -> Set[str]:
        """What of the scene is under an object in *namespace*, or works from one: a
        constraint."""
        objects = cls._held(namespace, type="dagNode")
        if not objects:
            return set()
        found = cmds.listRelatives(objects, allDescendents=True, path=True) or []
        links = cmds.listConnections(objects, source=False, connections=True, plugs=True)
        found += [
            reader.split(".")[0]
            for plug, reader in zip(*[iter(links or [])] * 2)
            # What lists an object works nothing out from it: a set, a light's links.
            if not re.search(r"\.(message|instObjGroups)\b", plug)
        ]
        held = cls._held(namespace) + cmds.ls(defaultNodes=True)
        return set(cmds.ls(found, long=True) if found else ()).difference(held)

    @staticmethod
    def _has_mash(nodes: List[str]) -> bool:
        """Whether *nodes* of a MASH network are among these."""
        types = cmds.ls(nodes, showType=True)[1::2] if nodes else ()
        return any(node_type.startswith("MASH_") for node_type in types)

    @classmethod
    @contextlib.contextmanager
    def _removing(cls, namespace: str):
        """Note *namespace*, named from the root, as unfinished unless the block ends."""
        known = namespace in cls._unfinished  # an undo may bring it back
        cls._note_unfinished(namespace)
        yield
        if not known:
            cls._unfinished.pop(namespace, None)

    @classmethod
    def _remove_namespace(cls, namespace: str) -> None:
        """Delete *namespace* and all it holds; nothing when there is none. What
        the scene's own objects need of it stays with them (:class:`BorrowedNodes`)."""
        namespace = f":{namespace.lstrip(':')}"  # whichever is current
        with cls._removing(namespace):
            if not cmds.namespace(exists=namespace):
                return
            borrowed = BorrowedNodes(namespace)
            try:
                borrowed.keep()
            except Exception as e:
                borrowed.logger.error(
                    f"What the scene uses of an import may be lost: {e}"
                )
            finally:  # after a cancel too
                stays = cls._delete_namespace(namespace)
                if stays:
                    borrowed.logger.warning(f"{cls._STAYS} {', '.join(stays)}")

    @staticmethod
    def _held(namespace: str, **kind) -> List[str]:
        """The nodes in *namespace*, nested ones' too, as ``cmds.ls`` filters them."""
        nodes = cmds.namespaceInfo(
            namespace, listOnlyDependencyNodes=True, recurse=True, dagPath=True
        )
        return cmds.ls(nodes, long=True, **kind) if nodes else []

    @staticmethod
    @contextlib.contextmanager
    def _still_particles(nodes: List[str]):
        """Particles of the scene that hang on *nodes*, and are none, do not move."""
        wired = nodes and cmds.listConnections(nodes, type="particle", shapes=True)
        ours = set(cmds.ls(wired, long=True)) if wired else set()
        still = []
        try:
            for particles in ours.difference(nodes):
                plug = f"{particles}.isDynamic"
                if cmds.getAttr(plug) and cmds.getAttr(plug, settable=True):
                    still.append(plug)
                    cmds.setAttr(plug, False)
            yield
        finally:
            for plug in still:
                cmds.setAttr(plug, True)

    @classmethod
    def _delete_namespace(cls, namespace: str) -> List[str]:
        """Delete *namespace*, named from the root, and all it holds, locked nodes
        and nested namespaces included.

        Returns:
            The names of the nodes that no command deletes (the solver of a MASH
            network), now the scene's own.

        Maya's heap is corrupted, and it crashes soon after, when a node that takes
        others along (a motion path) is deleted with its namespace, with the curve it
        is on, or while nothing is recorded to undo. It never ends the redo that deletes
        a field while particles move in it. So the nodes go first, motion paths and
        particles before all, and are recorded, and the scene's particles stand still."""
        recording = cmds.undoInfo(query=True, state=True)
        cmds.undoInfo(stateWithoutFlush=True)
        try:
            nodes = cls._held(namespace)
            if nodes:
                cmds.lockNode(nodes, lock=False)
            with cls._still_particles(nodes):
                for kind in ({"type": ("motionPath", "particle")}, {}):
                    nodes = cls._held(namespace, **kind)
                    with contextlib.suppress(RuntimeError, ValueError):
                        if nodes:
                            cmds.delete(nodes)
                    # MASH's nodes take one another along, or make one again: one by one.
                    for node in filter(cmds.objExists, nodes):
                        with contextlib.suppress(RuntimeError, ValueError):
                            cmds.delete(node)
                stays = []
                try:
                    cmds.namespace(
                        removeNamespace=namespace, deleteNamespaceContent=True
                    )
                except RuntimeError:
                    left = cmds.ls(cls._held(namespace), uuid=True)
                    cmds.namespace(
                        removeNamespace=namespace, mergeNamespaceWithRoot=True
                    )
                    stays = cmds.ls(left) if left else []
            if not recording:  # an undo would bring it back
                cmds.flushUndo()
            return stays
        finally:
            cmds.undoInfo(stateWithoutFlush=recording)

    @staticmethod
    @contextlib.contextmanager
    def _root_namespace():
        """Work in the root namespace, whichever is current: a namespace is made in
        the current one, and one looked for is taken as below it."""
        current = cmds.namespaceInfo(currentNamespace=True, absoluteName=True)
        if current == ":":
            yield
            return
        cmds.namespace(setNamespace=":")
        try:
            yield
        finally:
            cmds.namespace(setNamespace=current)

    @classmethod
    def _import(cls, path: str, namespace: str, inner: Iterable[str] = ()) -> List[str]:
        """Import the ``.ma`` at *path* into *namespace*, which there is not yet, as one
        undo step: undoing past what was taken out of the import takes it all out. The
        selection stays as it is. When Maya raises, what it read of the file before the
        error goes.

        Parameters:
            path: The file.
            namespace: The new namespace, from the root.
            inner: The file's own namespaces, each after the one it is in.

        Returns:
            The new nodes.
        """
        try:
            removal = None
            if cmds.undoInfo(query=True, state=True):
                spaces = [namespace, *(f"{namespace}:{space}" for space in inner)]
                removal = _ImportRemoval(spaces)
            with CoreUtils.undo_disabled():
                with CoreUtils.preserved_selection():
                    nodes = cmds.file(
                        path,
                        i=True,
                        namespace=namespace,
                        returnNewNodes=True,
                        mergeNamespacesOnClash=True,  # the removal has made it
                    )
                # A path's keys go with the markers it was saved with: no undo brings
                # them back, and Maya crashes on one. Linked again, it has new markers.
                for motion in cmds.ls(nodes, exactType="motionPath") if nodes else ():
                    plug = f"{motion}.uValue"
                    keys = cmds.connectionInfo(plug, sourceFromDestination=True)
                    if keys:
                        cmds.disconnectAttr(keys, plug)
                        cmds.connectAttr(keys, plug)
            if removal:
                removal.has_mash = cls._has_mash(nodes)
                with UndoRecorder.record() as recorder:
                    recorder.snapshot(removal.undo, removal.redo)
        except BaseException:  # a cancel too
            removal = None  # the error may keep this frame for longer than the scene
            with CoreUtils.undo_disabled(), cls._removing(f":{namespace}"):
                if cmds.namespace(exists=f":{namespace}"):
                    cls._delete_namespace(f":{namespace}")
            raise
        return nodes or []


class NamespaceSandbox(ptk.LoggingMixin, _NamespaceSandboxInternal):
    """Imports a file's objects into a namespace of their own, to look at them or to take
    some out, and removes the rest.

    What is imported is cut out of the file's text (:class:`pythontk.MaCut`): the objects
    asked for and what they are worked out from, and nothing of what the file says of its
    scene. A file that is no ``.ma`` is written as one first, apart from the open scene
    (:class:`~mayatk.env_utils._scene_text.SceneText`).
    """

    TEMP_NAMESPACE_PREFIX = "temp_import_"

    def __init__(self, dry_run: bool = True, log_level: Optional[str] = None):
        """
        Parameters:
            dry_run: Say what would be done, and import nothing.
            log_level: The class logger's, where it is to change.
        """
        super().__init__()
        if log_level:
            self.set_log_level(log_level)
        self.dry_run = dry_run
        self._active_namespaces: List[str] = []  # of this one's imports

    def import_with_namespace(
        self,
        source_file: Union[str, "os.PathLike[str]", ReferenceFile],
        paths: Optional[Iterable[str]] = None,
        below: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """Import objects of *source_file* into a new namespace.

        Parameters:
            source_file: The file (``.ma``, ``.mb``, ``.fbx``, ``.blend``), or one read already.
            paths: The full path of each object in the file. Default: all but Maya's own
                cameras.
            below: With all that hangs under them.

        Returns:
            Its ``namespace``, in it the full paths of the ``transforms`` and
            ``all_nodes``, and whether it ``redoes``: with a MASH network in it, neither
            it nor what is done after it can be redone once it is undone. ``None`` when
            it failed (logged), nothing of it left behind.
        """
        name = getattr(source_file, "name", None) or os.path.basename(source_file)
        if self.dry_run:
            self.logger.notice(f"[DRY-RUN] Would import {name}")
            return {"namespace": "", "transforms": [], "all_nodes": [], "redoes": True}
        try:
            source = (
                source_file
                if isinstance(source_file, ReferenceFile)
                else ReferenceFile(os.fspath(source_file))
            )
            with self._root_namespace(), source.part(paths, below) as part:
                self._remove_unfinished()
                namespace = self._unique_namespace()
                self._active_namespaces.append(
                    namespace
                )  # before: a cancel leaves none
                nodes = self._import(part, namespace, source.namespaces)
        except Exception as e:
            self.logger.error(f"Could not import {name}: {e}")
            return None
        for said in MaSaving.drop_unknown(nodes):
            self.logger.warning(f"{name}: {said.replace(f'{namespace}:', '')}")
        nodes = cmds.ls(nodes, long=True) if nodes else []
        transforms = cmds.ls(nodes, type="transform", long=True) if nodes else []
        self.logger.debug(
            f"Imported {len(transforms)} objects of {name} into {namespace}"
        )
        return {
            "namespace": namespace,
            "transforms": transforms,
            "all_nodes": nodes,
            "redoes": not self._has_mash(nodes),
        }

    def cleanup_import(self, namespace: str) -> bool:
        """Remove an import of this instance, which is tracked until it is gone. What the
        scene's own objects are made with stays, for those taken out of it.

        Returns:
            Whether it is gone.
        """
        if namespace not in self._active_namespaces:
            self.logger.debug(f"Not an import of this sandbox: {namespace}")
            return False
        try:
            self._remove_namespace(namespace)
        except Exception as e:
            self.logger.error(
                f"The import could not be removed, and is still in the scene as "
                f"'{namespace}': {e}"
            )
            return False
        self._active_namespaces.remove(namespace)
        return True

    def cleanup_all_namespaces(self) -> bool:
        """Remove all imports of this instance (:meth:`cleanup_import`).

        Returns:
            Whether all are gone.
        """
        return all(
            [self.cleanup_import(namespace) for namespace in self._active_namespaces[:]]
        )

    @classmethod
    def cleanup_all_temp_namespaces_force(cls) -> None:
        """Delete every temporary import in the scene and all it holds, any
        instance's, wherever it is: also one an earlier version saved into the file.
        A namespace of the person's named like one (``temp_import_rig``: no number)
        stays."""
        ours = re.compile(rf"(.*:)?{cls.TEMP_NAMESPACE_PREFIX}\d+(_\d+)?")
        spaces = cmds.namespaceInfo(":", listOnlyNamespaces=True, recurse=True) or []
        for namespace in filter(ours.fullmatch, spaces):
            try:
                cls._remove_namespace(namespace)
                cls.logger.debug(f"Removed temporary import: {namespace}")
            except Exception as e:
                cls.logger.debug(f"Could not remove namespace {namespace}: {e}")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.cleanup_all_namespaces()

    @classmethod
    def _unique_namespace(cls) -> str:
        """A name for a namespace that the scene has not, nor an import that a cancel left,
        maybe in the scene before: the second it is made in, and a number for one more in
        that second."""
        base = name = f"{cls.TEMP_NAMESPACE_PREFIX}{int(time.time())}"
        more = 0
        while f":{name}" in cls._unfinished or cmds.namespace(exists=f":{name}"):
            more += 1
            name = f"{base}_{more}"
        return name


# --------------------------------------------------------------------------------------------

if __name__ == "__main__":
    ...

# --------------------------------------------------------------------------------------------
# Notes
# --------------------------------------------------------------------------------------------
