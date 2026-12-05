# !/usr/bin/python
# coding=utf-8
"""Light Rig manager: save, manage, swap and restore named light rigs.

The engine is pythontk's, written once (``ptk.LightRig``): :class:`MayaLightRigHost`
is what it asks of Maya, and :class:`LightRig` binds it with Maya's tables and
overrides nothing. Its panel is tentacle's Light Rigs tool
(``slots/tools/light_rig.py``), which tentacle's Lighting menu opens, in Maya
and Blender alike (blendertk binds the same engine).

A *rig* is the lights under one scene group, plus the plugs it overrides on
nodes it does not own (the office lights turned off, a material's emission),
and how each light fixture of the scene lights the room (``fixtures``:
``ptk.LightRigFixture`` -- glow, emissive or lamp). Rigs are plain JSON
payloads in the rig library every host and tool shares
(``ptk.LightRigPayload.library``), so a rig saved in one scene lights another,
in Maya or Blender, and a look match outside Maya saves into the same library.

A rig is version 2 (``ptk.LightRigPayload``): each light is its statement in
UsdLux's terms, read and built by Maya's light statement adapter
(:class:`~mayatk.light_utils.light_statements.LightStatements`), and where it
stands -- meters, +Y up, ``rotateXYZ`` degrees, emitting along its local -Z,
whatever units and up axis the scene works in. A version 1 rig is read as
version 2 at the library's door (``ptk.LightRig.load``), its notice said once.
What a statement does not hold is said by name when a rig is saved: a light
the statement cannot hold (a sky dome, a mesh or photometric light) and a
light's filters (a gobo) are left out.

The overrides keep version 1's terms: a plug's value in centimeters and
degrees, under ``Units.working_as()``. A driver an override took over is
reconnected in the scene's own units, which size the unit conversion Maya
inserts.

Applying a rig never deletes a light it does not own. Its overrides win: one
on a driven plug takes it over -- the connection is broken, reported, and
reconnected by swap back or undo -- so a rig sets the state it was made in
wherever it goes; a locked plug is left alone and reported. An override of an
Arnold bridge's emission lands on the material the bridge follows
(``ArnoldBridge.authored_plug``): the export ships the material, so a rig can
never bake one glow and ship another.
"""

from typing import Any, ContextManager, Dict, List, Optional, Set, Tuple

try:
    import maya.cmds as cmds
except ImportError:
    cmds = None

import pythontk as ptk

# from this package:
from mayatk.core_utils._core_utils import CoreUtils
from mayatk.core_utils.plugins._plugins import Plugins
from mayatk.core_utils.units import Units
from mayatk.light_utils._light_utils import LightUtils
from mayatk.light_utils.light_statements import LightStatements


