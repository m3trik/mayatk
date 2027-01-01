# !/usr/bin/python
# coding=utf-8
"""Registry of user-tunable Blender-bridge parameters exposed to the panel.

Each entry maps a placeholder token (e.g. ``__APPLY_UNIT_SCALE__``) to a widget spec. The slot
scans the selected template for these tokens, shows only the matching widgets, and substitutes the
user values into the template before launching Blender (via :func:`StrUtils.replace_delimited`).

Export-affecting knobs (``INCLUDE_MATERIALS`` / ``TRIANGULATE`` / ``INCLUDE_ANIMATION``) are
read by :class:`BlenderBridge` as it saves the scene to send;
import-affecting knobs (``APPLY_UNIT_SCALE`` / ``INCLUDE_ANIMATION`` / ``CLEAR_SCENE`` /
``FRAME_VIEW``) are substituted into the Blender import template. Each template references the
subset it exposes.

To expose a new knob: add an entry below, then reference ``__YOUR_KEY__`` in any ``templates/*.py``.
These are the bridge's own: what a send, a save or an import reads. A script's tool brings the rows
of its own settings (``BlenderBridge.TOOLS``), and they join the registry after these.
Mirrors :mod:`mayatk.mat_utils.marmoset_bridge.parameters` so the slots class stays identical in
shape (and the blendertk ``maya_bridge`` counterpart mirrors this file).
"""

from __future__ import annotations

from typing import Any

import pythontk as ptk
from uitk.bridge import AttributeSpec, ParamRegistry, Parameters as _BridgeParams

# Default VALUES live with the Qt-free engine so ``params_defaults()`` still answers
# where this module cannot be imported (a DCC running headless has no Qt); the specs
# below read them, so the two can never drift.
from mayatk.env_utils.blender_bridge._blender_bridge import DEFAULTS, BlenderBridge


# Display order is iteration order over this dict.
PARAMS: "dict[str, AttributeSpec]" = {
    # Shared across every hand-off bridge (uitk owns the one spec);
    # resolved by the DCC bridge-slots base.
    "SCOPE": _BridgeParams.scope_spec(default=DEFAULTS["SCOPE"]),
    "INCLUDE_MATERIALS": AttributeSpec(
        key="INCLUDE_MATERIALS",
        label="Include Materials",
        kind="bool",
        default=DEFAULTS["INCLUDE_MATERIALS"],
        tooltip=(
            "Carry the materials across; Blender's read this scene's own texture files.\n"
            "Off sends the geometry alone."
        ),
    ),
    "APPLY_UNIT_SCALE": AttributeSpec(
        key="APPLY_UNIT_SCALE",
        label="Apply Unit Scale",
        kind="bool",
        default=DEFAULTS["APPLY_UNIT_SCALE"],
        tooltip=(
            "Convert Maya units (cm) to Blender units (m) on import so objects arrive at the\n"
            "correct real-world size. Off preserves the raw numeric values."
        ),
    ),
    "INCLUDE_ANIMATION": AttributeSpec(
        key="INCLUDE_ANIMATION",
        label="Include Animation",
        kind="bool",
        default=DEFAULTS["INCLUDE_ANIMATION"],
        tooltip="Bake & export keyframes and import them in Blender (off = static mesh hand-off).",
    ),
    "INCLUDE_LIGHTS": AttributeSpec(
        key="INCLUDE_LIGHTS",
        label="Include Lights",
        kind="bool",
        default=DEFAULTS["INCLUDE_LIGHTS"],
        tooltip=(
            "Send the Maya lights so Blender can rebuild them: the lights INSIDE the sent\n"
            "hierarchy. A script that renders needs the scene's own illumination — with\n"
            "this off, a scene lit by ordinary point/spot/directional/area lights renders\n"
            "BLACK.\n"
            "Turn it off for a pure asset hand-off where Blender does its own lighting.\n\n"
            "Point / spot / directional / area — including aiAreaLight — all come across.\n"
            "Ambient and volume lights have no Cycles equivalent and are skipped; a\n"
            "StingrayPBS IBL is not a light object at all, so use Environment HDRI for that."
        ),
    ),
    "INCLUDE_SCENE_DATA": AttributeSpec(
        key="INCLUDE_SCENE_DATA",
        label="Include Scene Data",
        kind="bool",
        default=DEFAULTS["INCLUDE_SCENE_DATA"],
        tooltip=(
            "Carry the scene's tool data across -- every record that means the same in\n"
            "Blender: the Shot Sequencer's shots (names, ranges, descriptions,\n"
            "memberships, markers, locked gaps and the samples planted on shot bounds)\n"
            "and the Emissive Groups (slots, defaults, face membership) -- rebuilt 1:1 on\n"
            "the far side.\n\n"
            "Memberships are scoped to what is sent; the shots themselves always cross.\n"
            "A scene that already has shots or groups gains the sent ones beside its own\n"
            "instead of losing them, and anything renamed or re-slotted on the way is\n"
            "named in the log.\n\n"
            "Turn it off for a pure asset hand-off, or when the scene's data is not the\n"
            "receiving scene's business."
        ),
    ),
    "TRIANGULATE": AttributeSpec(
        key="TRIANGULATE",
        label="Triangulate",
        kind="bool",
        default=DEFAULTS["TRIANGULATE"],
        tooltip="Triangulate meshes on export.",
    ),
    "CLEAR_SCENE": AttributeSpec(
        key="CLEAR_SCENE",
        label="Clear Scene First",
        kind="bool",
        default=DEFAULTS["CLEAR_SCENE"],
        tooltip=(
            "Start from an empty scene, which takes the sent scene's frame rate and range.\n"
            "Off, what was sent lands beside your startup file's own objects, at its frame rate."
        ),
    ),
    "FRAME_VIEW": AttributeSpec(
        key="FRAME_VIEW",
        label="Frame in View",
        kind="bool",
        # Off by default so the unified template's default behavior matches the old plain
        # "import" template (no selection change / no viewport shading switch); opt in for the
        # old "import_and_frame" behavior.
        default=DEFAULTS["FRAME_VIEW"],
        tooltip=(
            "After import, select the new objects, frame them in the 3D viewport, and switch to\n"
            "material-preview shading."
        ),
    ),
}

