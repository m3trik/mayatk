# !/usr/bin/python
# coding=utf-8
"""Maya's lengths and angles, converted by the kind of query that read them.

Maya answers a length in one of two units, by HOW it is asked:

* its INTERNAL unit, the centimeter, whatever the working unit: the API
  (``MFnMesh``, ``MTransformationMatrix``), ``xform -matrix``, ``getAttr`` of a
  matrix, and a distance a renderer reads straight off a plain float
  (``aiRadius``, an area light's local 2x2 plate);
* the WORKING unit (``cmds.currentUnit``): ``getAttr`` of a linear attribute,
  ``xform -translation``, ``exactWorldBoundingBox``.

Angles split the same way: radians inside, the working angle unit (degrees
unless the preferences say otherwise) through ``getAttr``. A value stored as a
plain number (a stamp, a record) holds whatever unit was current when it was
written, so it must say which.

A scene can work in any unit (the Scene Exporter once switched it itself, a
``set_linear_unit`` task), so a value and a unit read apart disagree: a meter
export once labeled every centimeter light position meters. Each conversion here
names the kind of query that produced the value and runs at the moment the
value is read. A deliverable record ships meters (``ptk.SceneRecords``).
"""
import contextlib
import functools
import inspect
from typing import Any, Callable, Optional

try:
    import maya.cmds as cmds
except Exception:
    cmds = None

import pythontk as ptk

from mayatk.core_utils._core_utils import CoreUtils