class _MayaLightRigHostInternal(object):
    """Maya reads and writes behind :class:`MayaLightRigHost`."""

    #: Destinations that only register a node in a scene list (never "a user").
    _REGISTRIES = (
        "defaultRenderUtilityList",
        "defaultTextureList",
        "defaultShaderList",
    )
    #: User-attribute types a rig rebuilds.
    _USER_TYPES = ("bool", "long", "short", "byte", "float", "double", "string")
    #: The Maya type a user attribute another host spelled is built as, by its
    #: value's Python type (Blender writes ``int``, ``str``...).
    _VALUE_TYPES = {bool: "bool", int: "long", float: "double", str: "string"}
    #: A version 2 light's keys that are not its statement's.
    _PLACEMENT = ("name", "translate", "rotateXYZ", "visible", "user_attrs")

    # ------------------------------------------------------------- user attributes
    @classmethod
    def _user_attrs(cls, node: str) -> Dict[str, Dict[str, Any]]:
        """*node*'s user attributes a rig carries: ``{attr: {"type", "value"}}``."""
        user = {}
        for attr in cmds.listAttr(node, userDefined=True) or []:
            try:
                kind = cmds.getAttr(f"{node}.{attr}", type=True)
                value = cmds.getAttr(f"{node}.{attr}")
            except (RuntimeError, ValueError):
                continue
            if kind in cls._USER_TYPES:
                user[attr] = {"type": kind, "value": value}
        return user

    @classmethod
    def _set_user_attrs(cls, node: str, user_attrs: Dict[str, Dict[str, Any]]) -> None:
        for attr, spec in user_attrs.items():
            if not cmds.attributeQuery(attr, node=node, exists=True):
                kind = spec.get("type")
                if kind not in cls._USER_TYPES:
                    kind = cls._VALUE_TYPES.get(type(spec["value"]), "string")
                if kind == "string":
                    cmds.addAttr(node, longName=attr, dataType="string")
                else:
                    cmds.addAttr(node, longName=attr, attributeType=kind)
            cls._set(f"{node}.{attr}", spec["value"])

    # ------------------------------------------------------------- scene graph
    @staticmethod
    def _light_shapes(group: str) -> List[str]:
        if not cmds.objExists(group):
            return []
        root = cmds.ls(group, long=True)[0]
        return [s for s in LightUtils.all_lights() if s.startswith(root + "|")]

    @staticmethod
    def _filters(shape: str) -> List[str]:
        if not cmds.attributeQuery("aiFilters", node=shape, exists=True):
            return []
        out = []
        for i in cmds.getAttr(f"{shape}.aiFilters", multiIndices=True) or []:
            out += (
                cmds.listConnections(
                    f"{shape}.aiFilters[{i}]", source=True, destination=False
                )
                or []
            )[:1]
        return out

    @classmethod
    def _owned_nodes(cls, shapes: List[str]) -> set:
        """The filters and texture nodes a rig's lights made: what goes with them."""
        owned = set()
        for node in shapes + [f for s in shapes for f in cls._filters(s)]:
            if node not in shapes:
                owned.add(node)
            for tex in (
                cmds.listConnections(node, source=True, destination=False, type="file")
                or []
            ):
                owned.add(tex)
                owned.update(
                    cmds.listConnections(
                        tex, source=True, destination=False, type="place2dTexture"
                    )
                    or []
                )
        return owned

    @classmethod
    def _used_outside(cls, node: str, owned: set, shapes: set) -> bool:
        for dst in (
            cmds.listConnections(node, source=False, destination=True, shapes=True)
            or []
        ):
            if cmds.nodeType(dst) in cls._REGISTRIES or dst in owned:
                continue
            if set(cmds.ls(dst, long=True) or []) & shapes:
                continue
            return True
        return False

    # ------------------------------------------------------------- writes
    @staticmethod
    def _set(plug: str, value: Any) -> None:
        if isinstance(value, str):
            cmds.setAttr(plug, value, type="string")
        elif isinstance(value, (list, tuple)):
            try:
                cmds.setAttr(plug, *value)
            except RuntimeError:
                cmds.setAttr(plug, *value, type="double3")
        else:
            cmds.setAttr(plug, value)

    @staticmethod
    def _owner(node: str, attr: str) -> Optional[str]:
        """*node*, or its shape, whichever carries *attr* (an override names the transform)."""
        for candidate in [node] + (
            cmds.listRelatives(node, shapes=True, fullPath=True) or []
        ):
            if cmds.attributeQuery(attr, node=candidate, exists=True):
                return candidate
        return None

    @staticmethod
    def _driver(plug: str) -> Optional[str]:
        """The plug driving *plug* (past a unit conversion), or None."""
        sources = cmds.listConnections(
            plug, source=True, destination=False, plugs=True, skipConversionNodes=True
        )
        return sources[0] if sources else None

    @classmethod
    def _plug(cls, node: str, attr: str) -> Optional[Tuple[str, str]]:
        """``(named, landed)`` for an override of ``node.attr``, or None when there
        is no such attribute: the plug on *node* or its shape (:meth:`_owner`),
        and the one the override lands on -- for an Arnold bridge's emission
        the material it follows (:meth:`ArnoldBridge.authored_plug`), what the
        export ships, so a rig cannot bake one glow and ship another."""
        from mayatk.mat_utils.arnold_bridge import ArnoldBridge

        real = "visibility" if attr == "visible" else attr
        owner = cls._owner(node, real)
        if owner is None:
            return None
        plug = f"{owner}.{real}"
        return plug, ArnoldBridge.authored_plug(plug)

    @staticmethod
    def _plug_key(plug: str) -> str:
        """*plug* under its node's full path: two spellings of one plug compare equal."""
        node, _, attr = plug.partition(".")
        return f"{(cmds.ls(node, long=True) or [node])[0]}.{attr}"

    @classmethod
    def _set_overrides(
        cls,
        node: str,
        attrs: Dict[str, Any],
        scene_units: Optional[Tuple[str, str]] = None,
    ) -> Tuple[List[str], List[str]]:
        """Set *attrs* on a node the rig does not own: ``(left alone, disconnected)``,
        one line each with the reason.

        A plug a connection drives is disconnected and set: the rig's state wins
        wherever it is applied -- a scene may drive from a texture what the
        rig's own scene left constant (an office's emission) -- and the
        snapshot keeps the connection (:meth:`_current_values`), so swap back
        and undo reconnect it. A value ``{"from": plug}`` reconnects, under
        *scene_units* (``(linear, angle)``, the scene's own): Maya sizes the
        unit conversion it inserts from the working units at connect time, so
        the link comes back as the scene made it. Each override lands where
        :meth:`_plug` resolves it (callers pass ``LightRig.landed_overrides``).
        """
        if not cmds.objExists(node):
            return [f"{node}: not in the scene"], []
        skipped, disconnected = [], []
        for attr, value in attrs.items():
            found = cls._plug(node, attr)
            if found is None:
                skipped.append(f"{node}.{attr}: no such attribute")
                continue
            plug = found[1]
            owner, _, real = plug.partition(".")
            if cmds.getAttr(plug, lock=True):
                skipped.append(f"{node}.{attr}: locked, left alone")
                continue
            if isinstance(value, dict) and "from" in value:
                if cmds.objExists(value["from"]):
                    with Units.working_as(*(scene_units or (None, None))):
                        cmds.connectAttr(value["from"], plug, force=True)
                else:
                    skipped.append(f"{node}.{attr}: its driver {value['from']} is gone")
                continue
            driven = [
                child
                for child in cmds.attributeQuery(real, node=owner, listChildren=True)
                or []
                if cls._driver(f"{owner}.{child}")
            ]
            if driven:  # one channel driven: the compound cannot be set whole
                skipped.append(
                    f"{node}.{attr}: its {', '.join(driven)} driven, left alone"
                )
                continue
            driver = cls._driver(plug)
            if driver:
                for source in (
                    cmds.listConnections(
                        plug, source=True, destination=False, plugs=True
                    )
                    or []
                ):
                    cmds.disconnectAttr(source, plug)
                disconnected.append(f"{node}.{attr}: disconnected from {driver}")
            cls._set(plug, value)
        return skipped, disconnected

    @classmethod
    def _current_values(
        cls, section: Optional[Dict[str, Dict[str, Any]]]
    ) -> Dict[str, Dict[str, Any]]:
        """The scene's current values of the plugs *section* names (missing ones
        dropped); a driven plug's is its driver, ``{"from": plug}``."""
        out = {}
        for node, attrs in (section or {}).items():
            if not cmds.objExists(node):
                continue
            for attr in attrs:
                found = cls._plug(node, attr)
                if found is None:
                    continue
                plug = found[1]
                driver = cls._driver(plug)
                if driver:
                    out.setdefault(node, {})[attr] = {"from": driver}
                    continue
                value = cmds.getAttr(plug)
                if isinstance(value, list) and value and isinstance(value[0], tuple):
                    value = list(value[0])
                out.setdefault(node, {})[attr] = value
        return out

    # ------------------------------------------------------------- lights
    @staticmethod
    def _up() -> str:
        """The scene's up axis, ``"y"`` or ``"z"``."""
        return cmds.upAxis(query=True, axis=True)

    @classmethod
    def _capture(cls, group: str) -> Tuple[List[Dict[str, Any]], List[str]]:
        """``(lights, notices)``: each light under *group* as Maya's light
        statement adapter states it, and where it stands."""
        shapes = cls._light_shapes(group)
        shape_of = {
            cmds.listRelatives(s, parent=True, fullPath=True)[0]: s for s in shapes
        }
        pairs, notices = LightStatements.read(shapes)
        up, lights = cls._up(), []
        with Units.working_as("cm", "deg"):
            for tf, statement in pairs:
                name = tf.split("|")[-1]
                m = cmds.xform(tf, query=True, worldSpace=True, matrix=True)
                light = dict({"name": name}, **statement)
                light.update(
                    ptk.LightRigStatement.from_world(
                        [v / LightStatements.CM for v in m[12:15]],
                        [[m[c * 4 + r] for c in range(3)] for r in range(3)],
                        up,
                    )
                )
                if not cmds.getAttr(tf + ".visibility"):
                    light["visible"] = False
                shape = shape_of.get(tf)
                user = cls._user_attrs(shape) if shape else {}
                if user:
                    light["user_attrs"] = user
                filters = sorted({cmds.nodeType(f) for f in cls._filters(shape)}) if shape else []
                if filters:
                    notices.append(
                        f"The light {name}'s filters ({', '.join(filters)}) are not "
                        "held by a version 2 rig; they were left out."
                    )
                lights.append(light)
        return lights, notices

    @classmethod
    def _build(cls, light: Dict[str, Any]) -> Tuple[Optional[str], List[str]]:
        """Build version 2 *light* at the scene's root, where it stands:
        ``(its transform, or None, what the build said)``."""
        name = light["name"]
        statement = {k: v for k, v in light.items() if k not in cls._PLACEMENT}
        translate, rotation = ptk.LightRigStatement.to_world(light, cls._up())
        with Units.working_as("cm", "deg"):
            # Made under a name of its own, then named: a light of its name
            # elsewhere in the scene must not be the one this path finds.
            made = cmds.createNode("transform", name=f"{name}__light_rig", skipSelect=True)
            tf = "|" + cmds.rename(cmds.ls(made, long=True)[0], name)
            cmds.xform(
                tf, worldSpace=True, translation=[v * LightStatements.CM for v in translate]
            )
            cmds.xform(
                tf, worldSpace=True, rotation=ptk.Quaternion.matrix_euler("xyz", rotation)
            )
        if light.get("visible") is False:
            cmds.setAttr(tf + ".visibility", 0)
        tf, notices = LightStatements.build(tf, statement)
        lights = set(LightUtils.all_lights())
        shape = next(
            (s for s in cmds.listRelatives(tf, shapes=True, fullPath=True) or [] if s in lights),
            None,
        )
        if shape is None:
            cmds.delete(tf)
            return None, notices or [f"{name}: Maya built no light for it, left out"]
        leaf = tf.split("|")[-1]
        if leaf != name:
            notices.insert(0, f"{name}: the name was taken, built as {leaf}")
        if light.get("user_attrs"):
            cls._set_user_attrs(shape, light["user_attrs"])
        return tf, notices


