# !/usr/bin/python
# coding=utf-8
"""Marmoset Toolbag Bridge subpackage -- Maya glue + the bundled Toolbag engine.

Direct usage::

    from mayatk.mat_utils.marmoset_bridge import MarmosetBridge
    MarmosetBridge().send(template="bake")

The DCC-agnostic Toolbag engine (discovery/launch, log handling, template
rendering, the in-Toolbag helpers + ``templates/``, and the live-session
RPC client) is bundled in this subpackage rather than in pythontk: it is
Toolbag SDK glue, not a generic utility, so it lives with its consumer
(mirroring ``substance_bridge``). Layout:

* :mod:`_marmoset_engine` -- ``MarmosetEngine``, the DCC-agnostic core
  (launch + templated automation). Identical in shape to the copy extapps'
  ``marmoset_scripts`` keeps for its standalone Marmoset Scripts panel
  -- extapps cannot import mayatk, so the engine is vendored into each consumer.
* :mod:`_marmoset_bridge` -- ``MarmosetBridge`` (exports the Maya selection
  with its materials, then hands any script to the engine).
* :mod:`marmoset_bake` -- ``MarmosetBake``, the tool the bake script names: what
  a bake is sent, and its maps put back on the scene.
* :mod:`_toolbag_helpers`, :mod:`toolbag_log`, :mod:`template_params`,
  ``templates/`` -- engine support: Toolbag-side helpers, log handling,
  default token values, and the rendered scripts.
* :mod:`marmoset_rpc` -- JSON-RPC client + installer for a *running*
  Toolbag (the in-Toolbag plugin lives under ``marmoset_rpc/plugin_src``).
* :mod:`parameters` -- ``AttributeSpec`` registry of tunable knobs
  (``MarmosetBridge.params_registry()``): the rows of tentacle's shared
  Marmoset Bridge panel (``slots/tools/marmoset_bridge.py``).

To talk to an already-running Toolbag, import the RPC client directly::

    from mayatk.mat_utils.marmoset_bridge.marmoset_rpc import MarmosetConnection
"""

from pythontk.core_utils.module_resolver import lazy_exports

lazy_exports(globals(), {"_marmoset_bridge": "MarmosetBridge"})