class Units(ptk.HelpMixin):
    """Lengths and angles between Maya's units and the ones a deliverable ships.

    A *source* or *target* is ``"internal"`` (the centimeter; radians for an
    angle), ``"working"`` (the working unit now) or a unit name -- ``"cm"``,
    ``"m"``, ``"in"`` ... (:attr:`ptk.MathUtils.LENGTH_UNIT_FACTORS`), or
    ``"deg"``, ``"rad"``, ``"min"``, ``"sec"`` for an angle. Values are a
    number or a (nested) sequence of numbers; ``None`` passes through.
    """

    #: Meters in Maya's internal linear unit, the centimeter.
    INTERNAL_M: float = 0.01
    #: Radians in one of each angle unit: pythontk's one table, which
    #: blendertk's ``Units`` reads too (``ptk.MathUtils.ANGLE_UNIT_RADIANS``).
    RADIANS_PER: dict = ptk.MathUtils.ANGLE_UNIT_RADIANS
    #: A Z-up world's axes in the frame's (+Y up), as a row vector turns:
    #: ``(x, y, z) -> (x, z, -y)``, the turn Maya's FBX writer makes.
    Z_UP_TO_FRAME = ((1.0, 0.0, 0.0), (0.0, 0.0, -1.0), (0.0, 1.0, 0.0))
    #: The meters one working unit is in the file each of Maya's writers
    #: writes, by writer (``ptk.ExportContext.register_writer_units``,
    #: registered as this module is imported; ``FbxUtils._writer_unit`` reads
    #: them). A working unit's length reaches the file as its own meters: the
    #: FBX writer writes Maya's internal unit, the centimeter, whatever the
    #: scene works in, and says so (UnitScaleFactor; a chosen unit scales the
    #: root nodes), and USD states its metersPerUnit. Mirror of blendertk's.
    WRITER_UNITS: dict = {
        "fbx": lambda scene, options: scene,
        "usd": lambda scene, options: scene,
    }

    @staticmethod
    def working_as(
        linear: Optional[str] = "cm", angle: Optional[str] = "deg"
    ) -> "_WorkingAs":
        """Maya's working units set to *linear* and *angle* for a block or a
        call (a context manager and a decorator), and put back after; ``None``
        leaves that one as it is.

        Inside, Maya takes and answers every value in those units, and a MEL
        expression or a connection made inside fixes its conversion to them
        (measured: an expression made in meters evaluates in meters after a
        switch to centimeters). So a tool whose stored numbers are in fixed
        units -- the articulated rig's plan, in centimeters and degrees -- runs
        right in a scene that works in any. The switch is kept out of the undo
        queue: undo and redo replay the block's edits and leave the user's units be.
        """
        return _WorkingAs(linear, angle)

    @classmethod
    def internally(cls, *lengths: str) -> Callable:
        """Decorator: the function's body works in centimeters and degrees
        (:meth:`working_as`), whatever the scene works in, so what it reads
        from ``cmds`` and what it reads from the API or a matrix are one unit.

        *lengths* names the arguments a caller gives in the working unit; they
        reach the body in centimeters. A name that is not a parameter is looked
        up in the function's ``**kwargs``, and a string (a pivot's name) passes
        through. What the function returns is not converted.

        Example:
            @Units.internally("pivot", "offset")
            def cut(objects, pivot="center", offset=0.0): ...
        """

        def decorate(fn: Callable) -> Callable:
            signature = inspect.signature(fn)
            extra = [
                name
                for name, p in signature.parameters.items()
                if p.kind is inspect.Parameter.VAR_KEYWORD
            ]

            @functools.wraps(fn)
            def wrapper(*args, **kwargs):
                if cls.working() == "cm" and cls.working("angle") == "deg":
                    return fn(*args, **kwargs)
                bound = signature.bind(*args, **kwargs)
                for given in [bound.arguments] + [
                    bound.arguments[name] for name in extra if name in bound.arguments
                ]:
                    for name in lengths:
                        if not isinstance(given.get(name), (str, type(None))):
                            given[name] = cls.convert(given[name], "working", "cm")
                with cls.working_as():
                    return fn(*bound.args, **bound.kwargs)

            return wrapper

        return decorate

    @staticmethod
    def working(kind: str = "linear") -> str:
        """The working unit now: ``"cm"``, ``"m"`` ... (*kind* ``"linear"``) or
        ``"deg"``, ``"rad"`` ... (``"angle"``)."""
        return str(cmds.currentUnit(query=True, **{kind: True}))

    @staticmethod
    def scene() -> str:
        """The length unit the scene works in: :meth:`working`, or inside a
        :meth:`working_as` block the one it puts back. What a plain number
        saved with no word of its unit is in."""
        return _WorkingAs.outer[0] if _WorkingAs.outer else Units.working()

    @classmethod
    def said(cls) -> dict:
        """The working units as the scene's record says them (``ptk.SceneUnit``). Mirror of
        blendertk's."""
        kept = cmds.fileInfo(ptk.SceneUnit.KEPT, query=True) or [None]
        return {
            "linear_unit": ptk.MaTextScene.LINEAR.says(cls.working(), kept[0]),
            "angular_unit": ptk.MaTextScene.ANGULAR.says(cls.working("angle")),
        }

    @classmethod
    def give(cls, said: Any) -> list:
        """Work the scene in the units a record *said*, each only where it says of it at all;
        the ones it named. Maya's numbers stay as they are. Mirror of blendertk's."""
        if "linear_unit" in said:
            unit = said["linear_unit"]
            cmds.currentUnit(linear=ptk.MaTextScene.LINEAR.given(unit))
            cmds.fileInfo(remove=ptk.SceneUnit.KEPT)
            if ptk.MaTextScene.LINEAR.rides(unit):
                cmds.fileInfo(ptk.SceneUnit.KEPT, unit)
        if "angular_unit" in said:
            cmds.currentUnit(angle=ptk.MaTextScene.ANGULAR.given(said["angular_unit"]))
        return [key for key in ("linear_unit", "angular_unit") if said.get(key)]

    @classmethod
    def metres_per(cls, unit: str = "internal") -> float:
        """Meters in one *unit* (``"internal"``, ``"working"`` or a unit name).

        Raises:
            ValueError: An unknown unit name.
        """
        if unit == "internal":
            return cls.INTERNAL_M
        name = cls.working() if unit == "working" else unit
        factor = ptk.MathUtils.metres_per_unit(name)
        if factor is None:
            raise ValueError(f"Unknown length unit {name!r}.")
        return factor

    @classmethod
    def convert(cls, value: Any, source: str = "internal", target: str = "m") -> Any:
        """A length (or lengths) from *source* units to *target* units.

        Example:
            Units.convert(m[12:15])  # a world matrix's translation, in meters
            Units.convert(1.0, "m", "working")  # a meter, as cmds.xform takes it
        """
        return cls._scaled(value, cls.metres_per(source) / cls.metres_per(target))

    @classmethod
    def angle(cls, value: Any, source: str = "working", target: str = "deg") -> Any:
        """An angle (or angles) from *source* units to *target* units.

        Example:
            Units.angle(cmds.getAttr(f"{spot}.coneAngle"), target="rad")
        """
        return cls._scaled(value, cls._radians_per(source) / cls._radians_per(target))

    @classmethod
    def upright(cls, points: Any) -> Any:
        """A point (or points) of the scene, in the frame's axes (+Y up): a
        Z-up scene's ``(x, y, z)`` is ``(x, z, -y)``, a Y-up scene's as it is.
        Lengths keep their unit; ``None`` passes through.

        Example:
            Units.upright(cmds.xform(node, q=True, ws=True, t=True))
        """
        if points is None:
            return None
        if points and isinstance(points[0], (list, tuple)):
            return [cls.upright(p) for p in points]
        p = [float(v) for v in points]
        if str(cmds.upAxis(query=True, axis=True)).lower() != "z":
            return p
        return [sum(p[k] * cls.Z_UP_TO_FRAME[k][i] for k in range(3)) for i in range(3)]

    @classmethod
    def frame_matrix(cls, matrix: Any, source: str = "internal") -> list:
        """A world matrix (16 floats, row vectors, as ``xform -q -ws -matrix``
        reads it: in *source* units) in the frame: meters, +Y up. Its axis
        rows are turned (:meth:`upright`), its position row turned and
        scaled; 16 floats.
        """
        m = [float(v) for v in matrix]
        rows = [cls.upright(m[i * 4 : i * 4 + 3]) for i in range(4)]
        rows[3] = cls.convert(rows[3], source, "m")
        return [v for i in range(4) for v in (*rows[i], m[i * 4 + 3])]

    @classmethod
    def _radians_per(cls, unit: str) -> float:
        name = "rad" if unit == "internal" else unit
        if name == "working":
            name = cls.working("angle")
        if name not in cls.RADIANS_PER:
            raise ValueError(f"Unknown angle unit {name!r}.")
        return cls.RADIANS_PER[name]

    @classmethod
    def _scaled(cls, value: Any, factor: float) -> Any:
        if value is None:
            return None
        if isinstance(value, (list, tuple)):
            return [cls._scaled(v, factor) for v in value]
        return float(value) * factor


