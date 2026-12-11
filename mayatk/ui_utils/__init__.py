# !/usr/bin/python
# coding=utf-8
"""``MayaUiHandler``, the marking-menu host, channel box, native menus, hotkey collision check, node icons.

- ``MayaUiHandler``, ``MayaMarkingMenuHost``, ``MayaCancelProvider``: uitk's contracts answered for Maya.
- ``UiUtils``, ``MayaNativeMenus``: Maya's editors and tools opened, and its menus embedded in a panel.
- ``ChannelBox``, ``NodeIcons``, ``HotkeyCollisions``: the Channel Box, node icons, hotkeys that collide.
- ``CalculatorController``: the calculator's time and unit conversions.
- :mod:`.style_setter`: Maya's viewport colors matched to another application's look.
"""

# Lazy-loaded via parent package - no explicit imports needed
