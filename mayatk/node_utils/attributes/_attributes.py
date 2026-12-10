# !/usr/bin/python
# coding=utf-8
"""Consolidated attribute utilities for Maya.

Provides ``Attributes`` — a single authoritative class for creating,
querying, setting, connecting, locking, and filtering Maya node attributes.
Includes a YAML-based preset system for templated attribute bundles.
"""

import contextlib
import fnmatch
import logging
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple, Union

try:
    import maya.cmds as cmds
    import maya.mel as mel
    from maya.api import OpenMaya as om
except ImportError:
    cmds = None  # type: ignore[assignment]
    mel = None  # type: ignore[assignment]
    om = None  # type: ignore[assignment]

import pythontk as ptk

from mayatk.core_utils._core_utils import CoreUtils
from mayatk.core_utils.undo_recorder import UndoRecorder


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


class AttributeTemplate:
    """Defines the configuration for a Maya attribute."""

    def __init__(
        self,
        long_name: str,
        attribute_type: str = "float",
        keyable: bool = True,
        min_value: Optional[float] = None,
        max_value: Optional[float] = None,
        default_value: Optional[Any] = None,
        enum_names: Optional[List[str]] = None,
        used_as_color: bool = False,
    ):
        self.long_name = long_name
        self.attribute_type = attribute_type
        self.keyable = keyable
        self.min_value = min_value
        self.max_value = max_value
        self.default_value = default_value
        self.enum_names = enum_names
        self.used_as_color = used_as_color

    def __repr__(self):
        return f"<AttributeTemplate '{self.long_name}' ({self.attribute_type})>"


class Preset(NamedTuple):
    """A named bundle of attributes loaded from a YAML template."""

    description: str
    templates: List[AttributeTemplate]


# ---------------------------------------------------------------------------
# Main class
# ---------------------------------------------------------------------------


logger = logging.getLogger(__name__)