class _WorkingAs(contextlib.ContextDecorator):
    """:meth:`Units.working_as`: re-entrant, a no-op when the units already are."""

    #: The length unit each block now open found, the outermost first.
    outer: list = []

    def __init__(self, linear: Optional[str], angle: Optional[str]):
        self.units = (linear, angle)
        self._saved = []

    def __enter__(self) -> "_WorkingAs":
        current = (Units.working("linear"), Units.working("angle"))
        wanted = tuple(w or c for w, c in zip(self.units, current))
        self._saved.append(current if current != wanted else None)
        if current != wanted:
            self._switch(wanted)
            self.outer.append(current[0])
        return self

    def __exit__(self, *exc) -> bool:
        saved = self._saved.pop()
        if saved is not None:
            self.outer.pop()
            self._switch(saved)
        return False

    @staticmethod
    def _switch(units) -> None:
        """Not recorded: Maya queues a unit switch as an edit, and an undo that stops halfway, as one
        past a ``bakePartialHistory`` can, would leave the scene in the block's units."""
        with CoreUtils.undo_disabled():
            cmds.currentUnit(linear=units[0], angle=units[1])


# A registration that must run at import (CODE_STANDARD section 4): the shared
# table states no host's rows, and each reader of Maya's imports this module
# first (it reads the scene's unit here), so they are stated before any is read.
ptk.ExportContext.register_writer_units("maya", Units.WRITER_UNITS)
