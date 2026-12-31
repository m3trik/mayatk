# !/usr/bin/python
# coding=utf-8
"""The Auto Instancer: geometrically identical meshes made instances of one (``AutoInstancer``).

- The run, the geometry match and the taking apart of combined meshes into their repeated assemblies are pythontk's
  (``AutoInstancerBase``, ``GeometryMatcherBase``, ``AssemblyReconstructorBase``), bound here to Maya's scene by a host
  adapter each.
- ``instancing_strategy``: pythontk's instancing engine, at its mayatk path.
"""

# Lazy-loaded via parent package - no explicit imports needed
