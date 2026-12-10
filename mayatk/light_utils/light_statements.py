# !/usr/bin/python
# coding=utf-8
"""Maya's read and build adapter for the light statement (:class:`pythontk.LightStatement`).

A light is stated once, in UsdLux's terms and meters; this is the one place
that reads a Maya light as a statement and makes a Maya node a statement's
light. Every factor between Maya's values and the statement's is the factor
table's (:class:`pythontk.LightFactors`, host ``"maya"``); this module holds
only how Maya and Arnold spell each control, measured on Maya 2025 and MtoA
5.4 in instances the tooling launched:

- Arnold renders in Maya's internal centimeters whatever the working unit,
  so every size here is read and set in centimeters: a point's or spot's
  ``aiRadius`` (a plain float the transform's scale does not reach), an
  area light's plate (2 cm by its world scale), an Arnold disk's radius
  (1 cm by its world X scale).
- ``aiUseColorTemperature`` replaces the color with the temperature's
  blackbody at its brightest channel, written in the scene's rendering space
  (``LightFactors.kelvin_factor``); ``emitDiffuse`` and ``emitSpecular`` off
  zero Arnold's diffuse and specular.
- A spot's cone is its full angle; Arnold lights ``coneAngle + 2 *
  penumbraAngle`` and shapes the edge by ``dropoff``. The statement holds the
  half angle; the penumbra and dropoff ride ``attrs["maya"]``.

The read states color in linear Rec.709 through the scene's color
management, unclamped; the build sets it in the scene's rendering space.
What a statement cannot hold, and what a build cannot make, is said by name.
"""

import logging
import math
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

try:  # guarded like every mayatk module: the surface must import without Maya
    from maya import cmds
except ImportError:
    cmds = None

import pythontk as ptk

# From this package:
from mayatk.core_utils._core_utils import CoreUtils
from mayatk.core_utils.plugins._plugins import Plugins
from mayatk.core_utils.units import Units