# The rows of each tool a script may name (``BlenderBridge.TOOLS``), after the bridge's
# own: a tool's settings are the tool's, and the registry only gathers them. The panel
# shows a row where the selected script reads its token, so a tool's show for its script.
PARAMS = ptk.ScriptTools.rows(BlenderBridge.TOOLS, beside=PARAMS)


class Parameters(ParamRegistry):
    """Parameters — module namespace.

    Declared as data: :class:`uitk.bridge.ParamRegistry` supplies
    ``referenced_keys`` / ``defaults`` over :data:`PARAMS`, and a bridge slot
    hands this class to the shared base as its ``params_module``. The method
    below extends it for the values that have no row and the tools' own tokens.
    """

    PARAMS = PARAMS

    @classmethod
    def render_context(cls, values: "dict[str, Any]") -> "dict[str, str]":
        """Format *values* for ``StrUtils.replace_delimited`` using Python literals.

        The shared base formats REGISTERED keys and lets unknown ones fall through to
        ``str()`` -- correct for the bridge-injected raw tokens (``PAYLOAD``), but a
        typed value rendered by ``str()`` loses its quotes: ``"GPU"`` becomes the bare
        name ``GPU`` and the template dies on a NameError. Any stated setting (the
        bridge's ``DEFAULTS``, a tool's) that reaches here without a row is re-rendered
        as a Python literal.

        The tokens a tool works out of the values for its script are added last
        (``ptk.ScriptTools.tokens``): what they are is the tool's to say.
        """
        out = super().render_context(values)
        stated = ptk.ScriptTools.defaults(BlenderBridge.TOOLS, beside=DEFAULTS)
        for key, val in values.items():
            if key not in PARAMS and key in stated:
                out[key] = repr(val)
        out.update(ptk.ScriptTools.tokens(BlenderBridge.TOOLS, values))
        return out