class MayaLightRigHost(_MayaLightRigHostInternal):
    """The ``ptk.LightRigHost`` Maya is: scene groups of lights, plugs, and the
    ``light_rigs`` record on the scene store (``DataNodes``)."""

    package = "mayatk"

    def payload_units(self) -> ContextManager:
        """Centimeters and degrees, whatever the scene works in: the overrides' units."""
        return Units.working_as()

    def scene_units(self) -> Tuple[str, str]:
        """``(linear, angle)``: what a driver the rig hands back reconnects in."""
        return Units.working("linear"), Units.working("angle")

    def undo_step(self, name: str) -> ContextManager:
        return CoreUtils.undo_chunk(name)

    def record_store(self) -> Any:
        from mayatk.node_utils.data_nodes import DataNodes

        return DataNodes

    def exists(self, node: str) -> bool:
        return bool(cmds.objExists(node))

    def source(self) -> Dict[str, Any]:
        """``{"host": "maya", "version": MtoA's}`` (no version without MtoA)."""
        out: Dict[str, Any] = {"host": LightStatements.HOST}
        if Plugins.is_loaded("mtoa"):
            out["version"] = cmds.pluginInfo("mtoa", query=True, version=True)
        return out

    def prepare(self, kinds: Set[str], group: str) -> None:
        """Load MtoA where it is installed (Arnold's lights and ``ai*``
        attributes exist only with it), outside the swap's undo step."""
        if Plugins.available("mtoa"):
            Plugins.load("mtoa")

    def capture_lights(self, group: str) -> Tuple[List[Dict[str, Any]], List[str]]:
        return self._capture(group)

    def remove_group(self, group: str) -> List[str]:
        """Delete *group*, its lights, and the filters and textures only they used."""
        shapes = self._light_shapes(group)
        owned = self._owned_nodes(shapes)
        shape_set = set(shapes)
        doomed = sorted(n for n in owned if not self._used_outside(n, owned, shape_set))
        if doomed:
            cmds.delete(doomed)
        cmds.delete(group)
        return [group] + doomed

    def group_parent(self, group: str) -> Optional[str]:
        parent = cmds.listRelatives(group, parent=True, fullPath=True)
        return parent[0] if parent else None

    def group_lights(
        self, made: List[str], group: str, parent: Optional[str]
    ) -> Tuple[str, List[str]]:
        grp = (
            cmds.group(made, name=group, world=True)
            if made
            else cmds.group(empty=True, name=group, world=True)
        )
        if parent:
            grp = cmds.parent(grp, parent)[0]  # lights keep their world placement
        return grp, [c.split("|")[-1] for c in cmds.listRelatives(grp, children=True) or []]

    def build_light(self, light: Dict[str, Any]) -> Tuple[Optional[str], List[str]]:
        return self._build(light)

    def plug(self, node: str, attr: str) -> Optional[Tuple[str, str]]:
        return self._plug(node, attr)

    def plug_key(self, plug: str) -> str:
        return self._plug_key(plug)

    def set_overrides(
        self, node: str, attrs: Dict[str, Any], scene_units: Any = None
    ) -> Tuple[List[str], List[str]]:
        return self._set_overrides(node, attrs, scene_units)

    def current_values(
        self, section: Optional[Dict[str, Dict[str, Any]]]
    ) -> Dict[str, Dict[str, Any]]:
        return self._current_values(section)


