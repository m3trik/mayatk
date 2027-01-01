# !/usr/bin/python
# coding=utf-8
"""What Maya's open scene holds, counted with Maya's own commands into the one census
shape both hosts share (``ptk.SceneCensus``), so a trip to Blender and back is held to
the scene that left."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set

try:
    import maya.cmds as cmds
except ImportError:
    pass

import pythontk as ptk


class _MayaCensusHost:
    """Counts the open scene (``ptk.CensusHost``)."""

    #: Node types a scene holds for its editors, never for its content.
    UNCOUNTED = frozenset({"nodeGraphEditorInfo", "hyperLayout", "script", "partition", "lightLinker"})
    #: Construction history: a trip keeps what it made, not how.
    HISTORY = frozenset({"polyBase", "abstractBaseCreate"})
    #: Beside the reader's math nodes, what a driver is rebuilt of and named after what
    #: it drives (RIG_GRAPH_SCHEMA, "Math networks"): each counted by the plugs it drives.
    REBUILT = frozenset({"expression", "unitConversion"})
    #: Shaders built of a graph: each adds its graph's inputs to itself as attributes,
    #: so they are its type's and none a person gave.
    SELF_MADE = frozenset({"StingrayPBS", "ShaderfxShader", "GLSLShader", "dx11Shader"})
    #: What Maya makes of a skin and Blender has no name for: counted by type.
    BY_TYPE = frozenset({"dagPose"})
    #: A transform's own values, read where it has each.
    CHANNELS = (
        "translate", "rotate", "scale", "shear", "rotateOrder", "rotateAxis", "jointOrient",
        "rotatePivot", "scalePivot", "rotatePivotTranslate", "scalePivotTranslate", "inheritsTransform", "visibility",
        "radius",
    )  # fmt: skip

    #: What Maya keeps of a node for its editors, or works out: no setting a person made.
    UNSET = frozenset({
        "caching", "frozen", "nodeState", "isHistoricallyInteresting", "ihi", "blackBox", "renderLayerInfo", "identification", "filmOffset",
        "displayOrder", "vertexColorSource", "uvPivot", "currentUVSet", "currentColorSet", "aiTranslator", "publishedNodeInfo", "holdOut", "lightGroup",
    })  # fmt: skip

    _LIMIT = re.compile(r"(m(?:in|ax)(?:Trans|Rot|Scale)[XYZ]Limit)$")

    def __init__(self):
        self._declared: Dict[str, List[Any]] = {}  # {a node type: (attribute, the one it is a part of, what it is made with) of each a person sets}

    @staticmethod
    def _bare(path: str) -> str:
        """A long name as a census path: its names, namespaces dropped."""
        return "|".join(part.rsplit(":", 1)[-1] for part in path.split("|") if part)

    def _path(self, node: str) -> str:
        long = (cmds.ls(node, long=True) or [node])[0]
        return self._bare(long)

    @staticmethod
    def _plugs_of(node: str, attr: str) -> List[str]:
        """The plugs *attr* of *node* stands for: a compound's children, each by the name
        a wire to it alone carries; anything else itself."""
        last = attr.rsplit(".", 1)[-1]
        try:
            children = cmds.attributeQuery(last.split("[", 1)[0], node=node, listChildren=True) or []
        except RuntimeError:  # a plug-in's plug that is no attribute by that name: as written
            children = []
        stem = f"{attr}." if last.endswith("]") else attr[: len(attr) - len(last)]
        return [f"{stem}{child}" for child in children] or [attr]

    def _driven_through(self, node: str, math: Set[str]) -> Set[str]:
        """``path.plug`` of each plug the network *node* is a part of drives."""
        seen, driven, ahead = set(), set(), [node]
        while ahead:
            here = ahead.pop()
            if here in seen:
                continue
            seen.add(here)
            ends = cmds.listConnections(here, source=False, destination=True, plugs=True, connections=True) or []
            for out, into in zip(ends[::2], ends[1::2]):
                other, _dot, attr = into.partition(".")
                if out.endswith((".message", ".msg")):
                    continue
                if cmds.nodeType(other) in math:
                    ahead.append(other)
                else:
                    driven.update(f"{self._path(other)}.{plug}" for plug in self._plugs_of(other, attr))
        return driven

    #: Nodes that name a file's place, never what a scene is made of.
    REFERENCE = frozenset({"reference"})
    #: What a plain wire may set that says something of the scene: a number, never a matrix, a
    #: shape or a message.
    NUMBERS = frozenset({"bool", "enum", "byte", "short", "long", "float", "double", "doubleLinear", "doubleAngle", "float3", "double3"})
    #: What Maya wires by itself: a joint's parent's scale, taken off it.
    ITS_OWN = frozenset({"inverseScale"})

    def _wired(self, node: str) -> Set[str]:
        """The plugs of *node*, a transform or a shape, that a number of another such sets with
        nothing between: a constraint's own wires, and an effector's, are its own."""
        if not cmds.objectType(node, isAType="dagNode") or any(cmds.objectType(node, isAType=kind) for kind in ("constraint", "ikEffector")):
            return set()
        ends = cmds.listConnections(node, source=True, destination=False, plugs=True, connections=True) or []
        found: Set[str] = set()
        for into, out in zip(ends[::2], ends[1::2]):
            source, attr = out.partition(".")[0], into.partition(".")[2]
            if attr in self.ITS_OWN or not cmds.objectType(source, isAType="dagNode") or cmds.objectType(source, isAType="constraint"):
                continue
            if cmds.getAttr(into, type=True) in self.NUMBERS:
                found.update(self._plugs_of(node, attr))
        return found

    @staticmethod
    def _grouped(node: str, kind: str) -> List[str]:
        """What the set or the display layer *node* holds."""
        if kind == "objectSet":
            held = [held for held in cmds.sets(node, query=True) or [] if "." not in held]
        elif kind == "displayLayer" and node != "defaultLayer":
            held = cmds.editDisplayLayerMembers(node, query=True, fullNames=True) or []
        else:
            return []
        return [member for member in held if not cmds.objectType(member, isAType="constraint")]  # which draws nothing

    def _in_scope(self, scope: Optional[Sequence[Any]]) -> Optional[Set[str]]:
        """The long names of the nodes *scope*'s roots hold, and what feeds them; None: all."""
        if scope is None:
            return None
        roots = cmds.ls([str(n) for n in scope], long=True) or []
        dag = set(roots) | set(cmds.listRelatives(roots, allDescendents=True, fullPath=True) or [])
        fed = set(cmds.ls(cmds.listHistory(list(dag)) or [], long=True) or []) if dag else set()
        groups = cmds.listConnections(list(dag), type="shadingEngine") or [] if dag else []
        shading = set(cmds.ls(groups, long=True) or [])
        for group in set(groups):
            shading.update(cmds.ls(cmds.listHistory(group) or [], long=True) or [])
        return dag | fed | shading

    def _channels(self, node: str) -> Dict[str, Any]:
        out = {}
        for channel in self.CHANNELS:
            if not cmds.attributeQuery(channel, node=node, exists=True):
                continue
            value = cmds.getAttr(f"{node}.{channel}")
            if isinstance(value, list):
                value = [round(float(v), 6) for v in value[0]]
            elif isinstance(value, bool):
                value = int(value)
            elif isinstance(value, float):
                value = round(value, 6)
            out[channel] = value
        return out

    def _settable(self, node: str) -> List[Any]:
        """``(attribute, the one it is a part of, what it is made with)`` of each number,
        choice and text a person may set of *node*'s type. Read off the API at once: a
        command asked about one attribute goes through the type's whole list, and a HumanIK
        character's has thousands (20 minutes and more, against 0.3 s)."""
        import maya.api.OpenMaya as om

        made_of = om.MFnDependencyNode(om.MSelectionList().add(node).getDependNode(0))
        declared = {attr.name: attr for attr in (om.MFnAttribute(made_of.attribute(i)) for i in range(made_of.attributeCount()))}
        rows = []
        for name in cmds.listAttr(node, scalar=True, settable=True, multi=False) or []:
            if name in self.UNSET or name in self.CHANNELS or "." in name:
                continue
            attr = declared.get(name)
            if attr is None and cmds.attributeQuery(name, node=node, exists=True):  # a second name of one
                attr = declared.get(cmds.attributeQuery(name, node=node, longName=True))
            if attr is None or attr.hidden or attr.array or not attr.storable:  # what is worked out is stored nowhere
                continue
            above = None if attr.parent.isNull() else om.MFnAttribute(attr.parent)
            if above is not None and (above.name in self.CHANNELS or above.array):
                continue
            rows.append((name, above.name if above is not None else "", self._made_with(node, name, attr.object())))
        return rows

    @staticmethod
    def _made_with(node: str, name: str, attr: Any) -> Any:
        """What the attribute *name* of *node*, *attr* to the API, holds in a new node, in the
        scene's units as ``getAttr`` tells it."""
        import maya.api.OpenMaya as om

        for kind, reader in ((om.MFn.kNumericAttribute, om.MFnNumericAttribute), (om.MFn.kEnumAttribute, om.MFnEnumAttribute), (om.MFn.kUnitAttribute, om.MFnUnitAttribute)):
            if attr.hasFn(kind):
                try:
                    made = reader(attr).default
                except RuntimeError:  # a unit of 32 bits, which the API reads no default of
                    break
                return made.asUnits(type(made).uiUnit()) if hasattr(made, "asUnits") else made
        return (cmds.attributeQuery(name, node=node, listDefault=True) or [None])[0]

    def _settings(self, node: str, kind: str) -> Dict[str, Any]:
        """``{attribute: value}`` of each number, choice and text a person may set of *node*
        that holds other than its type is made with and nothing drives."""
        if kind not in self._declared:
            self._declared[kind] = self._settable(node)
        out: Dict[str, Any] = {}
        for name, above, made in self._declared[kind]:
            limit = self._LIMIT.match(name)
            if limit and not cmds.getAttr(f"{node}.{limit[1]}Enable"):
                continue  # a limit that is off holds nothing
            try:
                value = cmds.getAttr(f"{node}.{name}")
            except (RuntimeError, ValueError):
                continue
            if isinstance(value, str) or value is None:
                if value:
                    out[name] = value
                continue
            if isinstance(value, (bool, int, float)) and not ptk.SceneCensus.same(float(value), 0.0 if made is None else float(made)):
                fed = [f"{node}.{plug}" for plug in (name, above) if plug]
                if not cmds.listConnections(*fed, source=True, destination=False):
                    out[name] = round(float(value), 6)
        return out

    def _drawn(self, node: str, kind: str) -> Dict[str, Any]:
        """What the shape *node* draws: a mesh's counts, reach, UV and color sets; a curve's
        degree, spans and form."""
        if kind == "mesh":
            counts = cmds.polyEvaluate(node, vertex=True, edge=True, face=True)
            if not isinstance(counts, dict):  # a mesh of nothing is told in words
                return {}
            reach = [v for pair in cmds.polyEvaluate(node, boundingBox=True) for v in pair]
            sets = {"uvSets": cmds.polyUVSet(node, query=True, allUVSets=True), "colorSets": cmds.polyColorSet(node, query=True, allColorSets=True)}
            return {**counts, "reach": [round(float(v), 5) for v in reach], **{word: ",".join(held) for word, held in sets.items() if held}}
        if kind in ("nurbsCurve", "bezierCurve"):
            return {word: cmds.getAttr(f"{node}.{word}") for word in ("degree", "spans", "form")}
        return {}

    @staticmethod
    def _idle_solver(node: str) -> bool:
        """Whether *node* is an IK solver nothing but Maya's IK system holds."""
        if "ikSolver" not in (cmds.nodeType(node, inherited=True) or ()):
            return False
        return not [c for c in cmds.listConnections(node) or [] if cmds.nodeType(c) != "ikSystem"]

    def count(self, scope: Optional[Sequence[Any]] = None) -> Mapping[str, Any]:
        """The open scene's census (``ptk.SceneCensus.to_dict``'s shape): its own nodes,
        not Maya's defaults nor its editors' records, nor construction history."""

        def listed(which: str) -> Set[str]:
            return set(cmds.ls(long=True, **{which: True}) or [])

        # As it plays: Maya holds what was put until it works the scene out again, as its
        # file does on opening (a handle at a share of 0 then stands at its chain's end).
        cmds.dgdirty(allPlugs=True)
        # What every scene is made with is undeletable (its cameras, its layers' managers); so
        # is a node someone locked, or a reference's, and those the scene does hold.
        common = listed("defaultNodes") | listed("readOnly") | (listed("undeletable") - listed("lockedNodes") - listed("referencedNodes"))
        held = self._in_scope(scope)
        counted = [n for n in cmds.ls(long=True) or [] if n not in common and cmds.nodeType(n) not in self.UNCOUNTED]
        counted = [n for n in counted if (held is None or n in held) and not set(cmds.nodeType(n, inherited=True) or ()) & self.HISTORY]
        # A solver no handle uses is Maya's on-demand singleton: its saved file drops it.
        counted = [n for n in counted if not self._idle_solver(n)]
        math = set(ptk.MaReading.MATH) | self.REBUILT
        nodes: Dict[str, Dict[str, Any]] = {}
        loose: Dict[str, int] = {}
        driven: Dict[str, Set[str]] = {}
        keyed: Dict[str, Set[str]] = {}

        def plug_at(text: str) -> None:
            path, _dot, plug = text.partition(".")
            driven.setdefault(path, set()).add(plug)

        for n in counted:
            kind = cmds.nodeType(n)
            parent = (cmds.listRelatives(n, parent=True, fullPath=True) or [""])[0]
            path, above = self._path(n), self._bare(parent)
            for plug in self._wired(n):
                plug_at(f"{path}.{plug}")
            if kind in math:
                ends = cmds.listConnections(n, source=False, destination=True, plugs=True, connections=True) or []
                for out, into in zip(ends[::2], ends[1::2]):
                    node, _dot, attr = into.partition(".")
                    if not out.endswith((".message", ".msg")) and cmds.nodeType(node) not in math:
                        for plug in self._plugs_of(node, attr):
                            plug_at(f"{self._path(node)}.{plug}")
            elif kind.startswith("animCurveT"):
                # A curve is named after what it keys: what it keys counts.
                for into in cmds.listConnections(f"{n}.output", source=False, destination=True, plugs=True) or []:
                    node, _dot, attr = into.partition(".")
                    keyed.setdefault(self._path(node), set()).add(attr)
            elif kind in self.BY_TYPE:
                loose[kind] = loose.get(kind, 0) + 1
            elif kind in ("mesh", "nurbsCurve") and cmds.getAttr(f"{n}.intermediateObject"):
                key = f"{above}|history:{kind}"
                loose[key] = loose.get(key, 0) + 1
            elif kind == "nurbsCurve" and (cmds.listRelatives(parent, shapes=True, noIntermediate=True, fullPath=True) or [n])[0] != n:
                key = f"{above}|more:{kind}"  # one curve's name is all its object holds
                loose[key] = loose.get(key, 0) + 1
            else:
                entry: Dict[str, Any] = {"type": kind, "parent": above}
                grouped = [f"holds>{self._path(held)}" for held in self._grouped(n, kind)]
                if cmds.objectType(n, isAType="transform"):
                    entry["channels"] = self._channels(n)
                if kind not in self.REFERENCE:
                    entry["channels"] = {**entry.get("channels", {}), **self._settings(n, kind), **self._drawn(n, kind)}
                if kind not in self.SELF_MADE:
                    added = cmds.listAttr(n, userDefined=True) or []
                    entry["attributes"] = list(added)
                    links = set()
                    for attr in added:
                        if cmds.getAttr(f"{n}.{attr}", type=True) == "message":
                            for to in cmds.listConnections(f"{n}.{attr}", source=True, destination=False) or []:
                                # A network is rebuilt as the math it computes: a link to a
                                # part of one is a link to what it drives.
                                ends = self._driven_through(to, math) if cmds.nodeType(to) in math else [self._path(to)]
                                links.update(f"{attr}>{end}" for end in ends)
                    entry["links"] = sorted(links)
                entry["links"] = sorted([*entry.get("links", ()), *grouped])
                nodes[path] = entry
        for path, plugs in driven.items():
            nodes.setdefault(path, {"type": "", "parent": ""})["driven"] = sorted(plugs)
        for path, attrs in keyed.items():
            nodes.setdefault(path, {"type": "", "parent": ""})["keyed"] = sorted(attrs)
        return {"version": ptk.SceneCensus.VERSION, "app": "maya", "nodes": nodes, "counted": loose, "shots": self._shots(held)}

    def _shots(self, held: Optional[Set[str]]) -> Dict[str, str]:
        from mayatk.anim_utils.shots._shots import ShotStore

        ShotStore.clear_active()
        out = {}
        for shot in ShotStore.active().sorted_shots():
            members = sorted(self._path(o) for o in shot.objects if cmds.objExists(o))
            if held is None or any(m for m in cmds.ls(list(shot.objects), long=True) or [] if m in held):
                out[shot.name] = f"{shot.start:g}-{shot.end:g} {','.join(members)}"
        return out


class SceneCensus(ptk.SceneCensus):
    """``ptk.SceneCensus`` counted in Maya: :meth:`of_scene` counts the open scene."""

    HOST = _MayaCensusHost()
    #: Maya's turn channels, each with the channel naming its order.
    TURNS = {"rotate": "rotateOrder", "jointOrient": None, "rotateAxis": None}