class _LightStatementsInternal(object):
    """Maya's spelling of each control, behind :class:`LightStatements`."""

    #: The factor table's host.
    HOST = "maya"
    #: The color space the statement's color is in.
    REC709 = "scene-linear Rec.709-sRGB"
    #: Centimeters in a meter: Arnold renders in Maya's internal unit.
    CM = 100.0
    #: Lights the statement does not hold yet, and why (a refusal of the
    #: factor table's is its own, :meth:`pythontk.LightFactors.refusal`).
    UNSTATED: Dict[str, str] = {
        "aiSkyDomeLight": "a sky dome, which the light statement does not hold yet "
        "(a route that lights a world carries it as its world)",
        "aiMeshLight": "a mesh light, which the light statement does not hold",
        "aiLightPortal": "a light portal, which lights nothing itself",
        "ambientLight": "an ambient light, which UsdLux has no light for",
        "volumeLight": "a volume light, which UsdLux has no light for",
    }
    #: Maya's own controls a statement carries in ``attrs["maya"]`` where they
    #: differ from the node's default: the decay Arnold ignores, the spot's
    #: edge (pending the proof), and Arnold's sampling and visibility.
    MAYA_ATTRS: Tuple[str, ...] = (
        "decayRate",
        "penumbraAngle",
        "dropoff",
        "aiSamples",
        "aiVolumeSamples",
        "aiVolume",
        "aiIndirect",
        "aiMaxBounces",
        "aiShadowDensity",
        "aiShadowColor",
        "aiCamera",
        "aiTransmission",
        "aiSss",
        "aiSpread",
        "aiRoundness",
        "aiSoftEdge",
        "aiResolution",
        "aiAov",
    )
    #: ``attrs["maya"]`` key naming the node type where the statement's type
    #: has more than one Maya light (an ``aiAreaLight`` quad states a RectLight).
    NODE_TYPE = "nodeType"
    #: What each statement type builds by default.
    BUILDS: Dict[str, str] = {
        "SphereLight": "pointLight",
        "RectLight": "areaLight",
        "DiskLight": "aiAreaLight",
        "DistantLight": "directionalLight",
    }
    #: An ``aiAreaLight``'s shape (``aiTranslator``) by the type it states.
    AI_AREA_SHAPES: Dict[str, str] = {
        "RectLight": "quad",
        "DiskLight": "disk",
        "CylinderLight": "cylinder",
    }
    #: How far apart a disk's X and Y radii may be before it is an ellipse.
    _ROUND = 1e-4

    @staticmethod
    def _name(node: str) -> str:
        """*node*'s shortest unique name, for a notice."""
        named = cmds.ls(node) or [node]
        return named[0]

    @staticmethod
    def _is_light(shape: str) -> bool:
        from mayatk.light_utils._light_utils import LightUtils

        if cmds.ls(shape, lights=True):
            return True
        return cmds.nodeType(shape) in LightUtils.ARNOLD_LIGHT_TYPES

    @classmethod
    def _light_shapes(cls, nodes: Optional[Iterable[str]]) -> List[Tuple[str, str]]:
        """``(transform, shape)`` for each light under *nodes* (transforms or
        light shapes), or in the scene when *nodes* is None."""
        from mayatk.light_utils._light_utils import LightUtils

        if nodes is None:
            shapes = LightUtils.all_lights()
        else:
            if isinstance(nodes, str):
                nodes = [nodes]
            shapes = []
            for node in cmds.ls(list(nodes), long=True) or []:
                if cmds.objectType(node, isAType="shape"):
                    candidates = [node]
                else:
                    candidates = (
                        cmds.listRelatives(node, shapes=True, fullPath=True) or []
                    )
                shapes += [
                    s
                    for s in candidates
                    if not cmds.getAttr(f"{s}.intermediateObject") and cls._is_light(s)
                ]
        out = []
        for shape in dict.fromkeys(shapes):
            parents = cmds.listRelatives(shape, parent=True, fullPath=True)
            if parents:
                out.append((parents[0], shape))
        return out

    @staticmethod
    def _get(shape: str, names: Sequence[str], default: Any) -> Any:
        """The first of *names* the shape has (MtoA spells its controls on
        Maya's lights ``ai*``, and on an ``aiAreaLight`` aliases them), else *default*."""
        for name in names:
            if cmds.attributeQuery(name, node=shape, exists=True):
                value = cmds.getAttr(f"{shape}.{name}")
                return value[0] if isinstance(value, list) else value
        return default

    @staticmethod
    def _plug(shape: str, names: Sequence[str]) -> Optional[str]:
        for name in names:
            if cmds.attributeQuery(name, node=shape, exists=True):
                return f"{shape}.{name}"
        return None

    @staticmethod
    def _rendering_space() -> Optional[str]:
        """The scene's rendering space, or None with color management off (Rec.709)."""
        try:
            if not cmds.colorManagementPrefs(query=True, cmEnabled=True):
                return None
            return cmds.colorManagementPrefs(query=True, renderingSpaceName=True)
        except RuntimeError:
            return None

    @classmethod
    def _convert(
        cls, color: Sequence[float], src: Optional[str], dst: Optional[str]
    ) -> List[float]:
        """*color* from *src* to *dst* (None: Rec.709).

        Raises:
            KeyError: A space pythontk does not convert.
        """
        import numpy as np

        src, dst = src or cls.REC709, dst or cls.REC709
        out = ptk.ImgUtils.convert_scene_linear(np.asarray(color, dtype=float), src, dst)
        return [float(v) for v in out[:3]]

    @staticmethod
    def _world_axes(transform: str) -> Tuple[float, float, float]:
        """The lengths of *transform*'s world X, Y and Z axes (its world scale)."""
        m = cmds.xform(transform, query=True, matrix=True, worldSpace=True)
        return tuple(math.sqrt(sum(v * v for v in m[i : i + 3])) for i in (0, 4, 8))

    @classmethod
    def _states(cls, shape: str) -> Tuple[Optional[str], Optional[str]]:
        """``(statement type, refusal)`` for *shape*."""
        kind = cmds.nodeType(shape)
        refusal = ptk.LightFactors.refusal(cls.HOST, kind)
        if refusal:
            return None, refusal
        if kind in cls.UNSTATED:
            return None, cls.UNSTATED[kind]
        entry = ptk.LightFactors.lights(cls.HOST).get(kind)
        if entry is None:
            return None, f"a {kind}, which the light factor table has no entry for"
        if kind == "aiAreaLight":
            shape_name = cls._get(shape, ("aiTranslator",), "") or "quad"
            if shape_name == "cylinder":
                return None, (
                    "an Arnold cylinder light, whose length and radius are not "
                    "measured yet"
                )
            if shape_name not in ("quad", "disk"):
                return None, f"an Arnold area light of shape {shape_name!r}"
            return ("DiskLight" if shape_name == "disk" else "RectLight"), None
        return entry["states"][0], None

    @classmethod
    def _normalize_of(cls, kind: str, shape: str) -> Optional[bool]:
        """The light's normalize, or None where the table has one entry for it."""
        if len(ptk.LightFactors.lights(cls.HOST)[kind]["factors"]) == 1:
            return None
        return bool(cls._get(shape, ("aiNormalize", "normalize"), True))

    @classmethod
    def _maya_attrs(cls, shape: str) -> Dict[str, Any]:
        """``attrs["maya"]``: each of :attr:`MAYA_ATTRS` the shape holds off its default."""
        out: Dict[str, Any] = {}
        for attr in cls.MAYA_ATTRS:
            if not cmds.attributeQuery(attr, node=shape, exists=True):
                continue
            value = cmds.getAttr(f"{shape}.{attr}")
            if isinstance(value, list):  # a compound (aiShadowColor)
                value = list(value[0])
                default = [
                    float(
                        (cmds.attributeQuery(child, node=shape, listDefault=True) or [0])[0]
                    )
                    for child in cmds.attributeQuery(attr, node=shape, listChildren=True)
                    or []
                ]
                if default and all(abs(a - b) < 1e-6 for a, b in zip(value, default)):
                    continue
            elif isinstance(value, str):
                if value in ("", "default"):
                    continue
            else:
                default = cmds.attributeQuery(attr, node=shape, listDefault=True)
                if default and abs(float(value) - float(default[0])) < 1e-6:
                    continue
            out[attr] = value
        return out

    @classmethod
    def _read_one(
        cls, transform: str, shape: str, space: Optional[str], notices: List[str]
    ) -> Optional[Dict[str, Any]]:
        """*shape*'s statement, or None having said why."""
        name = cls._name(transform)
        light_type, refusal = cls._states(shape)
        if light_type is None:
            notices.append(f"The light {name} is {refusal}; it was not stated.")
            return None
        kind = cmds.nodeType(shape)
        intensity = float(cmds.getAttr(f"{shape}.intensity"))
        if cmds.listConnections(f"{shape}.intensity", source=True, destination=False):
            notices.append(
                f"The light {name}'s intensity is driven; its value now is stated."
            )
        kelvin = None
        if cls._get(shape, ("aiUseColorTemperature",), False):
            kelvin = float(cls._get(shape, ("aiColorTemperature",), 6500.0))
        try:
            conv = ptk.LightFactors.to_statement(
                cls.HOST,
                kind,
                intensity,
                normalize=cls._normalize_of(kind, shape),
                kelvin=kelvin,
                statement_type=light_type,
            )
        except ValueError as error:
            notices.append(f"The light {name} was not stated: {error}")
            return None
        statement: Dict[str, Any] = {
            "type": conv.type,
            "intensity": conv.intensity,
            "exposure": float(cls._get(shape, ("aiExposure", "exposure"), 0.0)),
            "normalize": conv.normalize,
        }
        statement["color"] = cls._read_color(shape, name, kelvin, space, notices)
        if kelvin is not None:
            statement["enableColorTemperature"] = True
            statement["colorTemperature"] = kelvin
        diffuse = float(cls._get(shape, ("aiDiffuse",), 1.0)) * float(
            bool(cls._get(shape, ("emitDiffuse",), True))
        )
        specular = float(cls._get(shape, ("aiSpecular",), 1.0)) * float(
            bool(cls._get(shape, ("emitSpecular",), True))
        )
        if diffuse != 1.0:
            statement["diffuse"] = diffuse
        if specular != 1.0:
            statement["specular"] = specular
        if not cls._get(shape, ("aiCastShadows",), True):
            statement["shadow:enable"] = False
        statement.update(cls._read_size(transform, shape, conv.type, name, notices))
        attrs = cls._maya_attrs(shape)
        if kind == "spotLight":
            statement["shaping:cone:angle"] = float(cmds.getAttr(f"{shape}.coneAngle")) / 2.0
            if attrs.get("penumbraAngle") or attrs.get("dropoff"):
                notices.append(
                    f"The light {name}'s cone edge rides Maya's own attributes "
                    f"(pending: {ptk.LightFactors.pending_note('cone edge')})"
                )
        if kind != cls._builds(conv.type, statement):
            attrs[cls.NODE_TYPE] = kind
        if attrs:
            statement["attrs"] = {cls.HOST: attrs}
        if (
            conv.type == "SphereLight"
            and statement.get("treatAsPoint")
            and not conv.normalize
            and intensity
        ):
            notices.append(
                f"The light {name} renders no light in Arnold (a point with "
                "normalize off and radius 0); it is stated as it is set."
            )
        for note in conv.pending:
            notices.append(
                f"The light {name} is stated through a pending factor "
                f"({note}: {ptk.LightFactors.pending_note(note)})"
            )
        return statement

    @classmethod
    def _read_color(
        cls,
        shape: str,
        name: str,
        kelvin: Optional[float],
        space: Optional[str],
        notices: List[str],
    ) -> List[float]:
        """The statement's color: linear Rec.709, unclamped."""
        authored = [float(v) for v in cmds.getAttr(f"{shape}.color")[0]]
        if kelvin is not None:
            if any(abs(v - 1.0) > 1e-6 for v in authored):
                notices.append(
                    f"The light {name}'s color is unused under its color temperature "
                    "(Arnold replaces it); it is not stated."
                )
            try:
                return ptk.LightFactors.kelvin_color(kelvin, space)
            except KeyError:
                notices.append(
                    f"The light {name}'s rendering space {space!r} is not one pythontk "
                    "converts; its temperature is stated as a Rec.709 scene renders it."
                )
                return [1.0, 1.0, 1.0]
        if cmds.listConnections(f"{shape}.color", source=True, destination=False):
            notices.append(
                f"The light {name}'s color is driven (a texture or a connection); "
                "its value now is stated."
            )
        try:
            color = cls._convert(authored, space, None)
        except KeyError:
            notices.append(
                f"The light {name}'s rendering space {space!r} is not one pythontk "
                "converts; its color is stated as authored."
            )
            return authored
        if any(v < -1e-6 for v in color):
            notices.append(
                f"The light {name}'s color lies outside Rec.709 ("
                + ", ".join(f"{v:.4g}" for v in color)
                + " in linear Rec.709); it is stated unclamped."
            )
        return color

    @classmethod
    def _read_size(
        cls, transform: str, shape: str, light_type: str, name: str, notices: List[str]
    ) -> Dict[str, Any]:
        """The statement's sizes, in world meters."""
        if light_type == "SphereLight":
            radius = float(cls._get(shape, ("aiRadius",), 0.0)) / cls.CM
            return {"radius": radius, **({"treatAsPoint": True} if radius == 0 else {})}
        if light_type == "DistantLight":
            return {"angle": float(cls._get(shape, ("aiAngle",), 0.0))}
        sx, sy, _sz = cls._world_axes(transform)
        if light_type == "DiskLight":
            if abs(sx - sy) > cls._ROUND * max(sx, sy, 1.0):
                notices.append(
                    f"The light {name} is an elliptical disk, which UsdLux has no "
                    "shape for; it is stated round, at its X radius."
                )
            return {"radius": sx / cls.CM}
        return {"width": 2.0 * sx / cls.CM, "height": 2.0 * sy / cls.CM}

    @classmethod
    def _builds(cls, light_type: str, statement: Dict[str, Any]) -> Optional[str]:
        """The Maya light a statement of *light_type* builds by default."""
        if light_type == "SphereLight" and "shaping:cone:angle" in statement:
            return "spotLight"
        return cls.BUILDS.get(light_type)

    @classmethod
    def _kind_to_build(cls, statement: Dict[str, Any]) -> Optional[str]:
        """The Maya light *statement* builds: the node type its ``attrs["maya"]``
        names where that type states it, else :meth:`_builds`."""
        named = ((statement.get("attrs") or {}).get(cls.HOST) or {}).get(cls.NODE_TYPE)
        lights = ptk.LightFactors.lights(cls.HOST)
        if named in lights and statement["type"] in lights[named]["states"]:
            return named
        return cls._builds(statement["type"], statement)

    @staticmethod
    def _arnold() -> bool:
        """Whether Arnold's light attributes exist here: mtoa loaded, or loads."""
        if Plugins.is_loaded("mtoa"):
            return True
        if not Plugins.available("mtoa"):
            return False
        try:
            Plugins.load("mtoa")
        except Plugins.LoadError:
            return False
        return True

    @classmethod
    def _shape_for(cls, transform: str, kind: str) -> str:
        """*transform*'s light shape of *kind*: kept where it has one, else made,
        every other light or locator shape under it removed."""
        shapes = cmds.listRelatives(transform, shapes=True, fullPath=True) or []
        keep = next((s for s in shapes if cmds.nodeType(s) == kind), None)
        drop = [
            s
            for s in shapes
            if s != keep and (cls._is_light(s) or cmds.nodeType(s) == "locator")
        ]
        if drop:
            cmds.delete(drop)
        if keep:
            return keep
        cmds.shadingNode(kind, asLight=True, parent=transform, skipSelect=True)
        made = [
            s
            for s in cmds.listRelatives(transform, shapes=True, fullPath=True) or []
            if cmds.nodeType(s) == kind
        ][0]
        leaf = transform.rsplit("|", 1)[-1].rsplit(":", 1)[-1]
        return cmds.ls(cmds.rename(made, f"{leaf}Shape"), long=True)[0]

    @classmethod
    def _build_color(
        cls,
        statement: Dict[str, Any],
        space: Optional[str],
        name: str,
        notices: List[str],
    ) -> Tuple[List[float], Optional[float]]:
        """``(the color to set in *space*, the kelvin Arnold should use or None)``.

        A temperature is Arnold's own where the statement's color is the one
        Maya's read states for it in this space (``ptk.LightFactors.kelvin_color``), else
        folded into the color, said by name.
        """
        color = [float(v) for v in statement["color"]]
        kelvin = None
        if statement["enableColorTemperature"]:
            k = float(statement["colorTemperature"])
            try:
                own = ptk.LightFactors.kelvin_color(k, space)
            except KeyError:
                own = None
            if own is not None and all(
                abs(a - b) <= 1e-3 * max(1.0, abs(b)) for a, b in zip(color, own)
            ):
                return [1.0, 1.0, 1.0], k
            blackbody = ptk.ImgUtils.blackbody_rgb(k)
            color = [c * b for c, b in zip(color, blackbody)]
            notices.append(
                f"The light {name}'s color temperature is folded into its color "
                "(its color is not the temperature's own, which Arnold's "
                "temperature replaces)."
            )
        try:
            out = cls._convert(color, None, space)
        except KeyError:
            notices.append(
                f"The rendering space {space!r} is not one pythontk converts; the "
                f"light {name}'s color is set as stated, in linear Rec.709."
            )
            out = color
        if any(v < 0.0 for v in out):
            notices.append(
                f"The light {name}'s color falls outside this scene's rendering space "
                f"{space or cls.REC709} ("
                + ", ".join(f"{v:.4g}" for v in out)
                + "); set below 0 to 0. To keep it, set the scene's rendering space "
                "to ACEScg or Rec.2020."
            )
            out = [max(0.0, v) for v in out]
        return out, kelvin

    @classmethod
    def _set_plate(
        cls,
        transform: str,
        size: Tuple[float, float],
        name: str,
        notices: List[str],
    ) -> None:
        """Scale *transform* so its world X and Y axes are *size* (centimeters by unit scale)."""
        plug = f"{transform}.scale"
        if cmds.getAttr(plug, lock=True) or any(
            cmds.getAttr(f"{transform}.s{a}", lock=True)
            or cmds.listConnections(f"{transform}.s{a}", source=True, destination=False)
            for a in "xyz"
        ):
            notices.append(
                f"The light {name}'s scale, which sizes it, is locked or driven; "
                "its size was not set."
            )
            return
        before = cmds.getAttr(plug)[0]
        cmds.setAttr(plug, 1.0, 1.0, before[2])
        px, py, _ = cls._world_axes(transform)
        sx = size[0] / px if px else size[0]
        sy = size[1] / py if py else size[1]
        cmds.setAttr(
            plug,
            math.copysign(sx, before[0] or 1.0),
            math.copysign(sy, before[1] or 1.0),
            before[2],
        )
        children = cmds.listRelatives(transform, children=True, type="transform") or []
        if children:
            notices.append(
                f"The light {name}'s scale sizes it, and scales its "
                f"{len(children)} child transform(s) too."
            )

    @classmethod
    def _build(cls, transform: str, statement: Dict[str, Any]) -> List[str]:
        """:meth:`build` on *transform*: its notices."""
        notices: List[str] = []
        checked = ptk.LightStatement.validate(dict(statement))
        name = cls._name(transform)
        if not checked.ok:
            return [
                f"{name}'s light is no light statement ({'; '.join(checked.errors)}); "
                "it was not built."
            ]
        if cmds.nodeType(transform) != "transform":
            return [f"{name} is a {cmds.nodeType(transform)}; it was not made a light."]
        held = [
            s
            for s in cmds.listRelatives(transform, shapes=True, fullPath=True) or []
            if not (cls._is_light(s) or cmds.nodeType(s) == "locator")
        ]
        if held:
            return [
                f"{name} holds a {cmds.nodeType(held[0])}; it was not made a light."
            ]
        kind = cls._kind_to_build(statement)
        if kind is None:
            return [
                f"Maya has no light for a {statement['type']}; {name} was not built."
            ]
        arnold = cls._arnold()
        if kind.startswith("ai") and not arnold:
            return [
                f"{name} is a {statement['type']}, which Maya builds as Arnold's "
                f"{kind}; Arnold (mtoa) is not available, so it was not built."
            ]
        resolved = ptk.LightStatement.resolved(dict(statement))
        space = cls._rendering_space()
        color, kelvin = cls._build_color(resolved, space, name, notices)
        try:
            conv = ptk.LightFactors.from_statement(
                cls.HOST,
                kind,
                float(resolved["intensity"]),
                normalize=bool(resolved["normalize"]),
                kelvin=kelvin,
            )
        except ValueError as error:
            return notices + [f"{name} was not built: {error}"]

        with Units.working_as("cm", "deg"):
            shape = cls._shape_for(transform, kind)
            missing: List[str] = []

            def put(names: Sequence[str], value: Any) -> None:
                plug = cls._plug(shape, names)
                if plug is None:
                    missing.append(names[0])
                elif isinstance(value, (list, tuple)):
                    cmds.setAttr(plug, *value, type="double3")
                elif isinstance(value, str):
                    cmds.setAttr(plug, value, type="string")
                else:
                    cmds.setAttr(plug, value)

            cmds.setAttr(f"{shape}.intensity", conv.intensity)
            cmds.setAttr(f"{shape}.color", *color, type="double3")
            put(("aiExposure", "exposure"), float(resolved["exposure"]))
            put(("aiNormalize", "normalize"), bool(conv.normalize))
            put(("aiUseColorTemperature",), kelvin is not None)
            if kelvin is not None:
                put(("aiColorTemperature",), kelvin)
            put(("aiDiffuse",), float(resolved["diffuse"]))
            put(("aiSpecular",), float(resolved["specular"]))
            for flag in ("emitDiffuse", "emitSpecular"):
                if cmds.attributeQuery(flag, node=shape, exists=True):
                    cmds.setAttr(f"{shape}.{flag}", True)
            put(("aiCastShadows",), bool(resolved["shadow:enable"]))
            light_type = resolved["type"]
            if kind == "aiAreaLight":
                put(("aiTranslator",), cls.AI_AREA_SHAPES[light_type])
            if light_type == "SphereLight":
                radius = 0.0 if resolved["treatAsPoint"] else float(resolved["radius"])
                put(("aiRadius",), radius * cls.CM)
                if radius == 0.0 and not conv.normalize and conv.intensity:
                    notices.append(
                        f"The light {name} renders no light in Arnold (a point with "
                        "normalize off and radius 0)."
                    )
            elif light_type == "DistantLight":
                put(("aiAngle",), float(resolved["angle"]))
            elif light_type == "RectLight":
                cls._set_plate(
                    transform,
                    (
                        float(resolved["width"]) * cls.CM / 2.0,
                        float(resolved["height"]) * cls.CM / 2.0,
                    ),
                    name,
                    notices,
                )
            elif light_type == "DiskLight":
                r = float(resolved["radius"]) * cls.CM
                cls._set_plate(transform, (r, r), name, notices)
            attrs = dict((statement.get("attrs") or {}).get(cls.HOST) or {})
            attrs.pop(cls.NODE_TYPE, None)
            if kind == "spotLight":
                cmds.setAttr(
                    f"{shape}.coneAngle", 2.0 * float(resolved["shaping:cone:angle"])
                )
                for attr in ("penumbraAngle", "dropoff"):
                    cmds.setAttr(f"{shape}.{attr}", float(attrs.pop(attr, 0.0)))
                if float(resolved["shaping:cone:softness"]) and not (
                    cmds.getAttr(f"{shape}.penumbraAngle")
                    or cmds.getAttr(f"{shape}.dropoff")
                ):
                    notices.append(
                        f"The light {name}'s cone softness was not built (pending: "
                        f"{ptk.LightFactors.pending_note('cone edge')})"
                    )
            unset = []
            for attr, value in attrs.items():
                if not cmds.attributeQuery(attr, node=shape, exists=True):
                    unset.append(attr)
                    continue
                try:
                    put((attr,), value)
                except RuntimeError:
                    unset.append(attr)
            if unset:
                notices.append(
                    f"The light {name}'s Maya attribute(s) {', '.join(unset)} are not "
                    f"on its {kind}; they were not set."
                )
            if missing:
                notices.append(
                    f"The light {name} has no {', '.join(missing)} (Arnold, mtoa, is "
                    "not loaded); "
                    + ("they were" if len(missing) > 1 else "it was")
                    + " not set."
                )
        others = sorted(h for h in (statement.get("attrs") or {}) if h != cls.HOST)
        if others:
            notices.append(
                f"The light {name} carries settings of {', '.join(others)}, which "
                "Maya does not hold; they were not built."
            )
        return notices

    # ------------------------------------------------------------- written files
    @staticmethod
    def _animated(transform: str) -> bool:
        """Whether something upstream of *transform*'s light shape changes
        with time (a time curve, an expression, the time node): its statement
        may move. Its whole history is read: a key on an animation layer
        reaches the light through a blend node, one on a utility node's input
        through that node, and a driven key moves only with a keyed driver
        (measured on Maya 2025); ``cmds.keyframe`` lists no curve of an
        Arnold control, which is no keyable channel (MtoA 5.4). A layer's
        curves count while it can move the value: a muted layer, or one whose
        weight is 0, each with no input, holds them still."""
        shape = (cmds.listRelatives(transform, shapes=True, fullPath=True) or [None])[0]
        if not shape:
            return False
        history = cmds.listHistory(shape) or []
        # The time curves are ``AnimUtils.TIME_CURVE_TYPES``, a layer above this one.
        timed = ["animCurveTA", "animCurveTL", "animCurveTT", "animCurveTU", "expression", "time"]
        moving = set(cmds.ls(history, type=timed) or [])
        for layer in cmds.ls(history, type="animLayer") if moving else ():

            def held(attr: str, still: float) -> bool:
                plug = f"{layer}.{attr}"
                return cmds.getAttr(plug) == still and not cmds.listConnections(plug, source=True, destination=False)

            if held("mute", True) or held("weight", 0.0):  # its curves and its own keys
                moving -= set(cmds.animLayer(layer, query=True, animCurves=True) or [])
                moving -= set(cmds.listConnections(layer, source=True, destination=False) or [])
        return bool(moving)

    @classmethod
    def _file_entries(
        cls, nodes: Optional[Union[str, Iterable[str]]] = None
    ) -> Tuple[List[Dict[str, Any]], Dict[str, List[str]]]:
        """The entries a pass over a file Maya's FBX writer wrote joins its
        lights by (``ptk.MeshConvert.state_fbx_lights``): each light under
        *nodes* (a write's DAG nodes, what is under them included; default
        every light of the scene) :meth:`read` states, keyed by its DAG path
        root to node, each name with its namespace, which is the path the
        writer gives its node (a selection's ancestors included), once per
        instance (the writer gives each its own light: measured on Maya
        2025); none hidden (a file states every light it holds).

        Returns:
            tuple: ``(entries, refused)``: the entries, and ``{name: the
            read's notices}`` for each light the read states nothing of.
        """
        from mayatk.light_utils._light_utils import LightUtils

        scope = None
        if nodes is not None:
            nodes = [nodes] if isinstance(nodes, str) else list(nodes)
            # Guarded: an empty list makes ``ls`` list every node.
            scope = set(cmds.ls(nodes, dag=True, long=True) or []) if nodes else set()
        entries: List[Dict[str, Any]] = []
        refused: Dict[str, List[str]] = {}
        for shape in LightUtils.all_lights():
            leaf = shape.rsplit("|", 1)[-1]
            for transform in cmds.listRelatives(shape, allParents=True, fullPath=True) or []:
                if scope is not None and not scope & {transform, f"{transform}|{leaf}"}:
                    continue
                pairs, notices = cls.read([transform])
                if pairs:
                    path = transform.strip("|").split("|")
                    entries.append(ptk.LightTransfer.entry(path, pairs[0][1]))
                else:
                    refused[transform.rsplit("|", 1)[-1]] = notices
        return entries, refused

    @classmethod
    def _name_animated(cls, form: str, stated: Iterable[str], logger=None) -> List[str]:
        """Name, once on *logger* under the file's *form* (``"FBX"``), each
        light of *stated* (the DAG paths a pass over a written file reports
        stated) whose shape the scene keys or drives (:meth:`_animated`).
        Maya's FBX writer keys a light's intensity and color, and the pass
        leaves a light the file animates as written, so one it stated moves
        by what the writer keys none of (an Arnold control: exposure, color
        temperature; measured 2026-12-08), and the file states it at the
        scene's frame. Returns the names."""
        names = [cls._name(path) for path in stated if cmds.objExists(path) and cls._animated(path)]
        if names:
            (logger or logging.getLogger(__name__)).info(
                "%s: %s animated, stated at frame %g (its writer keys none of what animates it).",
                form,
                ", ".join(names),
                cmds.currentTime(query=True),
            )
        return names



