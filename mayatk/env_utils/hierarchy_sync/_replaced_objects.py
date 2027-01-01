# !/usr/bin/python
# coding=utf-8
"""What a person has on the objects a merge replaces: what is handed to their
replacements, and what the merge must be refused for (internal)."""

from collections import Counter
from typing import Any, Dict, Iterator, List, Mapping, Sequence, Tuple

try:
    import maya.api.OpenMaya as om
    import maya.cmds as cmds
    import maya.mel as mel
except Exception:
    om = cmds = mel = None

from mayatk.node_utils.attributes.channels._channels import Channels


class ReplacedObjects:
    """The scene's objects that a merge replaces, each with its replacement.

    A replacement takes on the sets, the layers and the light links its object is in,
    and the custom attributes it has none of (:meth:`hand_over`). A shape that it has none for
    stays (:attr:`staying`). What only the object itself can serve is why it is not
    to be replaced (:meth:`why_not`): a skin on its joint, a connection, a deformer.
    """

    #: The types of set that hold their members and nothing of them.
    SETS = ("bakeSet", "creaseSet", "objectSet", "textureBakeSet", "vertexBakeSet")
    #: Node types that note an object and make nothing of it. Only these: a type derived
    #: from one may have more of the object (a character is a set, and has its keys).
    NOTES = (
        "dagPose",
        "hyperGraphInfo",
        "hyperView",
        "lightLinker",
        "nodeGraphEditorInfo",
        "poseInterpolatorManager",
        "shadingEngine",
        "shapeEditorManager",
        *SETS,
    )
    #: How each kind of layer is given a member.
    LAYERS = {
        "displayLayer": "editDisplayLayerMembers",
        "renderLayer": "editRenderLayerMembers",
    }

    def __init__(self, pairs: Sequence[Tuple[str, str]], marks: Mapping[str, Any]):
        """
        Parameters:
            pairs: ``(object, replacement)`` paths; the objects are all deleted.
            marks: The attributes a repair gives a placeholder, by name, with their
                values: the first says that the node is one, and is locked as such.
        """
        self.pairs = list(pairs)
        self.marks = dict(marks)
        #: ``(shape, its object)``: the shapes that the replacement of their object has
        #: none for, and those they are shaped from.
        self.staying: List[Tuple[str, str]] = []
        #: What is deleted, by its path, with what it is replaced by (or ``""``).
        self._replaced: Dict[str, str] = {}
        self._types: Dict[str, List[str]] = {}
        self._defaults = frozenset(cmds.ls(defaultNodes=True)) | {
            "defaultLayer",
            "defaultRenderLayer",
        }
        for old, new in self.pairs:
            self._replaced[old] = new
            self._pair_shapes(old, new)
        #: The custom attributes handed over, by the node they are on.
        self._given = {
            old: self._missing_attributes(old, new)
            for old, new in self._replaced.items()
            if new
        }

    # ------------------------------------------------------------------ shapes
    def _pair_shapes(self, old: str, new: str) -> None:
        """Pair the shapes of *old* with *new*'s: those of one name, then of one type."""
        olds, news = self._shapes(old), self._shapes(new)
        pending = [shape for shape, hidden in olds.items() if not hidden]
        free = [shape for shape, hidden in news.items() if not hidden]
        for alike in (self._leaf, lambda shape: ""):
            for shape in list(pending):
                key = (cmds.nodeType(shape), alike(shape))
                match = next(
                    (f for f in free if (cmds.nodeType(f), alike(f)) == key), None
                )
                if match:
                    self._replaced[shape] = match
                    pending.remove(shape)
                    free.remove(match)
        history = set()
        for shape in pending:
            history.update(cmds.ls(cmds.listHistory(shape) or [], long=True))
        for shape, hidden in olds.items():
            if shape in pending or (hidden and shape in history):
                self.staying.append((shape, old))
            else:
                self._replaced.setdefault(shape, "")

    @staticmethod
    def _shapes(node: str) -> Dict[str, bool]:
        """The shapes on *node*, each with whether it is an intermediate one."""
        shapes = cmds.listRelatives(node, shapes=True, fullPath=True) or []
        return {s: cmds.getAttr(f"{s}.intermediateObject") for s in shapes}

    @staticmethod
    def _leaf(node: str) -> str:
        """The name of *node*, its path and its namespace dropped."""
        return node.rsplit("|", 1)[-1].rsplit(":", 1)[-1]

    # ------------------------------------------------------------------ reading
    def _is_a(self, node: str, *kinds: str) -> bool:
        """Whether *node* is of one of the types *kinds*, or of one derived from it."""
        name = cmds.nodeType(node)
        if name not in self._types:
            self._types[name] = cmds.nodeType(node, inherited=True) or [name]
        return not set(kinds).isdisjoint(self._types[name])

    def _path(self, node: str) -> str:
        """The full path of *node*: of an instanced one, the one that is replaced."""
        paths = cmds.ls(node, long=True, allPaths=True)
        return next((path for path in paths if path in self._replaced), paths[0])

    def _links(self, source: bool) -> List[Tuple[str, str, str]]:
        """``(node, its attribute, the other node)``: each connection into what is
        replaced (*source*), or out of it, whose other end is not itself replaced or
        one of Maya's own nodes."""
        found = (
            cmds.listConnections(
                list(self._replaced),
                source=source,
                destination=not source,
                connections=True,
                plugs=True,
                shapes=True,
                skipConversionNodes=True,
            )
            or []
        )
        links = []
        for ends in zip(found[::2], found[1::2]):
            (mine, attr), (other, at) = (plug.split(".", 1) for plug in ends)
            mine, other = self._path(mine), self._path(other)
            if "inverseScale" in (attr, at):  # a joint's, which goes with its parent
                continue
            if other not in self._replaced and other not in self._defaults:
                links.append((mine, attr, other))
        return links

    def _sets(self) -> List[Tuple[str, str, str]]:
        """``(object, the attribute, the set)``: the sets of the person's that what is
        replaced is in: no material's, and no deformer's."""
        return [
            (mine, attr, other)
            for mine, attr, other in self._links(source=False)
            if attr.startswith("instObjGroups")
            and cmds.nodeType(other) in self.SETS
            and not cmds.listConnections(f"{other}.usedBy")
        ]

    def _missing_attributes(self, old: str, new: str) -> List[str]:
        """The custom attributes of *old* that *new* has not, less a repair's marks."""
        return [
            name
            for name in Channels.get_custom_attrs(old)
            if "." not in name
            and not cmds.attributeQuery(name, node=new, exists=True)
            and not (
                name in self.marks and cmds.getAttr(f"{old}.{name}") == self.marks[name]
            )
        ]

    # ------------------------------------------------------------------ refusal
    def why_not(self) -> str:
        """Why the objects cannot be replaced, empty when they can."""
        nodes = list(self._replaced)
        for node, locked in zip(nodes, cmds.lockNode(nodes, query=True, lock=True)):
            if locked and not self._is_placeholder(node):
                return f"'{self._leaf(node)}' is locked"
        for say, find in (
            ("is at another place too:", self._other_places),
            ("has a value of its own in the render layer", self._layer_values),
            ("is used by", self._users),
            ("follows", self._drivers),
            ("is deformed, as its replacement is not, by", self._deformers),
            ("has faces or points in the set", self._sets_of_parts),
            ("has keys that its replacement has no attribute for:", self._stray_keys),
        ):
            found: Dict[str, List[str]] = {}
            for node, other in find():
                found.setdefault(node, []).append(other)
            for node, others in found.items():
                named = ", ".join(sorted(set(others))[:5])
                return f"'{self._leaf(node)}' {say} {named}"
        return ""

    def _is_placeholder(self, node: str) -> bool:
        """Whether *node* is one a repair made, and locked."""
        mark = next(iter(self.marks), None)
        return bool(mark and cmds.attributeQuery(mark, node=node, exists=True))

    def _other_places(self) -> Iterator[Tuple[str, str]]:
        """Each object replaced that an instance has at another place, with its path
        there: Maya deletes an object from all its places."""
        for old, _new in self.pairs:
            for path in cmds.ls(old, long=True, allPaths=True):
                if path != old:
                    yield old, path

    def _layer_values(self) -> Iterator[Tuple[str, str]]:
        """What is replaced, with each render layer that overrides a value of it."""
        for mine, _attr, other in self._links(source=False):
            if cmds.nodeType(other) == "renderLayer":
                yield mine, self._leaf(other)

    def _users(self) -> Iterator[Tuple[str, str]]:
        """What is replaced, with each node that uses it."""
        judged: Dict[str, bool] = {}
        for mine, _attr, other in self._links(source=False):
            if self._is_use(other, judged):
                yield mine, self._leaf(other)

    def _is_use(self, node: str, judged: Dict[str, bool]) -> bool:
        """Whether something else has a use of *node*, which what is replaced feeds:
        *node* is an object, or feeds one, or is where the feeding ends."""
        if node in judged:
            return judged[node]
        judged[node] = False
        if (
            node in self._replaced
            or node in self._defaults
            or cmds.nodeType(node) in self.NOTES
        ):
            return False
        if not self._is_a(node, "dagNode"):
            fed = cmds.listConnections(
                node,
                source=False,
                destination=True,
                shapes=True,
                skipConversionNodes=True,
            )
            fed = (
                [
                    n
                    for n in cmds.ls(fed, long=True)
                    if cmds.nodeType(n) not in self.NOTES
                ]
                if fed
                else []
            )
            if fed and not any([self._is_use(one, judged) for one in fed]):
                return False
            if not fed and self._is_a(node, "hyperLayout"):  # a graph's, not an asset's
                return False
        judged[node] = True
        return True

    def _drivers(self) -> Iterator[Tuple[str, str]]:
        """What is replaced, with each node that drives it but for the keys on it. Of a
        shape, not what forms it; of one, and of an IK handle's solver, not what its
        replacement is driven by at the same attribute."""
        for mine, attr, other in self._links(source=True):
            new = self._replaced[mine]
            if (
                attr.split(".")[0].split("[")[0] in self._given.get(mine, ())
                or cmds.nodeType(other) in (*self.NOTES, *self.LAYERS, "groupId")
                or self._is_a(other, "animCurve")
            ):
                continue
            shape = self._is_a(mine, "shape")
            if shape and self._is_form(mine, attr) and not self._is_a(other, "dagNode"):
                continue
            if (shape or self._is_a(other, "ikSolver")) and (
                new and cmds.listConnections(f"{new}.{attr}", destination=False)
            ):
                continue
            yield mine, self._leaf(other)

    def _is_form(self, shape: str, attr: str) -> bool:
        """Whether what *attr* of *shape* takes is geometry, no value: its replacement
        has a form of its own."""
        leaf = attr.rsplit(".", 1)[-1].split("[")[0]
        return (
            self._is_a(shape, "controlPoint")  # a mesh, a curve, a surface, a lattice
            and cmds.attributeQuery(leaf, node=shape, attributeType=True) == "typed"
            and cmds.getAttr(f"{shape}.{attr}", type=True) != "string"
        )

    def _deformers(self) -> Iterator[Tuple[str, str]]:
        """What is replaced, with each deformer on it of a type its replacement has
        none of, or fewer."""
        for old, new in self._replaced.items():
            if new and self._is_a(old, "shape"):
                own, others = (
                    [
                        node
                        for node in cmds.ls(
                            cmds.listHistory(shape, pruneDagObjects=True) or [],
                            type="geometryFilter",
                        )
                        if cmds.nodeType(node) != "tweak"
                    ]
                    for shape in (old, new)
                )
                more = Counter(map(cmds.nodeType, own))
                more.subtract(map(cmds.nodeType, others))
                for node in own:
                    if more[cmds.nodeType(node)] > 0:
                        yield old, self._leaf(node)

    def _sets_of_parts(self) -> Iterator[Tuple[str, str]]:
        """What is replaced, with each set that has a part of it."""
        for mine, attr, group in self._sets():
            if ".objectGroups" in attr:
                yield mine, self._leaf(group)

    def _stray_keys(self) -> Iterator[Tuple[str, str]]:
        """What is replaced, with each keyed attribute its replacement cannot have."""
        for mine, attr, other in self._links(source=True):
            if self._is_a(other, "animCurve") and self._is_a(mine, "transform"):
                name = attr.rsplit(".", 1)[-1]
                if name not in self._given[mine] and not cmds.attributeQuery(
                    name, node=self._replaced[mine], exists=True
                ):
                    yield mine, name

    # ------------------------------------------------------------------ handing over
    def hand_over(self) -> None:
        """Give the replacements what they take on. The objects keep it all too."""
        for mine, _attr, group in self._sets():
            new = self._replaced[mine]
            if new and cmds.sets(mine, isMember=group):  # not another instance of it
                cmds.sets(new, addElement=group)
        for mine, _attr, other in self._links(source=True):
            command = self.LAYERS.get(cmds.nodeType(other))
            if command and self._replaced[mine]:
                getattr(cmds, command)(other, self._replaced[mine], noRecurse=True)
        self._hand_over_lights()
        for old, names in self._given.items():
            for name in names:
                if not cmds.attributeQuery(name, node=old, listParent=True):
                    self._give_attribute(old, self._replaced[old], name)

    def _hand_over_lights(self) -> None:
        """Have each light that is linked to an object, or kept from it, be so to its
        replacement."""
        ends = cmds.listConnections(
            list(self._replaced),
            source=False,
            connections=True,
            plugs=True,
            shapes=True,
            type="lightLinker",
        )
        for mine, end in zip(*[iter(ends or [])] * 2):
            new = self._replaced[self._path(mine.split(".", 1)[0])]
            if not new:
                continue
            link = end.rsplit(".", 1)[0]
            links = link.rsplit("[", 1)[0]
            array = om.MGlobal.getSelectionListByName(links).getPlug(0)
            free = max(array.getExistingArrayAttributeIndices()) + 1
            both = cmds.listConnections(
                links, destination=False, connections=True, plugs=True
            )
            for part, source in zip(both[::2], both[1::2]):
                if part.startswith(f"{link}."):
                    cmds.connectAttr(
                        f"{new}.message" if part == end else source,
                        f"{links}[{free}].{part.rsplit('.', 1)[1]}",
                    )

    @classmethod
    def _give_attribute(cls, old: str, new: str, name: str) -> None:
        """Give *new* the custom attribute *name* of *old*, as it is there: its limits,
        its value, whether it is shown and locked, and what drives it but for keys."""
        node = om.MGlobal.getSelectionListByName(old).getDependNode(0)
        attribute = om.MFnDependencyNode(node).attribute(name)
        cls._declare(attribute, new)
        for statement in om.MPlug(node, attribute).getSetAttrCmds(
            om.MPlug.kNonDefault, True
        ):
            mel.eval(statement.replace('".', f'"{new}.', 1))
        links = cmds.listConnections(
            f"{old}.{name}",
            source=True,
            destination=False,
            connections=True,
            plugs=True,
        )
        for mine, other in zip(*[iter(links or [])] * 2):
            if not cmds.ls(other.split(".")[0], type="animCurve"):
                cmds.connectAttr(other, f"{new}.{mine.split('.', 1)[1]}")

    @classmethod
    def _declare(cls, attribute: "om.MObject", node: str) -> None:
        """Add *attribute* to *node*, and what it is made of."""
        statement = om.MFnAttribute(attribute).getAddAttrCmd(True).strip().rstrip(";")
        parts = []
        if attribute.hasFn(om.MFn.kCompoundAttribute):
            compound = om.MFnCompoundAttribute(attribute)
            parts = [compound.child(i) for i in range(compound.numChildren())]
        if '-attributeType "compound"' in statement:
            statement += f" -numberOfChildren {len(parts)}"
        mel.eval(f'{statement} "{node}"')
        for part in parts:
            cls._declare(part, node)
