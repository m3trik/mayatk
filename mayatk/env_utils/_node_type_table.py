# !/usr/bin/python
# coding=utf-8
"""Write ``node_types.json.gz``: what Maya declares of every node type.

A ``.ma`` names an attribute by its short name and leaves out each one at its
default, so reading one needs Maya's own declarations. They are read once from a
Maya with its stock plug-ins loaded, and shipped::

    mayapy -m mayatk.env_utils._node_type_table
"""

import gzip
import json
from typing import Any, Dict, List, Optional, Tuple

import pythontk as ptk


class NodeTypeTable:
    """The table :class:`pythontk.MaNodeTypes` reads:
    ``{type: [parent type, classification, {attribute: [short name, type, flags, parent,
    default, enum fields?]}, [plug-in, version]?]}``, each type with what its parent does not
    declare alike, and the plug-in that gives it where Maya itself does not.

    The flags: ``k`` keyable, ``a`` array, ``h`` hidden, ``c`` in the channel box, ``r``
    readable, ``w`` writable, ``u`` used as a color. Defaults are in degrees, centimeters
    and Maya's 6000 ticks a second."""

    #: The plug-ins whose nodes a scene of stock Maya can hold.
    PLUGINS = (
        "AbcImport", "bullet", "cgfxShader", "curveWarp", "dx11Shader", "Fur", "gameFbxExporter", "GamePipeline", "glslShader",
        "GPUBuiltInDeformer", "gpuCache", "hairPhysicalShader", "ik2Bsolver", "ikSpringSolver", "lookdevKit", "matrixNodes",
        "mayaCharacterization", "mayaHIK", "MayaMuscle", "meshReorder", "mlDeformer", "modelingToolkit", "mtoa",
        "nearestPointOnMesh", "polyBoolean", "quatNodes", "renderSetup", "retargeterNodes", "rotateHelper", "sceneAssembly",
        "shaderFXPlugin", "stereoCamera", "svgFileTranslator", "timeSliderBookmark", "Type", "Unfold3D",
    )  # fmt: skip
    FLAGS = (
        ("k", "keyable"), ("a", "array"), ("h", "hidden"), ("c", "channelBox"), ("r", "readable"), ("w", "writable"), ("u", "usedAsColor"),
    )  # fmt: skip

    def __init__(self):
        import maya.api.OpenMaya as om

        def names(kinds) -> Dict[int, str]:
            return {v: k[1:] for k, v in vars(kinds).items() if k.startswith("k") and isinstance(v, int)}

        self.om = om
        self.numbers, self.data = names(om.MFnNumericData), names(om.MFnData)
        units = om.MFnUnitAttribute
        self.units = {units.kAngle: "angle", units.kDistance: "distance", units.kTime: "time"}

    def write(self, path: Optional[str] = None) -> str:
        path = path or ptk.MaNodeTypes.PATH
        raw = json.dumps(self.table(), separators=(",", ":"), default=str).encode()
        with open(path, "wb") as fh:
            fh.write(gzip.compress(raw, 9, mtime=0))
        return path

    def table(self) -> Dict[str, list]:
        import maya.cmds as cmds

        from mayatk.core_utils.plugins._plugins import Plugins

        given = {}
        for plugin in self.PLUGINS:
            try:
                Plugins.load(plugin)
            except Plugins.LoadError:
                print(f"{plugin} is not installed: its nodes are left out")
                continue
            if cmds.pluginInfo(plugin, query=True, loaded=True):  # one that finds no graphics card lets go
                by = [plugin, cmds.pluginInfo(plugin, query=True, version=True)]
                given.update(dict.fromkeys(cmds.pluginInfo(plugin, query=True, dependNode=True) or (), by))
        rows, chains, kinds = {}, {}, {}
        for name in cmds.allNodeTypes(includeAbstract=True):
            name = name.replace(" (abstract)", "")
            rows[name] = self.rows(name)
            try:
                chains[name] = cmds.nodeType(name, isTypeName=True, inherited=True) or [name]
            except RuntimeError:
                chains[name] = [name]
            kinds[name] = (cmds.getClassification(name) or [""])[0] if rows[name] is not None else ""
        # An abstract type may not say its own parent: its children do.
        above = {kid: up for chain in chains.values() for up, kid in zip(chain, chain[1:])}
        table = {}
        for name in sorted({kind for chain in chains.values() for kind in chain} | set(chains)):
            held: Dict[str, list] = {}
            for up in chains.get(name, [name])[:-1]:
                held.update(rows.get(up) or {})
            own = {attr: row for attr, row in (rows.get(name) or {}).items() if held.get(attr) != row}
            table[name] = [above.get(name), kinds.get(name, ""), own, *([given[name]] if name in given else [])]
        return table

    def rows(self, node_type: str) -> Optional[Dict[str, list]]:
        """What *node_type* declares, in order; ``None`` where Maya does not say."""
        try:
            attrs = self.om.MNodeClass(node_type).getAttributes()
        except (RuntimeError, ValueError):
            return None
        return dict(self.row(attr) for attr in attrs)

    def row(self, attr) -> Tuple[str, List[Any]]:
        om, fn = self.om, self.om.MFnAttribute(attr)
        kind, default, fields = attr.apiTypeStr, None, None
        if kind in ("kFloatLinearAttribute", "kFloatAngleAttribute"):
            kind, default = "distance" if "Linear" in kind else "angle", 0.0
        elif attr.hasFn(om.MFn.kEnumAttribute):
            enum = om.MFnEnumAttribute(attr)
            kind, default = "enum", enum.default
            try:
                fields = {str(i): enum.fieldName(i) for i in range(enum.getMin(), enum.getMax() + 1) if enum.fieldName(i)}
            except RuntimeError:
                fields = None
        elif attr.hasFn(om.MFn.kUnitAttribute):
            unit = om.MFnUnitAttribute(attr)
            kind, default = self.units.get(unit.unitType(), "unit"), unit.default
            if kind == "angle":
                default = default.asDegrees()
            elif kind == "distance":
                default = default.asCentimeters()
            elif kind == "time":
                default = default.asUnits(om.MTime.k6000FPS)
        elif attr.hasFn(om.MFn.kNumericAttribute):
            number = om.MFnNumericAttribute(attr)
            kind = self.numbers.get(number.numericType(), "um")
            try:
                default = number.default
            except (RuntimeError, TypeError):
                default = None
            default = list(default) if isinstance(default, tuple) else default
        elif attr.hasFn(om.MFn.kMatrixAttribute):
            kind = "matrix"
        elif attr.hasFn(om.MFn.kMessageAttribute):
            kind = "message"
        elif attr.hasFn(om.MFn.kTypedAttribute):
            typed = om.MFnTypedAttribute(attr)
            kind = f"t:{self.data.get(typed.attrType(), '')}"
            if kind == "t:String":
                try:
                    default = om.MFnStringData(typed.default).string() or None
                except (RuntimeError, TypeError, ValueError):
                    default = None
                if default and not default.isprintable():
                    default = None  # memory Arnold left unset
        elif attr.hasFn(om.MFn.kCompoundAttribute):
            kind = "compound"
        flags = "".join(letter for letter, name in self.FLAGS if getattr(fn, name))
        parent = None if fn.parent.isNull() else om.MFnAttribute(fn.parent).name
        row = [fn.shortName, kind, flags, parent, default]
        return fn.name, row + [fields] if fields else row


if __name__ == "__main__":
    import maya.standalone

    maya.standalone.initialize()
    print(NodeTypeTable().write())