class LightStatements(_LightStatementsInternal):
    """Maya's adapter pair for :class:`pythontk.LightStatement`: :meth:`read`
    states the scene's lights, :meth:`build` makes a node a statement's light.

    Mirrored by name and behavior in blendertk (``btk.LightStatements``).
    """

    @classmethod
    def read(
        cls, nodes: Optional[Union[str, Iterable[str]]] = None
    ) -> Tuple[List[Tuple[str, Dict[str, Any]]], List[str]]:
        """State each light of *nodes*, unfolded.

        Parameters:
            nodes: Transforms or light shapes; ``None`` reads every light in
                the scene. A transform without a light is passed over.

        Returns:
            tuple: ``(pairs, notices)``: ``[(transform (full path), statement)]``
            for each light stated, and a notice for each light
            the statement cannot hold (a sky dome, a mesh or photometric
            light, a cylinder), left out, and for one stated with something
            to say (a color outside Rec.709, stated unclamped; a spot's cone
            edge, pending the proof).
        """
        notices: List[str] = []
        out: Dict[str, Dict[str, Any]] = {}
        space = cls._rendering_space()
        with Units.working_as("cm", "deg"):
            for transform, shape in cls._light_shapes(nodes):
                if transform in out:
                    notices.append(
                        f"{cls._name(transform)} holds more than one light; "
                        f"{cls._name(shape)} was not stated."
                    )
                    continue
                statement = cls._read_one(transform, shape, space, notices)
                if statement is None:
                    continue
                checked = ptk.LightStatement.validate(statement)
                if not checked.ok:  # a plate scaled to no area, say
                    notices.append(
                        f"The light {cls._name(transform)} was not stated: "
                        f"{'; '.join(checked.errors)}."
                    )
                    continue
                out[transform] = statement
        return list(out.items()), notices

    @classmethod
    @CoreUtils.undoable
    def build(cls, node: str, statement: Dict[str, Any]) -> Tuple[str, List[str]]:
        """Make *node* the light *statement* states, whatever it is now.

        A light of another type is replaced and one of its type set; an empty
        transform or a locator becomes the light. An area light's size is its
        transform's scale, as Maya builds it: the scale is set so the world
        size holds, and a light whose transform has children is said to scale
        them. One undo chunk.

        Parameters:
            node: A transform, or a shape under one.
            statement: The light (:class:`pythontk.LightStatement`).

        Returns:
            tuple: ``(transform, notices)``: the node's transform (full path;
            *node* when it is not in the scene), and a notice for each thing
            not built or not built whole: a statement type Maya has no light
            for, a node holding geometry, a color below 0 in this scene's
            rendering space (with the cure), a folded temperature, a cone edge
            pending the proof, attributes not applied.
        """
        transform = (cmds.ls(node, long=True) or [None])[0]
        if transform and cmds.objectType(transform, isAType="shape"):
            transform = (cmds.listRelatives(transform, parent=True, fullPath=True) or [None])[0]
        if not transform:
            return node, [f"{node} is not in the scene; its light was not built."]
        return transform, cls._build(transform, statement)
