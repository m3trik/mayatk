# !/usr/bin/python
# coding=utf-8
"""Controls, skinning, IK, the Tube Rig, Wheel Rig, Telescope Rig, Shadow Rig and Articulated Rig.

- ``Controls``: NURBS animation controls, from presets.
- ``SkinUtils``: binding, weights read and written in batch, transferred and made procedurally.
- ``TelescopeRig``, ``WheelRig``: segments that telescope between two locators, a wheel that turns as it moves.
- ``RigGraphExtractor``, ``RigGraphBuilder``: a rig read into a ``RigGraph``, and one built from it, for rig transfer.
- :mod:`.articulated_rig`, :mod:`.shadow_rig`, :mod:`.tube_rig`: a prop of rigid parts on joints, a projected shadow
  for engine export, a tube-shaped mesh.
"""

# Lazy-loaded via parent package - no explicit imports needed