class LightRig(ptk.LightRig):
    """Save, manage, swap and restore named light rigs (see the module docstring
    and ``ptk.LightRig``).

    Parameters:
        group: The scene group a rig's lights live under when neither the call
            nor the payload names one.
        store: The rig library; default ``ptk.LightRigPayload.library()``,
            shared with every scene, host and tool.

    Example:
        >>> rig = LightRig(group="MOODY_LIGHTS")
        >>> rig.save("moody_v1", description="first pass")
        >>> rig.apply("moody_v2")   # the scene's rig swapped; the outgoing one kept
        >>> rig.swap_back()         # and back again
    """

    HOST = MayaLightRigHost()
    #: The version 1 settings an override may name, onto Maya's attributes.
    HOST_SETTINGS = {
        "intensity": "intensity",
        "exposure": "aiExposure",
        "cone": "coneAngle",
        "penumbra": "penumbraAngle",
        "dropoff": "dropoff",
        "radius": "aiRadius",
        "spread": "aiSpread",
        "normalize": "aiNormalize",
        "samples": "aiSamples",
        "decay": "decayRate",
        "specular": "aiSpecular",
        "diffuse": "aiDiffuse",
        "volume": "aiVolume",
        "roundness": "aiRoundness",
        "camera": "aiCamera",
        "color": "color",
    }
    HOST_FIXTURE_MODES = {
        "glow": (False, False),
        "emissive": (True, False),
        "lamp": (False, True),
    }
    #: What lets a mesh's emission light the room in Arnold: its visibility to diffuse rays.
    DIFFUSE_VISIBILITY = (
        "aiVisibleInDiffuseReflection",
        "aiVisibleInDiffuseTransmission",
    )