class Attributes(ptk.HelpMixin):
    """Consolidated utility for managing Maya node attributes.

    Covers creation, querying, setting, connecting, locking/unlocking,
    filtering, and YAML-based preset management.
    """

    Template = AttributeTemplate
    Preset = Preset

    PRESETS: Dict[str, Preset] = {}
    """Attribute presets keyed by name, auto-loaded from ``templates/*.yaml``."""

    _DATA_TYPES = frozenset(
        {
            "string",
            "stringArray",
            "matrix",
            "doubleArray",
            "Int32Array",
            "vectorArray",
            "pointArray",
            "mesh",
            "lattice",
            "nurbsCurve",
            "nurbsSurface",
        }
    )

    # ------------------------------------------------------------------
    # Attribute name abbreviation  (long → short)
    # ------------------------------------------------------------------
    # Overrides for names that don't follow the camelCase pattern
    # (e.g. "shear" needs "sh" to avoid collision with "scale").
    _ATTR_SHORT_OVERRIDES: Dict[str, str] = {
        "shearXY": "shxy",
        "shearXZ": "shxz",
        "shearYZ": "shyz",
    }

    @staticmethod
    def has_attr(node: str, attr: str) -> bool:
        """Return True if *attr* exists on *node*."""
        return bool(cmds.attributeQuery(attr, node=str(node), exists=True))

    @staticmethod
    def set_plug_literal(plug: str, value: str) -> None:
        """Write *value* to a string *plug* VERBATIM, bypassing DG expansion.

        ``cmds.setAttr(plug, value, type="string")`` is not literal for every
        plug: a ``file`` node's ``fileTextureName`` auto-expands a resolvable
        relative path straight back to absolute, so a relativized scene cannot
        be written -- or restored -- through it. ``MPlug.setString`` stores the
        string as given.

        Raises (``RuntimeError``) when the plug cannot be written -- locked or
        connected -- so callers that count successes stay accurate; callers
        wanting a soft skip should catch it. ``MPlug.setString`` alone is not on
        the undo queue, so the write is recorded (``UndoRecorder``): the
        ``cmds.setAttr`` anchor it replaced undid the write but redid the OLD
        value.

        One home for a trap that otherwise gets rediscovered per call site --
        see ``MatUtils.stage_textures_relative`` and
        ``MatSnapshot.restore_network``.
        """
        node, _, attr = plug.rpartition(".")
        sel = om.MSelectionList()
        sel.add(node)
        target = om.MFnDependencyNode(sel.getDependNode(0)).findPlug(attr, False)
        if target.isLocked or target.isDestination:
            raise RuntimeError(f"Cannot write '{plug}': it is locked or connected.")
        with (
            UndoRecorder.record() as recorder,
            recorder.state(target.asString, target.setString),
        ):
            target.setString(value)

    @staticmethod
    def set_plug(plug: str, value: Any, force: bool = False) -> None:
        """Write *value* to *plug*, optionally bypassing a lock.

        ``value`` may be a scalar, a string, or a 3-tuple. Tuples are written
        as ``type="double3"`` when the plug is a ``float3``/``double3``
        compound; strings carry the ``type="string"`` Maya requires. ``None``
        on a string plug writes it empty: it is what ``cmds.getAttr`` reads
        from a never-set one, so a value read back always writes back -- as
        ``""``, which names nothing, as ``None`` did.

        With ``force=True``, the plug is unlocked for the duration of the
        write and re-locked afterwards. When ``force=False`` and the plug
        is locked, the write is silently skipped.

        A **connected** plug is skipped in both modes: it is no more writable
        than a locked one, but unlike a lock ``force`` cannot clear it —
        disconnecting is destructive, and a caller asking to set a value has
        not asked to break a rig.
        """
        if not cmds.objExists(plug):
            return
        locked = bool(cmds.getAttr(plug, lock=True))
        if locked and not force:
            # Silently skip — caller did not request a force-write.
            return
        if locked and force:
            cmds.setAttr(plug, lock=False)
        try:
            # Tested after the unlock so that ``settable`` reports on the
            # connection alone rather than on the lock we just cleared.
            if not cmds.getAttr(plug, settable=True):
                return
            if isinstance(value, (tuple, list)) and cmds.getAttr(plug, type=True) in (
                "float3",
                "double3",
            ):
                cmds.setAttr(plug, value[0], value[1], value[2], type="double3")
            elif isinstance(value, str) or (
                value is None and cmds.getAttr(plug, type=True) == "string"
            ):
                cmds.setAttr(plug, value or "", type="string")
            else:
                cmds.setAttr(plug, value)
        finally:
            if locked and force:
                cmds.setAttr(plug, lock=True)

    @staticmethod
    def attr_short_name(long_name: str, node: str = "") -> str:
        """Return the short attribute name for a long attribute name.

        Resolution order:

        1. ``cmds.attributeQuery(shortName=True)`` if Maya is running and
           *node* is provided.
        2. Hardcoded overrides for names that break the camelCase pattern.
        3. Algorithmic: first char + every subsequent uppercase letter,
           lowercased (e.g. ``"translateX"`` → ``"tx"``).

        Parameters:
            long_name: Long attribute name (e.g. ``"translateX"``).
            node: Optional node name for the ``attributeQuery`` path.

        Returns:
            Short name string (e.g. ``"tx"``).
        """
        if node:
            try:
                short = cmds.attributeQuery(long_name, node=node, shortName=True)
                if short:
                    return short
            except Exception:
                pass
        override = Attributes._ATTR_SHORT_OVERRIDES.get(long_name)
        if override is not None:
            return override
        if not long_name:
            return long_name
        short = long_name[0] + "".join(c for c in long_name[1:] if c.isupper())
        return short.lower()

    @classmethod
    def abbreviate_attrs(cls, attrs: List[str]) -> str:
        """Return a compact summary string for a list of attribute names.

        Each attribute is abbreviated via :meth:`attr_short_name`.
        Results are sorted alphabetically.

        Parameters:
            attrs: List of long attribute names.

        Returns:
            Space-separated abbreviated string.
        """
        abbrevs = sorted({cls.attr_short_name(a) for a in attrs})
        return " ".join(abbrevs)

    # ======================================================================
    # YAML preset system
    # ======================================================================

    @classmethod
    def _load_templates(cls) -> Dict[str, Preset]:
        """Discover and parse YAML template files from the ``templates/`` directory."""
        try:
            import yaml
        except ImportError:
            return {}

        templates_dir = Path(__file__).parent / "templates"
        if not templates_dir.exists():
            return {}

        presets: Dict[str, Preset] = {}
        for path in sorted(templates_dir.glob("*.yaml")):
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
            except Exception as exc:
                print(f"[{cls.__name__}] Skipping {path.name}: {exc}")
                continue

            if not isinstance(data, dict):
                # Empty/comment-only (yaml -> None) or top-level-list YAML:
                # skip so the ``data.get("attributes", ...)`` below can't
                # raise AttributeError and break module import.
                continue

            attrs = []
            for entry in data.get("attributes", []):
                attrs.append(
                    AttributeTemplate(
                        long_name=entry["long_name"],
                        attribute_type=entry.get("type", "float"),
                        keyable=entry.get("keyable", True),
                        min_value=entry.get("min"),
                        max_value=entry.get("max"),
                        default_value=entry.get("default"),
                        enum_names=entry.get("enum_names"),
                        used_as_color=bool(entry.get("used_as_color", False)),
                    )
                )
            presets[path.stem] = Preset(
                description=data.get("description", ""),
                templates=attrs,
            )
        return presets

    @classmethod
    def apply_preset(cls, name: str, objects) -> List[str]:
        """Look up a named preset and create its attributes on *objects*.

        Parameters:
            name: Key in ``PRESETS``.
            objects: Maya objects to receive the attributes.

        Returns:
            List of ``"node.attr"`` strings for every attribute created.

        Raises:
            KeyError: If *name* is not found in ``PRESETS``.
        """
        if name not in cls.PRESETS:
            available = ", ".join(sorted(cls.PRESETS)) or "(none)"
            raise KeyError(
                f"Preset '{name}' not found. Available: {available}. "
                f"Ensure templates/{name}.yaml exists."
            )
        preset = cls.PRESETS[name]
        added: List[str] = []
        for template in preset.templates:
            added.extend(cls.create_attributes(objects, template))
        return added

    @classmethod
    def remove_preset(cls, name: str, objects) -> None:
        """Remove a preset's attributes from *objects*.

        Disconnects any incoming anim-curve connections before deletion.
        Domain-specific cleanup (e.g. condition nodes for render-opacity)
        is the caller's responsibility.

        Raises:
            KeyError: If *name* is not found in ``PRESETS``.
        """
        if name not in cls.PRESETS:
            available = ", ".join(sorted(cls.PRESETS)) or "(none)"
            raise KeyError(
                f"Preset '{name}' not found. Available: {available}. "
                f"Ensure templates/{name}.yaml exists."
            )
        preset = cls.PRESETS[name]
        for template in preset.templates:
            attr_name = template.long_name
            for obj in cmds.ls(objects) or []:
                if not cmds.attributeQuery(attr_name, node=str(obj), exists=True):
                    continue
                curves = (
                    cmds.listConnections(f"{obj}.{attr_name}", type="animCurve") or []
                )
                if curves:
                    cmds.delete(curves)
                cmds.deleteAttr(f"{obj}.{attr_name}")

    @classmethod
    def create_attributes(cls, objects, template: AttributeTemplate) -> List[str]:
        """Apply an ``AttributeTemplate`` to a list of objects."""
        added: List[str] = []
        for obj in cmds.ls(objects) or []:
            if cls.ensure_attribute(obj, template):
                added.append(f"{obj}.{template.long_name}")
        return added

    #: Numeric compounds ``addAttr`` builds as a parent whose children must be
    #: added separately: ``(child attribute type, child count)``.
    _COMPOUND_TYPES = {
        "float2": ("float", 2),
        "float3": ("float", 3),
        "double2": ("double", 2),
        "double3": ("double", 3),
        "long2": ("long", 2),
        "long3": ("long", 3),
        "short2": ("short", 2),
        "short3": ("short", 3),
    }

    @classmethod
    def _ensure_compound(cls, obj, template: AttributeTemplate) -> bool:
        """Create a numeric compound (``float3`` …) with its children and default.

        ``addAttr -at float3`` creates only the PARENT; the children are added
        with ``-parent``, and a list default can only be applied afterwards
        with a typed ``setAttr`` (``defaultValue`` takes one float). Color
        compounds (``used_as_color``) get ``R``/``G``/``B`` children and a
        swatch in the Attribute Editor; others get ``X``/``Y``/``Z``.
        """
        child_type, count = cls._COMPOUND_TYPES[template.attribute_type]
        suffixes = ("R", "G", "B") if template.used_as_color else ("X", "Y", "Z", "W")
        parent = template.long_name
        node = str(obj)
        try:
            cmds.addAttr(
                node,
                longName=parent,
                attributeType=template.attribute_type,
                usedAsColor=bool(template.used_as_color),
                keyable=template.keyable,
            )
            for suffix in suffixes[:count]:
                child_kwargs = {
                    "longName": f"{parent}{suffix}",
                    "attributeType": child_type,
                    "parent": parent,
                    "keyable": template.keyable,
                }
                if template.min_value is not None:
                    child_kwargs["minValue"] = template.min_value
                if template.max_value is not None:
                    child_kwargs["maxValue"] = template.max_value
                cmds.addAttr(node, **child_kwargs)
            plug = f"{node}.{parent}"
            if not template.keyable:
                for suffix in suffixes[:count]:
                    cmds.setAttr(f"{plug}{suffix}", channelBox=True)
            default = template.default_value
            if isinstance(default, (list, tuple)) and len(default) == count:
                cmds.setAttr(
                    plug, *[float(v) for v in default], type=template.attribute_type
                )
            elif default is not None:
                cmds.setAttr(
                    plug, *([float(default)] * count), type=template.attribute_type
                )
            return True
        except Exception as e:
            print(f"[{cls.__name__}] Failed to add attribute {parent} to {obj}: {e}")
            return False

    @classmethod
    def ensure_attribute(cls, obj, template: AttributeTemplate) -> bool:
        """Create an attribute on *obj* from *template* if it doesn't already exist."""
        if cmds.attributeQuery(template.long_name, node=str(obj), exists=True):
            return True

        if template.attribute_type in cls._COMPOUND_TYPES:
            return cls._ensure_compound(obj, template)

        kwargs: dict = {
            "longName": template.long_name,
            "keyable": template.keyable,
        }

        if template.attribute_type in cls._DATA_TYPES:
            kwargs["dataType"] = template.attribute_type
        elif template.attribute_type == "enum":
            kwargs["attributeType"] = "enum"
            if template.enum_names:
                kwargs["enumName"] = ":".join(template.enum_names)
        else:
            kwargs["attributeType"] = template.attribute_type

        if template.min_value is not None:
            kwargs["minValue"] = template.min_value
        if template.max_value is not None:
            kwargs["maxValue"] = template.max_value
        # Maya's addAttr rejects ``defaultValue`` on data-type attrs (string,
        # matrix, *Array …) — passing it makes addAttr raise, so the whole
        # attribute is silently never created. Pass defaultValue only for
        # numeric/enum attrs; data-type defaults are applied via a typed
        # setAttr after creation (below).
        is_data_type = template.attribute_type in cls._DATA_TYPES
        if template.default_value is not None and not is_data_type:
            kwargs["defaultValue"] = template.default_value

        try:
            cmds.addAttr(str(obj), **kwargs)
            plug = f"{obj}.{template.long_name}"

            if template.keyable:
                cmds.setAttr(plug, keyable=True)
            else:
                cmds.setAttr(plug, channelBox=True)

            if template.default_value is not None:
                if is_data_type:
                    # Data-type attrs need a typed setAttr; reuse the class's
                    # own type-aware setter (handles string/array/matrix)
                    # instead of the bare numeric setAttr, which errors.
                    # Pass the DECLARED type — inferring from the default's
                    # shape mis-routes e.g. a 3-element doubleArray default
                    # into the double3 compound branch.
                    cls._set_value(
                        str(obj),
                        template.long_name,
                        template.default_value,
                        attr_type=template.attribute_type,
                    )
                else:
                    cmds.setAttr(plug, template.default_value)

            return True
        except Exception as e:
            print(
                f"[{cls.__name__}] Failed to add attribute "
                f"{template.long_name} to {obj}: {e}"
            )
            return False

    # ======================================================================
    # Query / Get
    # ======================================================================

    @staticmethod
    def get_attributes(
        node, inc=None, exc=None, exc_defaults=False, quiet=True, **kwargs
    ) -> dict:
        """Retrieve a node's attributes and their current values.

        Parameters:
            node: The target node (str or node object).
            inc (list, optional): Attribute names to include.
            exc (list, optional): Attribute names to exclude (takes priority).
            exc_defaults (bool): If True, exclude attributes still at their default value.
            quiet (bool): Suppress errors during attribute processing.
            **kwargs: Forwarded to ``cmds.listAttr``.

        Returns:
            dict: ``{attr_name: value, ...}``
        """
        # Copy caller-supplied lists so the exc_defaults accumulation below
        # (``exc.append``) never mutates a list owned by the caller. A lone
        # string is wrapped, not ``list()``-ed, so "opacity" stays one pattern
        # instead of char-splitting into ['o','p','a',...].
        inc = [inc] if isinstance(inc, str) else (list(inc) if inc else [])
        exc = [exc] if isinstance(exc, str) else (list(exc) if exc else [])

        list_attr_kwargs = {
            "read": True,
            "hasData": True,
            "settable": True,
            "scalarAndArray": True,
            "multi": True,
        }
        list_attr_kwargs.update(kwargs)

        node = str(node)
        all_attr_names = cmds.listAttr(node, **list_attr_kwargs) or []
        if exc_defaults:
            for attr_name in all_attr_names:
                try:
                    defaults = (
                        cmds.attributeQuery(attr_name, node=str(node), listDefault=True)
                        or []
                    )
                    if defaults:
                        default_value = defaults[0]
                        current_value = cmds.getAttr(f"{node}.{attr_name}")
                        if current_value == default_value or (
                            isinstance(current_value, float)
                            and abs(current_value - default_value) < 1e-6
                        ):
                            exc.append(attr_name)
                except Exception:
                    continue

        filtered_attr_names = ptk.filter_list(
            cmds.listAttr(node, **list_attr_kwargs) or [], inc, exc
        )

        result: dict = {}
        for attr_name in filtered_attr_names:
            try:
                result[attr_name] = cmds.getAttr(f"{node}.{attr_name}")
            except Exception as e:
                if not quiet:
                    print(f"Error processing attribute '{attr_name}' on '{node}': {e}")

        return result

    @classmethod
    def get_type(cls, value) -> str:
        """Determine the Maya attribute type string for a given Python value.

        Parameters:
            value: A Python value (bool, int, float, str, list, tuple …).

        Returns:
            str: The corresponding Maya attribute type name (e.g. ``'bool'``,
            ``'double3'``, ``'stringArray'``, ``'matrix'``).

        Raises:
            TypeError: If the value type is unsupported.
        """
        if isinstance(value, bool):
            return "bool"
        elif isinstance(value, int):
            return "long"
        elif isinstance(value, float):
            return "double"
        elif isinstance(value, str):
            return "string"
        elif isinstance(value, (list, tuple, set)):
            seq = list(value)  # normalize sets (unindexable) to a list
            if not seq:
                return "compound"  # empty sequence — no element to introspect
            element_type = cls.get_type(seq[0])
            length = len(seq)
            if element_type in ("double", "float", "long", "short"):
                if length == 2:
                    return f"{element_type}2"
                elif length == 3:
                    return f"{element_type}3"
                # Maya's only integer array data-type is Int32Array (note the
                # capital-I casing exception vs doubleArray); there is no
                # longArray/shortArray. Map integer elements to Int32Array and
                # real elements to doubleArray so
                # the returned name is always a valid ``_DATA_TYPES`` member.
                elif element_type in ("long", "short"):
                    return "Int32Array"
                else:
                    return "doubleArray"
            elif element_type == "string":
                return "stringArray"
            elif element_type == "vector":
                return "vectorArray"
            elif element_type == "point":
                return "pointArray"
            else:
                return "compound"
        return "compound"

    @staticmethod
    def get_selected_channels() -> List[str]:
        """Get attributes selected in the channel box.

        With none selected there -- Maya empties the box while it is tabbed
        away -- the selection of a panel standing in for it (tentacle's
        Channels panel, through ``Channels.link_channel_box``) counts instead;
        see :meth:`ChannelBox.add_stand_in`.

        Returns:
            list[str]: e.g. ``['tx', 'ry', 'sz']``
        """
        from mayatk.ui_utils.channel_box import ChannelBox

        return (
            ChannelBox.get_selected_attrs(sections="main")
            or ChannelBox.stand_in_selection()
        )

    @staticmethod
    def get_channel_box_values(
        objects,
        *args,
        include_locked=False,
        include_nonkeyable=False,
        include_object_name=False,
        as_group=False,
    ) -> dict:
        """Retrieve current channel-box attribute values for *objects*.

        Parameters:
            objects: Objects to query.
            *args (str): Specific attributes to query; defaults to the
                channel-box selection.
            include_locked (bool): Include locked attributes.
            include_nonkeyable (bool): Include non-keyable attributes.
            include_object_name (bool): Prefix keys with object name.
            as_group (bool): If True, return a flat dict (later objects
                overwrite earlier); otherwise nested per-object dicts.

        Returns:
            dict: Per-object or flat attribute→value mapping.
        """
        channel_box = mel.eval("$tmp = $gChannelBoxName")
        attributes_dict: dict = {}

        for obj in cmds.ls(objects) or []:
            if args:
                attrs = list(args)
            else:
                attrs = cmds.channelBox(channel_box, query=True, sma=True) or []

            if include_locked:
                attrs += cmds.listAttr(str(obj), locked=True) or []
            if include_nonkeyable:
                attrs += cmds.listAttr(str(obj), keyable=False) or []

            if as_group:
                for attr in attrs:
                    attr_name = f"{obj}.{attr}" if include_object_name else attr
                    attributes_dict[attr_name] = cmds.getAttr(f"{obj}.{attr}")
            else:
                obj_attrs = {}
                for attr in attrs:
                    obj_attrs[attr] = cmds.getAttr(f"{obj}.{attr}")
                if obj_attrs:
                    attributes_dict[obj] = obj_attrs

        return attributes_dict

    # ======================================================================
    # Set / Create
    # ======================================================================

    @classmethod
    def set_attributes(
        cls,
        node,
        create: bool = False,
        quiet: bool = False,
        keyable: bool = False,
        lock: bool = False,
        **attributes,
    ) -> None:
        """Set values on existing node attributes.

        Parameters:
            node (str): Target node.
            create (bool): If True, create missing attributes via
                :meth:`create_or_set`.
            quiet (bool): Suppress warnings on failure.
            keyable (bool): Make attribute keyable.
            lock (bool): Lock the attribute after setting.
            **attributes: ``attr_name=value`` pairs.
        """
        node = str(node)

        for attr, value in attributes.items():
            # Existence check up front — replaces the original
            # ``except pm.MayaAttributeError`` branch without swallowing
            # unrelated RuntimeErrors raised by setAttr.
            if not cls.has_attr(node, attr):
                if create:
                    cls.create_or_set(node, keyable=keyable, **{attr: value})
                elif not quiet:
                    cmds.warning(f"Attribute '{attr}' does not exist on '{node}'.")
                continue
            try:
                if cmds.getAttr(f"{node}.{attr}", lock=True):
                    cmds.warning(f"The attribute '{node}.{attr}' is locked.")
                    continue
                cmds.setAttr(f"{node}.{attr}", value, keyable=keyable, lock=lock)
            except Exception as e:
                if not quiet:
                    cmds.warning(f"Failed to set '{attr}' on '{node}': {e}")

    @classmethod
    def create_or_set(cls, node, keyable=True, **attributes) -> None:
        """Set attribute values, creating them first if they don't exist.

        Handles compound (double3, float2 …) and data-type attributes
        (string, stringArray, matrix …) automatically.

        Parameters:
            node (str): Target node.
            keyable (bool): Make new attributes keyable.
            **attributes: ``attr_name=value`` pairs.
        """
        node = str(node)

        for attr, value in attributes.items():
            if not cmds.attributeQuery(attr, node=node, exists=True):
                cls._create_attr(node, attr, value, keyable)
            cls._set_value(node, attr, value)

    @classmethod
    def _create_attr(cls, node, attr_name, value, keyable):
        """Create an attribute structure on *node* without setting its value."""
        attr_type = cls.get_type(value)

        if attr_type.endswith("3") or attr_type.endswith("2"):
            cmds.addAttr(
                node,
                longName=attr_name,
                numberOfChildren=len(value),
                attributeType="compound",
            )
            suffixes = ["X", "Y", "Z"] if attr_type.endswith("3") else ["X", "Y"]
            child_type = attr_type[:-1]
            for i in range(len(value)):
                cmds.addAttr(
                    node,
                    longName=f"{attr_name}{suffixes[i]}",
                    attributeType=child_type,
                    parent=attr_name,
                )
        elif attr_type in cls._DATA_TYPES:
            cmds.addAttr(node, longName=attr_name, keyable=keyable, dataType=attr_type)
        else:
            cmds.addAttr(
                node,
                longName=attr_name,
                defaultValue=value,
                keyable=keyable,
                attributeType=attr_type,
            )

    @classmethod
    def _set_value(cls, node, attr_name, value, attr_type=None):
        """Set an attribute value, handling compound children automatically.

        ``attr_type`` overrides value-shape inference. Pass it when the
        DECLARED type is known (e.g. a template's ``doubleArray`` whose
        2/3-element default would otherwise be mis-inferred as a
        ``double2``/``double3`` compound, or a ``matrix`` default whose 16
        floats would be mis-inferred as ``doubleArray``).
        """
        if attr_type is None:
            attr_type = cls.get_type(value)

        if attr_type.endswith("3") or attr_type.endswith("2"):
            suffixes = ["X", "Y", "Z"] if attr_type.endswith("3") else ["X", "Y"]
            for i, comp in enumerate(value):
                cmds.setAttr(f"{node}.{attr_name}{suffixes[i]}", comp)
        elif attr_type in cls._DATA_TYPES:
            # Data-type attrs (string, stringArray, matrix …) require an
            # explicit ``type=`` on setAttr — Maya errors without it. Branch
            # on the data type exactly as ``_create_attr`` does.
            plug = f"{node}.{attr_name}"
            if attr_type == "stringArray":
                # stringArray takes a leading element count, then each string.
                cmds.setAttr(plug, len(value), *value, type=attr_type)
            elif attr_type in (
                "doubleArray",
                "Int32Array",
                "vectorArray",
                "pointArray",
            ):
                # Numeric arrays take the flat value LIST directly — Maya's
                # cmds.setAttr wants no count prefix and no unpacking here
                # (either raises "Too much data was provided"). This differs
                # from stringArray above; grouping them together silently
                # corrupted every numeric-array write.
                cmds.setAttr(plug, value, type=attr_type)
            elif attr_type == "matrix":
                cmds.setAttr(plug, *value, type=attr_type)
            else:  # string / mesh / lattice / nurbsCurve / nurbsSurface
                cmds.setAttr(plug, value, type=attr_type)
        else:  # numeric / bool scalars
            cmds.setAttr(f"{node}.{attr_name}", value)

    @staticmethod
    def create_switch(
        node,
        attr_name: str,
        weighted: bool = False,
        min_value: float = 0.0,
        max_value: float = 1.0,
    ) -> str:
        """Create a bool or float (weighted) switch attribute if it doesn't exist.

        Parameters:
            node: Node to add the attribute to (str or node object).
            attr_name (str): Attribute name.
            weighted (bool): Float 0–1 if True, bool if False.
            min_value (float): Min for weighted attribute.
            max_value (float): Max for weighted attribute.

        Returns:
            str: The plug string ``"node.attr_name"``.
        """
        node = str(node)
        if cmds.attributeQuery(attr_name, node=node, exists=True):
            return f"{node}.{attr_name}"

        if weighted:
            cmds.addAttr(
                node,
                ln=attr_name,
                at="double",
                min=min_value,
                max=max_value,
                k=True,
                dv=0,
            )
        else:
            cmds.addAttr(node, ln=attr_name, at="bool", k=True, dv=0)
        return f"{node}.{attr_name}"

    # ======================================================================
    # Connect
    # ======================================================================

    @staticmethod
    def connect(attr: str, place: str, file: str) -> None:
        """Connect a same-named attribute between two nodes.

        Parameters:
            attr: Attribute name shared by both nodes.
            place: Source (placement) node name.
            file: Destination (file) node name.
        """
        cmds.connectAttr(f"{place}.{attr}", f"{file}.{attr}", force=True)

    @staticmethod
    def connect_multi(*args, force=True) -> None:
        """Connect multiple attribute pairs at once.

        Parameters:
            *args: Two-element tuples ``(src_attr, dst_attr)``.
            force (bool): Force connection.

        Example:
            connect_multi(
                ("node1.outColor", "node2.aiSurfaceShader"),
                ("node1.outColor", "node3.baseColor"),
            )
        """
        for frm, to in args:
            try:
                cmds.connectAttr(str(frm), str(to), force=force)
            except Exception as error:
                print(f"# Error: {__file__} {error} #")

    # ======================================================================
    # Trace / Upstream
    # ======================================================================

    @staticmethod
    def _classify_source(
        node,
        node_type,
        NodeUtils,
        is_constraint: Optional[bool] = None,
        is_driven: Optional[bool] = None,
    ):
        """Classify a source node into a semantic driver type.

        *is_constraint* / *is_driven* are the two facts that cost a query per
        node; a caller that batched them over a whole set passes them in.

        Returns:
            ``(node, type_str)`` or ``None`` if unrecognized.
        """
        if is_constraint is None:
            is_constraint = NodeUtils.is_constraint(node)
        if is_constraint:
            return node, "constraint"
        if node_type == "expression":
            return node, "expression"
        if node_type.startswith("animCurve"):
            if is_driven is None:
                is_driven = NodeUtils.is_driven_key_curve(node)
            return node, "driven_key" if is_driven else "keyframe"
        if node_type == "ikEffector":
            return node, "ik"
        if node_type in ("motionPath", "ikHandle"):
            return node, "motion_path" if node_type == "motionPath" else "ik"
        return None

    #: Node types a driver trace walks THROUGH: blends, unit conversions and
    #: math utilities that pass a value along without being its source.
    PASSTHROUGH_TYPES: Set[str] = {
        "pairBlend",
        "blendWeighted",
        "blendColors",
        "blendTwoAttr",
        "unitConversion",
        "unitToTimeConversion",
        "timeToUnitConversion",
        "reverse",
        "multiplyDivide",
        "plusMinusAverage",
        "addDoubleLinear",
        "multDoubleLinear",
        "condition",
        "remapValue",
        "clamp",
        "setRange",
        "animBlendNodeAdditive",
        "animBlendNodeAdditiveDA",
        "animBlendNodeAdditiveRotation",
        "animBlendNodeAdditiveScale",
        "animBlendNodeAdditiveDL",
        "animBlendNodeBase",
    }

    @classmethod
    def classify_driver(
        cls,
        node: str,
        node_type: Optional[str] = None,
        passthrough_types: Optional[Set[str]] = None,
        *,
        is_constraint: Optional[bool] = None,
        is_driven: Optional[bool] = None,
        visited: Optional[set] = None,
    ) -> Tuple[Optional[str], Optional[str]]:
        """``(driver_node, driver_type)`` for a source NODE.

        The node-level half of :meth:`trace_upstream` -- the one driver
        taxonomy in the package. A passthrough node is walked to the first
        real driver behind it; anything else is classified as
        ``"constraint"``, ``"expression"``, ``"driven_key"``, ``"keyframe"``,
        ``"ik"`` or ``"motion_path"``, or reported under its raw ``nodeType``
        so a network the taxonomy does not name still names a driver.

        Parameters:
            node: The source node.
            node_type: Its ``nodeType``, when the caller already has it
                (``ls -showType`` over a batch); queried otherwise.
            passthrough_types: Types to walk through; :attr:`PASSTHROUGH_TYPES`
                when None.
            is_constraint: Whether *node* derives from ``constraint``, when
                the caller batched it (``ls -type constraint``); queried
                otherwise.
            is_driven: For an animCurve, whether its ``.input`` is wired (a
                set-driven key), when the caller batched it; queried otherwise.
            visited: Cycle guard shared with :meth:`trace_upstream`.

        Returns:
            ``(driver_node, driver_type)``; ``(None, None)`` only when a
            passthrough network leads nowhere.
        """
        from mayatk.node_utils._node_utils import NodeUtils

        if passthrough_types is None:
            passthrough_types = cls.PASSTHROUGH_TYPES
        if node_type is None:
            node_type = cmds.nodeType(node)
        if node_type in passthrough_types:
            return cls._trace_through_passthrough(
                node, passthrough_types, set() if visited is None else visited
            )
        classified = cls._classify_source(
            node, node_type, NodeUtils, is_constraint=is_constraint, is_driven=is_driven
        )
        return classified if classified else (node, node_type)

    @classmethod
    def trace_upstream(
        cls,
        plug: str,
        passthrough_types: Optional[set] = None,
        visited: Optional[set] = None,
    ) -> Tuple[Optional[str], Optional[str]]:
        """Trace upstream through passthrough nodes to find the true driver.

        Recursively walks through intermediate utility nodes (pairBlend,
        unitConversion, multiplyDivide, etc.) to find the actual source.

        Parameters:
            plug: Destination plug, e.g. ``"pCube1.translateX"``.
            passthrough_types: Node types to trace through;
                :attr:`PASSTHROUGH_TYPES` if ``None``.
            visited: Internal cycle-detection set.

        Returns:
            ``(source_node, source_type)`` where *source_type* is one of
            ``"constraint"``, ``"expression"``, ``"driven_key"``,
            ``"keyframe"``, ``"ik"``, ``"motion_path"``, or the raw
            ``nodeType`` string.  ``(None, None)`` if nothing found.
        """
        if visited is None:
            visited = set()

        if plug in visited:
            return None, None
        visited.add(plug)

        sources = cmds.listConnections(plug, source=True, destination=False) or []
        if not sources:
            return None, None
        return cls.classify_driver(
            sources[0], passthrough_types=passthrough_types, visited=visited
        )

    @classmethod
    def upstream_anim_curves(
        cls,
        plug: str,
        passthrough_types: Optional[Set[str]] = None,
        plug_precise: bool = True,
        depth: Optional[int] = None,
    ) -> List[str]:
        """Return the animCurves feeding *plug*, walking its dependencies upstream.

        The one upstream-curve walk in the package -- ``BakeSessionStore``'s
        stash pass, SmartBake's constant-channel test and the matrix auto-range
        all route through it. A node is crossed by Maya's own attribute-affects
        relationships (``MFnDependencyNode.getAffectingAttributes``), never by
        every connection it holds: an animation layer lists each member's
        attributes as inputs it computes nothing from, so a walk over them
        returned the curves of every other node keyed on the layer. A compound
        connection (``translate -> translate``) gives each child its own source;
        a DAG parent's motion is no connection and is not followed.

        Parameters:
            plug: Plug to trace back from, read through its own input and what
                its node computes it from (``curveInfo.arcLength``: the curve),
                in either mode; a node is read through each connected input.
            passthrough_types: Only these node types are traversed; anything
                else terminates that branch. ``None`` traverses every type --
                required for matrix networks, whose ``multMatrix`` /
                ``decomposeMatrix`` nodes appear in no passthrough set.
            plug_precise: Cross a node by what feeds the one output reached: a
                layered key gives its attribute's base and layer curves (and a
                keyed layer weight), nothing of the attributes beside it.
                ``False`` crosses it by every input it computes from or relays,
                which conflates the attributes on a shared node: a control whose
                keyless display switch sits beside a keyed transform then reads
                as animated.
            depth: Recursion bound; ``None`` is unbounded.

        Returns:
            animCurve node names in discovery order, without duplicates.
        """
        affecting: Dict[Tuple[str, str], List[str]] = {}  # (type, attr) -> closure
        selection = om.MSelectionList()
        selection.add(plug)
        if "." in plug:  # the one attribute asked for, in either mode
            starts = cls._feeding(selection.getPlug(0), affecting)
        else:
            connected = om.MFnDependencyNode(
                selection.getDependNode(0)
            ).getConnections()
            starts = [
                s
                for d in connected
                if d.isDestination
                for s in d.connectedTo(True, False)
            ]

        found: List[str] = []
        visited: Set[Any] = set()
        frontier = [(src, 0) for src in starts]
        while frontier:
            src, level = frontier.pop()
            obj = src.node()
            fn = om.MFnDependencyNode(obj)
            node_key = (
                om.MFnDagNode(obj).fullPathName()
                if obj.hasFn(om.MFn.kDagNode)
                else fn.name()
            )
            key = (
                (node_key, src.partialName(useFullAttributePath=True))
                if plug_precise
                else node_key
            )
            if key in visited or (depth is not None and level > depth):
                continue
            visited.add(key)

            if obj.hasFn(om.MFn.kAnimCurve):
                if fn.name() not in found:
                    found.append(fn.name())
                continue
            if passthrough_types is not None and fn.typeName not in passthrough_types:
                continue
            if plug_precise:
                inputs = cls._feeding(src, affecting)
            else:
                inputs = [
                    s
                    for d in fn.getConnections()
                    if d.isDestination and (d.isSource or cls._computes_from(fn, d))
                    for s in d.connectedTo(True, False)
                ]
            frontier.extend((s, level + 1) for s in inputs)
        return found

    @classmethod
    def _feeding(
        cls, plug: "om.MPlug", cache: Dict[Tuple[str, str], List[str]]
    ) -> List["om.MPlug"]:
        """The source plugs *plug*'s value comes from: its own input (a plug
        that relays one), and the inputs of each attribute its node computes
        it from."""
        obj = plug.node()
        fn = om.MFnDependencyNode(obj)
        sources = cls._plug_sources(plug)
        for name in cls._affecting_closure(fn, plug.attribute(), cache):
            if not fn.hasAttribute(name):  # cached off a node of the same type
                continue
            for dst in cls._attribute_plugs(obj, fn.attribute(name)):
                sources.extend(cls._plug_sources(dst))
        return sources

    @staticmethod
    def _plug_sources(plug: "om.MPlug") -> List["om.MPlug"]:
        """The source plugs feeding *plug*: its own connection; else a connected
        compound or array above it, taken down to the matching part of its
        source (``translate -> translate`` feeds ``translateX`` from the
        source's ``translateX`` alone); else its connected parts below it."""
        direct = plug.connectedTo(True, False)
        if direct:
            return list(direct)
        path, part = [], plug
        while part.isChild or part.isElement:
            if part.isChild:
                whole = part.parent()
                step = next(
                    (True, i)
                    for i in range(whole.numChildren())
                    if whole.child(i).attribute() == part.attribute()
                )
            else:
                whole, step = part.array(), (False, part.logicalIndex())
            path.append(step)
            above = whole.connectedTo(True, False)
            if above:
                source = above[0]
                try:
                    for is_child, index in reversed(path):
                        source = (
                            source.child(index)
                            if is_child
                            else source.elementByLogicalIndex(index)
                        )
                except RuntimeError:  # shapes that do not match: the whole source
                    source = above[0]
                return [source]
            part = whole
        if plug.isArray:
            parts = [
                plug.connectionByPhysicalIndex(i)
                for i in range(plug.numConnectedElements())
            ]
        elif plug.isCompound:
            parts = [plug.child(i) for i in range(plug.numChildren())]
        else:
            parts = []
        return [source for p in parts for source in Attributes._plug_sources(p)]

    #: A transform's world matrices follow its ``matrix``, which Maya's
    #: attribute-affects never states (it names ``offsetParentMatrix`` alone).
    _UNSTATED_AFFECTS: Dict[str, Tuple[str, ...]] = {
        "worldMatrix": ("matrix",),
        "worldInverseMatrix": ("matrix",),
    }

    @classmethod
    def _affecting_closure(
        cls,
        fn: "om.MFnDependencyNode",
        attr: "om.MObject",
        cache: Dict[Tuple[str, str], List[str]],
    ) -> List[str]:
        """Names of the attributes on *fn*'s node that affect *attr*, directly or
        through one another (a skinCluster's ``matrix`` reaches its output
        geometry), plus :attr:`_UNSTATED_AFFECTS`; *attr* itself excluded,
        cached per node type."""
        name = om.MFnAttribute(attr).name
        key = (fn.typeName, name)
        if key not in cache:
            unstated = [
                n for n in cls._UNSTATED_AFFECTS.get(name, ()) if fn.hasAttribute(n)
            ]
            seen, stack = {name, *unstated}, [attr, *map(fn.attribute, unstated)]
            while stack:
                try:
                    more = fn.getAffectingAttributes(stack.pop())
                except RuntimeError:  # an attribute Maya states no affects for
                    more = []
                for other in more:
                    other_name = om.MFnAttribute(other).name
                    if other_name not in seen:
                        seen.add(other_name)
                        stack.append(other)
            cache[key] = sorted(seen - {name})
        return cache[key]

    @staticmethod
    def _attribute_plugs(obj: "om.MObject", attr: "om.MObject") -> List["om.MPlug"]:
        """*attr*'s plugs on *obj*: one per connected element of each array it
        sits in (``input[0].inputGeometry``), else its one plug."""
        chain = [attr]
        while not om.MFnAttribute(chain[0]).parent.isNull():
            chain.insert(0, om.MFnAttribute(chain[0]).parent)
        plugs = [om.MPlug(obj, chain[0])]
        for i, part in enumerate(chain):
            if i:
                plugs = [p.child(part) for p in plugs]
            if om.MFnAttribute(part).array:
                plugs = [
                    p.connectionByPhysicalIndex(k)
                    for p in plugs
                    for k in range(p.numConnectedElements())
                ]
        return plugs

    @staticmethod
    def _computes_from(fn: "om.MFnDependencyNode", plug: "om.MPlug") -> bool:
        """Whether *fn*'s node computes anything from *plug*'s attribute (or a
        compound holding it): an animation layer's member list feeds nothing."""
        attr = plug.attribute()
        while not attr.isNull():
            try:
                if len(fn.getAffectedAttributes(attr)):
                    return True
            except RuntimeError:
                pass
            attr = om.MFnAttribute(attr).parent
        return False

    #: A ``pairBlend`` weight this close to 0 or 1 selects one input outright.
    _PAIR_BLEND_TOLERANCE = 1e-6
    #: A ``pairBlend``'s per-channel-group modes: 0 blends by the weight, 1 / 2
    #: pin the group to that input whatever the weight. Maya pins a constrained
    #: channel with no key of its own to the constraint ("Input 2 Only", 2).
    _PAIR_BLEND_MODES = (
        "translateXMode",
        "translateYMode",
        "translateZMode",
        "rotateMode",
    )

    @classmethod
    def _pair_blend_side(cls, node: str) -> Optional[str]:
        """Which input a ``pairBlend``'s output IS: ``"1"`` (the channel's own
        curve) or ``"2"`` (the constraint) when every channel group resolves to
        that one input, and None when they do not agree -- or when a group that
        blends has a weight strictly between 0 and 1, or one that can change.

        A group's input is its mode when the mode pins one (Maya pins every
        constrained channel with no key of its own to the constraint, so an
        object keyed on tx only still follows its constraint on the other five
        at a weight of 0), else the weight's: 0 -> input 1, 1 -> input 2.

        "Can change" is judged by the wiring, not by sampling, and leans to
        None: a weight read off anything but an undriven DAG attribute (Maya's
        own ``blendParent1``, unkeyed) may vary, and a None bakes. Baking a
        channel that did not need it costs keys; skipping one that did loses the
        motion, which is how a keyed-and-constrained object went unbaked.
        """
        modes = [int(cmds.getAttr(f"{node}.{attr}")) for attr in cls._PAIR_BLEND_MODES]
        sides = {str(mode) for mode in modes if mode in (1, 2)}
        if 0 in modes:
            sides.add(cls._pair_blend_weight_side(node))
        return sides.pop() if len(sides) == 1 and None not in sides else None

    @classmethod
    def _pair_blend_weight_side(cls, node: str) -> Optional[str]:
        """The input a ``pairBlend``'s WEIGHT selects: ``"1"`` at a static 0,
        ``"2"`` at a static 1, None strictly between or when it may vary."""
        weight = f"{node}.weight"
        for source in (
            cmds.listConnections(weight, source=True, destination=False, plugs=True)
            or []
        ):
            if not cmds.objectType(source.split(".")[0], isAType="dagNode"):
                return None  # a curve, an expression, a utility network
            if cmds.listConnections(source, source=True, destination=False):
                return None  # the attribute it reads is itself driven (keyed)
        value = cmds.getAttr(weight)
        if abs(value) <= cls._PAIR_BLEND_TOLERANCE:
            return "1"
        if abs(value - 1.0) <= cls._PAIR_BLEND_TOLERANCE:
            return "2"
        return None

    @classmethod
    def _trace_through_passthrough(
        cls,
        node: str,
        passthrough_types: set,
        visited: set,
    ) -> Tuple[Optional[str], Optional[str]]:
        """Walk upstream from a passthrough *node* to the first real driver.

        Recurses on NODES, not on plugs. The previous form called
        :meth:`trace_upstream` with the upstream node's OUTPUT plug, and
        ``listConnections(<output>, source=True)`` is empty by definition --
        so any chain of two or more passthrough nodes dead-ended at the second
        hop and reported no driver at all. Spline-IK squash/stretch reaches
        ``.scale`` through exactly that shape
        (``blendColors -> multiplyDivide -> curveInfo``).

        A ``pairBlend`` is the one exception to "walk to whatever feeds it": its
        output is reproducible from ONE input only at a static weight of 0 or 1
        (:meth:`_pair_blend_side`), so only that input's side is walked, and any
        other weight names the blend itself as the driver (``"pairBlend"``) --
        its output is a function of both inputs and the weight, which is what a
        caller that bakes has to sample. The first input ``listConnections``
        happened to yield used to answer for all of it: on a keyed-and-
        constrained object, the object's own curve, so it never baked.

        Returns:
            ``(source_node, source_type)``, falling back to the first
            unclassifiable non-passthrough node so a network ending in a type
            the taxonomy doesn't name still reports a driver rather than
            silently dropping the channel. ``(None, None)`` if nothing is
            upstream at all.
        """
        from mayatk.node_utils._node_utils import NodeUtils

        if node in visited:
            return None, None
        visited.add(node)

        if cmds.nodeType(node) == "pairBlend":
            side = cls._pair_blend_side(node)
            if side is None:
                return node, "pairBlend"
            wires = (
                cmds.listConnections(
                    node, source=True, destination=False, plugs=True, connections=True
                )
                or []
            )
            # This side's inputs only: its translate/rotate plugs, compound or
            # per axis. The weight and rotateOrder wires are not a driver.
            names = {
                f"in{kind}{axis}{side}"
                for kind in ("Translate", "Rotate")
                for axis in ("", "X", "Y", "Z")
            }
            input_plugs = [
                wires[i + 1]
                for i in range(0, len(wires), 2)
                if wires[i].rsplit(".", 1)[-1] in names
            ]
        else:
            input_plugs = (
                cmds.listConnections(node, source=True, destination=False, plugs=True)
                or []
            )

        fallback: Optional[Tuple[str, str]] = None
        for inp in input_plugs:
            inp_node = inp.split(".")[0]
            if inp_node in visited:
                continue
            inp_type = cmds.nodeType(inp_node)

            classified = cls._classify_source(inp_node, inp_type, NodeUtils)
            if classified:
                return classified

            if inp_type in passthrough_types:
                result = cls._trace_through_passthrough(
                    inp_node, passthrough_types, visited
                )
                if result[0]:
                    return result
            elif fallback is None:
                fallback = (inp_node, inp_type)

        return fallback if fallback else (None, None)

    # ======================================================================
    # Lock / Unlock
    # ======================================================================

    @staticmethod
    def _resolve_lock_target(obj):
        """Return the effective transform to lock/unlock.

        If *obj* is a locator, returns its first child transform (the
        control underneath).  Returns ``None`` when no valid target exists.
        """
        shapes = cmds.listRelatives(str(obj), shapes=True, fullPath=True) or []
        shape = shapes[0] if shapes else None
        if shape and cmds.nodeType(shape) == "locator":
            children = (
                cmds.listRelatives(
                    str(obj), children=True, type="transform", fullPath=True
                )
                or []
            )
            return children[0] if children else None
        return obj

    @classmethod
    def get_lock_state(cls, objects, unlock: bool = False) -> Dict[str, Dict[str, Any]]:
        """Return lock state for standard transform attributes.

        Parameters:
            objects: Maya transform nodes.
            unlock (bool): If True, unlock the attributes after storing state.

        Returns:
            ``{obj_name: {attr: bool, ...}, ...}`` including per-axis
            (``tx``, ``ty`` …) and group-level (``translate``, ``rotate``,
            ``scale``) summaries.

        The key is the namespaced LEAF name, so two nodes that share one
        collapse into a single entry — pass duplicates one at a time if you
        need to restore each independently (which is what
        :meth:`temporarily_unlock` does).
        """

        if not CoreUtils.as_strings(objects):
            return {}

        objects = (
            cmds.ls(CoreUtils.as_strings(objects), transforms=True, long=True) or []
        )
        attr_groups = {
            "translate": ("tx", "ty", "tz"),
            "rotate": ("rx", "ry", "rz"),
            "scale": ("sx", "sy", "sz"),
        }

        result: Dict[str, Dict[str, Any]] = {}

        seen: Set[str] = set()

        for obj in objects:
            obj = cls._resolve_lock_target(obj)
            if obj is None:
                continue

            # Never visit a target twice. Two inputs can resolve to the SAME
            # node -- ``_resolve_lock_target`` redirects a locator to its first
            # child transform, and that child is normally in the same list --
            # and with ``unlock=True`` the second visit reads the state the
            # first one just cleared, then overwrites the true record. The
            # restore then put back "unlocked", silently dropping the user's
            # locks (measured: freezing a group containing a locator lost the
            # locks on the transform beneath it).
            if obj in seen:
                continue
            seen.add(obj)

            obj_state: Dict[str, Any] = {}

            for group, attrs in attr_groups.items():
                group_vals: list = []
                for attr in attrs:
                    try:
                        locked = cmds.getAttr(f"{obj}.{attr}", lock=True)
                        obj_state[attr] = locked
                        group_vals.append(locked)
                        if unlock and locked:
                            cmds.setAttr(f"{obj}.{attr}", lock=False)
                    except Exception:
                        obj_state[attr] = None
                        group_vals.append(None)

                if all(v is True for v in group_vals):
                    obj_state[group] = True
                elif all(v is False for v in group_vals):
                    obj_state[group] = False
                else:
                    obj_state[group] = None

            # Key by namespaced leaf name (e.g. ``"ns:Foo"``): distinct
            # across references/namespaces while keeping lookups natural
            # for callers that pass plain node names. Symmetric with
            # ``set_lock_state``.
            result[CoreUtils.leaf_name(obj)] = obj_state

        return result

    @classmethod
    def set_lock_state(
        cls,
        objects,
        lock_state: Optional[Dict[str, Dict[str, bool]]] = None,
        translate: Optional[bool] = None,
        rotate: Optional[bool] = None,
        scale: Optional[bool] = None,
        **kwargs,
    ) -> None:
        """Restore lock state from a saved dict, or bulk lock/unlock.

        Parameters:
            objects: Maya transform nodes.
            lock_state: Per-object state dict from :meth:`get_lock_state`.
            translate/rotate/scale (bool|None): Bulk lock/unlock groups.
            **kwargs: Individual attribute locks (e.g. ``tx=True``).
        """

        if not CoreUtils.as_strings(objects):
            return

        objects = (
            cmds.ls(CoreUtils.as_strings(objects), transforms=True, long=True) or []
        )

        for obj in objects:
            obj = cls._resolve_lock_target(obj)
            if obj is None:
                continue

            key = CoreUtils.leaf_name(obj)
            if lock_state and key in lock_state:
                state = lock_state[key]
                for attr in ("tx", "ty", "tz", "rx", "ry", "rz", "sx", "sy", "sz"):
                    lock_val = state.get(attr)
                    if lock_val is not None:
                        try:
                            cmds.setAttr(f"{obj}.{attr}", lock=lock_val)
                        except Exception:
                            pass
                continue

            attr_map = {
                ("tx", "ty", "tz"): translate,
                ("rx", "ry", "rz"): rotate,
                ("sx", "sy", "sz"): scale,
            }
            for attrs, state in attr_map.items():
                if state is None:
                    continue
                for attr in attrs:
                    try:
                        cmds.setAttr(f"{obj}.{attr}", lock=state)
                    except Exception:
                        pass

            for attr, state in kwargs.items():
                if state is None:
                    continue
                try:
                    cmds.setAttr(f"{obj}.{attr}", lock=state)
                except Exception:
                    pass

    @classmethod
    @contextlib.contextmanager
    def pinned(cls, node: str, _logger=None, **attrs):
        """Context manager: set *attrs* on *node* for the block, restore on exit.

        The ``snapshot -> set -> restore`` scope for attribute values (render
        settings pinned for a bake, a file node repointed for an export
        write). Values are written through :meth:`set_plug`; an attribute
        that cannot be read or written — unknown, locked, or driven by a
        connection — is warned about and left untouched (not restored
        either: nothing changed, and the caller must not believe it was).
        Restore is guarded: a failure is logged, never raised.

        Composable: several ``pinned`` scopes under one
        ``contextlib.ExitStack`` restore LIFO, and the stack can be handed to
        ``TaskFactory.stage_deferred_context`` when the values must outlive
        the frame.

        Parameters:
            node: Node whose attributes are pinned.
            _logger: Where "not pinned" / restore warnings go. Defaults to this
                module's logger; a DCC panel should pass its own ``self.logger``
                so a declined pin surfaces in the log box the user is actually
                reading rather than only on the module logger. Leading
                underscore because ``**attrs`` owns every other keyword -- an
                attribute literally named ``logger`` would otherwise be
                swallowed by this parameter.
            **attrs: ``attribute=value`` pairs to set for the duration.
        """
        log = _logger if _logger is not None else logger
        snapshot: Dict[str, Any] = {}
        for attr, value in attrs.items():
            plug = f"{node}.{attr}"
            try:
                if cmds.getAttr(plug, lock=True) or cmds.listConnections(
                    plug, source=True, destination=False
                ):
                    log.warning(f"{plug} not pinned: locked or connected")
                    continue
                current = cmds.getAttr(plug)
                # A compound reads back as [(x, y, z)]; set_plug wants the tuple.
                if isinstance(current, list) and len(current) == 1:
                    current = current[0]
                snapshot[attr] = current
                cls.set_plug(plug, value)
            except (RuntimeError, ValueError) as e:
                snapshot.pop(attr, None)
                log.warning(f"{plug} not pinned: {e}")
        try:
            yield
        finally:
            for attr, value in snapshot.items():
                plug = f"{node}.{attr}"
                with ptk.CoreUtils.teardown_guard(log, plug):
                    if attr == "fileTextureName" and isinstance(value, str):
                        # Restore the path EXACTLY as it was snapshotted.
                        # cmds.setAttr auto-expands a resolvable relative path
                        # back to absolute, so pinning a file node in a
                        # project-relative scene -- what the exporter's "Export
                        # Copies (Scene Untouched)" mode does around every
                        # export -- would hand the scene back with absolute
                        # paths, which is precisely what that mode promises not
                        # to do.
                        cls.set_plug_literal(plug, value)
                    else:
                        cls.set_plug(plug, value)

    @classmethod
    @contextlib.contextmanager
    def temporarily_unlock(cls, objects, attributes=None):
        """Context manager: temporarily unlock attributes and restore state on exit.

        Parameters:
            objects: Object(s) to unlock.
            attributes: Specific attributes (e.g. ``['tx', 'ry']``) to scope
                the unlock to. If ``None``, unlocks all standard transform
                attributes via :meth:`get_lock_state`.
        """
        # An empty input is a no-op, not a scene-wide unlock/relock sweep. Both
        # branches below resolve through cmds.ls, which reads [] as 'everything',
        # so freezing a group whose descendants carry no locked channel walked
        # every transform in the scene and rewrote locks on referenced rigs.
        if not CoreUtils.as_strings(objects):
            yield
            return

        if attributes is None:
            # ONE NODE AT A TIME. ``get_lock_state`` keys its dict by leaf name,
            # so a single call over a list silently collapses two nodes that
            # share one — routine in a rig scene, where a component name is
            # reused verbatim under each of several sibling rigs.
            # With ``unlock=True`` the second node is read AFTER the first was
            # unlocked, so the surviving record says "unlocked" and the restore
            # silently dropped the first node's locks (reproduced). Keeping one
            # dict per node makes a collision impossible without changing
            # get_lock_state's published key format.
            nodes = (
                cmds.ls(CoreUtils.as_strings(objects), transforms=True, long=True) or []
            )
            saved = []
            claimed: Set[str] = set()
            for node in nodes:
                # Dedupe by the RESOLVED target, not the input: a locator and
                # the child it redirects to are usually both in the list, and
                # the second capture would read the state the first one just
                # unlocked, then restore that. Per-node dicts alone do not
                # prevent this — the two entries name the same node.
                target = cls._resolve_lock_target(node)
                if target is None or target in claimed:
                    continue
                claimed.add(target)
                saved.append((node, cls.get_lock_state([node], unlock=True)))
            try:
                yield
            finally:
                for node, state in saved:
                    cls.set_lock_state([node], lock_state=state)
            return

        nodes = cmds.ls(CoreUtils.as_strings(objects), long=True) or []
        plugs = [
            f"{node}.{attr}"
            for node in nodes
            for attr in attributes
            if cmds.attributeQuery(attr, node=node, exists=True)
        ]
        was_locked = {plug: cmds.getAttr(plug, lock=True) for plug in plugs}
        for plug, locked in was_locked.items():
            if locked:
                cmds.setAttr(plug, lock=False)
        try:
            yield
        finally:
            for plug, locked in was_locked.items():
                if locked:
                    cmds.setAttr(plug, lock=True)

    # ======================================================================
    # Channel-box operations
    # ======================================================================

    _clipboard: Dict[str, Any] = {}
    """Class-level clipboard for :meth:`copy_values` / :meth:`paste_values`."""

    @classmethod
    def copy_values(
        cls, objects, attributes: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        """Copy attribute values from the first object into the class clipboard.

        Parameters:
            objects: Source object(s).  Values are read from the *first*.
            attributes: Attribute names to copy.  If ``None``, uses the
                current channel-box selection via :meth:`get_selected_channels`.

        Returns:
            dict: ``{attr_name: value}`` that was stored.
        """
        nodes = cmds.ls(objects) or []
        if not nodes:
            return {}
        obj = nodes[0]

        if attributes is None:
            attributes = cls.get_selected_channels()
        if not attributes:
            return {}

        values: Dict[str, Any] = {}
        for attr in attributes:
            try:
                values[attr] = cmds.getAttr(f"{obj}.{attr}")
            except Exception:
                pass

        cls._clipboard = values
        return values

    @classmethod
    def paste_values(cls, objects, values: Optional[Dict[str, Any]] = None) -> None:
        """Paste attribute values onto *objects*.

        Parameters:
            objects: Target object(s).
            values: ``{attr: value}`` mapping.  If ``None``, the class
                clipboard from the last :meth:`copy_values` call is used.
        """
        if values is None:
            values = cls._clipboard
        if not values:
            return

        for obj in cmds.ls(objects) or []:
            for attr, value in values.items():
                try:
                    if not cmds.getAttr(f"{obj}.{attr}", lock=True):
                        cmds.setAttr(f"{obj}.{attr}", value)
                except Exception:
                    pass

    @staticmethod
    def reset_to_default(objects, attributes: List[str]) -> None:
        """Reset attributes to their default values.

        Parameters:
            objects: Target object(s).
            attributes: Attribute names to reset.
        """
        for node in cmds.ls(objects) or []:
            for attr_name in attributes:
                try:
                    defaults = (
                        cmds.attributeQuery(attr_name, node=str(node), listDefault=True)
                        or []
                    )
                    if defaults:
                        cmds.setAttr(f"{node}.{attr_name}", defaults[0])
                except Exception:
                    pass

    @staticmethod
    def mute(objects, attributes: Optional[List[str]] = None) -> None:
        """Mute channels to suppress animation evaluation.

        Parameters:
            objects: Target object(s).
            attributes: Attribute names.  If ``None``, uses the
                current channel-box selection.
        """
        for obj in cmds.ls(objects) or []:
            attrs = attributes or Attributes.get_selected_channels()
            for attr in attrs:
                try:
                    cmds.mute(f"{obj}.{attr}")
                except Exception:
                    pass

    @staticmethod
    def unmute(objects, attributes: Optional[List[str]] = None) -> None:
        """Unmute previously muted channels.

        Parameters:
            objects: Target object(s).
            attributes: Attribute names.  If ``None``, uses the
                current channel-box selection.
        """
        for obj in cmds.ls(objects) or []:
            attrs = attributes or Attributes.get_selected_channels()
            for attr in attrs:
                try:
                    cmds.mute(f"{obj}.{attr}", disable=True, force=True)
                except Exception:
                    pass

    @staticmethod
    def set_channel_box_visibility(
        objects, attributes: List[str], visible: bool = True
    ) -> None:
        """Show or hide attributes in the channel box.

        Hidden attributes become non-keyable and are removed from the
        channel-box display.

        Parameters:
            objects: Target object(s).
            attributes: Attribute names.
            visible (bool): ``True`` to show (keyable), ``False`` to hide.
        """
        for obj in cmds.ls(objects) or []:
            for attr in attributes:
                try:
                    if visible:
                        cmds.setAttr(f"{obj}.{attr}", keyable=True)
                    else:
                        cmds.setAttr(f"{obj}.{attr}", keyable=False, channelBox=False)
                except Exception:
                    pass

    @staticmethod
    def lock_and_hide(objects, attributes: List[str]) -> None:
        """Lock attributes and hide them from the channel box.

        Parameters:
            objects: Target object(s).
            attributes: Attribute names.
        """
        for obj in cmds.ls(objects) or []:
            for attr in attributes:
                try:
                    cmds.setAttr(
                        f"{obj}.{attr}", lock=True, keyable=False, channelBox=False
                    )
                except Exception:
                    pass

    # ======================================================================
    # Filter
    # ======================================================================

    @staticmethod
    def filter(
        attributes: List[str],
        exclude: Union[str, List[str], None] = None,
        include: Union[str, List[str], None] = None,
        case_sensitive: bool = False,
    ) -> List[str]:
        """Filter attribute names by inclusion/exclusion patterns.

        Supports exact names and wildcards (``*`` and ``?``).

        Parameters:
            attributes: Attribute names to filter.
            exclude: Names or patterns to exclude.
            include: If given, only keep attributes matching these.
            case_sensitive (bool): Default ``False``.

        Returns:
            list[str]: Filtered attribute names.

        Example:
            >>> attrs = ['translateX', 'translateY', 'rotateX', 'visibility']
            >>> Attributes.filter(attrs, exclude='visibility')
            ['translateX', 'translateY', 'rotateX']
            >>> Attributes.filter(attrs, include='translate*')
            ['translateX', 'translateY']
        """
        if not attributes:
            return []

        exclude_patterns = (
            []
            if exclude is None
            else [exclude]
            if isinstance(exclude, str)
            else list(exclude)
        )
        include_patterns = (
            []
            if include is None
            else [include]
            if isinstance(include, str)
            else list(include)
        )

        def _matches(attr_name: str, pattern: str) -> bool:
            a, p = (
                (attr_name, pattern)
                if case_sensitive
                else (attr_name.lower(), pattern.lower())
            )
            if "*" in p or "?" in p:
                return fnmatch.fnmatch(a, p)
            return a == p

        filtered: List[str] = []
        for attr in attributes:
            if include_patterns and not any(
                _matches(attr, p) for p in include_patterns
            ):
                continue
            if exclude_patterns and any(_matches(attr, p) for p in exclude_patterns):
                continue
            filtered.append(attr)

        return filtered

    # ------------------------------------------------------------------
    # Enum helpers
    # ------------------------------------------------------------------

    @staticmethod
    def parse_enum_def(node, attr_name):
        """Return ``[(label, index), ...]`` for an enum attribute.

        Handles Maya's ``Label=N`` explicit-index syntax that appears
        after a deletion that left gaps in the index sequence.
        Returns an empty list if the attribute is not an enum.

        Parameters:
            node: Node name (str or node object).
            attr_name: Short attribute name.

        Returns:
            List of ``(label, int_index)`` tuples.
        """
        node = str(node)
        try:
            enums = cmds.attributeQuery(attr_name, node=node, listEnum=True)
        except Exception:
            return []
        if not enums:
            return []
        pairs = []
        auto_idx = 0
        for token in enums[0].split(":"):
            if "=" in token:
                name, idx_str = token.rsplit("=", 1)
                try:
                    auto_idx = int(idx_str)
                except ValueError:
                    name = token  # malformed — treat whole token as label
            else:
                name = token
            pairs.append((name, auto_idx))
            auto_idx += 1
        return pairs

    @staticmethod
    def build_enum_string(pairs):
        """Build an ``enumName`` string from ``[(label, index), ...]``.

        Uses explicit ``Label=N`` only where gaps exist so the string
        stays clean for the common sequential case.

        Parameters:
            pairs: Sequence of ``(label, int_index)`` tuples.

        Returns:
            Colon-delimited string suitable for ``cmds.addAttr(enumName=...)``.
        """
        parts = []
        expected = 0
        for label, idx in pairs:
            if idx != expected:
                parts.append(f"{label}={idx}")
            else:
                parts.append(label)
            expected = idx + 1
        return ":".join(parts)

    @staticmethod
    def get_enum_fields(node, attr_name):
        """Return the list of enum field labels for *attr_name*.

        Strips any ``=N`` index suffixes so callers receive clean
        display names.  Returns an empty list if the attribute is
        not an enum.

        Parameters:
            node: Node name (str or node object).
            attr_name: Short attribute name.
        """
        pairs = Attributes.parse_enum_def(node, attr_name)
        return [label for label, _ in pairs]

    @staticmethod
    def get_enum_label(node, attr_name):
        """Return the current enum label for an enum attribute, or ``None``.

        Parameters:
            node: Node name (str or node object).
            attr_name: Short attribute name.
        """
        try:
            idx = cmds.getAttr(f"{node}.{attr_name}")
            pairs = Attributes.parse_enum_def(node, attr_name)
            for label, i in pairs:
                if i == idx:
                    return label
        except Exception:
            pass
        return None

    @staticmethod
    def enum_label_to_index(node, attr_name, label):
        """Return the integer index for an enum label, or ``-1`` if not found.

        Parameters:
            node: Node name (str or node object).
            attr_name: Short attribute name.
            label: Enum field label to look up.
        """
        pairs = Attributes.parse_enum_def(node, attr_name)
        for lbl, idx in pairs:
            if lbl == label:
                return idx
        return -1

    @staticmethod
    def rename_enum_field(nodes, attr_name, old_label, new_label):
        """Rename a single enum field from *old_label* to *new_label*.

        Preserves indices so existing keyframes stay valid.

        Parameters:
            nodes: Node name(s) (str, list, or node object).
            attr_name: Short attribute name.
            old_label: Current label to rename.
            new_label: New label.

        Returns:
            ``True`` if at least one node was modified.
        """
        if not new_label or new_label == old_label:
            return False
        nodes = [
            str(n) for n in (nodes if isinstance(nodes, (list, tuple)) else [nodes])
        ]
        cmds.undoInfo(openChunk=True, chunkName="Rename Enum Field")
        try:
            for node in nodes:
                pairs = Attributes.parse_enum_def(node, attr_name)
                if not pairs:
                    continue
                found = False
                new_pairs = []
                for label, idx in pairs:
                    if label == old_label and not found:
                        new_pairs.append((new_label, idx))
                        found = True
                    else:
                        new_pairs.append((label, idx))
                if not found:
                    continue
                cmds.addAttr(
                    f"{node}.{attr_name}",
                    edit=True,
                    enumName=Attributes.build_enum_string(new_pairs),
                )
        finally:
            cmds.undoInfo(closeChunk=True)
        return True

    @staticmethod
    def add_enum_field(nodes, attr_name, new_label):
        """Append a new enum field *new_label* to *attr_name*.

        The new label receives the next available index (one past the
        current maximum).

        Parameters:
            nodes: Node name(s) (str, list, or node object).
            attr_name: Short attribute name.
            new_label: Label to append.

        Returns:
            ``True`` on success.
        """
        if not new_label:
            return False
        nodes = [
            str(n) for n in (nodes if isinstance(nodes, (list, tuple)) else [nodes])
        ]
        cmds.undoInfo(openChunk=True, chunkName="Add Enum Field")
        try:
            for node in nodes:
                pairs = Attributes.parse_enum_def(node, attr_name)
                if not pairs:
                    continue
                existing_labels = {label for label, _ in pairs}
                if new_label in existing_labels:
                    cmds.warning(f"'{new_label}' already exists on {node}.{attr_name}")
                    continue
                next_idx = max(idx for _, idx in pairs) + 1
                pairs.append((new_label, next_idx))
                cmds.addAttr(
                    f"{node}.{attr_name}",
                    edit=True,
                    enumName=Attributes.build_enum_string(pairs),
                )
        finally:
            cmds.undoInfo(closeChunk=True)
        return True

    @staticmethod
    def delete_enum_field(nodes, attr_name, label):
        """Remove the enum field *label* from *attr_name*.

        Preserves the integer indices of the remaining fields so
        existing keyframes and connections remain valid.

        Parameters:
            nodes: Node name(s) (str, list, or node object).
            attr_name: Short attribute name.
            label: Label to remove.

        Returns:
            ``True`` if at least one node was modified.
        """
        if not label:
            return False
        nodes = [
            str(n) for n in (nodes if isinstance(nodes, (list, tuple)) else [nodes])
        ]
        cmds.undoInfo(openChunk=True, chunkName="Delete Enum Field")
        try:
            for node in nodes:
                pairs = Attributes.parse_enum_def(node, attr_name)
                if not pairs:
                    continue
                new_pairs = [(lbl, i) for lbl, i in pairs if lbl != label]
                if len(new_pairs) == len(pairs):
                    continue  # label not found
                if not new_pairs:
                    cmds.warning(
                        f"Cannot delete the last enum field on {node}.{attr_name}"
                    )
                    continue
                # If current value pointed to the deleted label, clamp
                # to the nearest valid index.
                try:
                    cur = cmds.getAttr(f"{node}.{attr_name}")
                    valid_indices = {i for _, i in new_pairs}
                    if cur not in valid_indices:
                        nearest = min(valid_indices, key=lambda v: abs(v - cur))
                        cmds.setAttr(f"{node}.{attr_name}", nearest)
                except Exception:
                    pass
                cmds.addAttr(
                    f"{node}.{attr_name}",
                    edit=True,
                    enumName=Attributes.build_enum_string(new_pairs),
                )
        finally:
            cmds.undoInfo(closeChunk=True)
        return True


# --- Auto-load YAML templates at import time ---
Attributes.PRESETS = Attributes._load_templates()
