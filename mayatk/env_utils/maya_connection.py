# !/usr/bin/python
# coding=utf-8
"""A retired name's window: what a person's own ``userSetup.py`` still calls.

``MayaConnection`` is gone. A script that needs a Maya runs through
``MayaSceneFiles.operation_host()``; a session's ports are ``CommandPorts``.
"""

import pythontk as ptk

from mayatk.env_utils.command_ports import CommandPorts


class MayaConnection:
    """Retired: only its startup call is left, for one release."""

    @staticmethod
    @ptk.Deprecation.symbol(
        "CommandPorts.open_available", remove_in="0.43.0", since="2026-12-26"
    )
    def open_available_command_ports(*args, **kwargs) -> dict:
        """See :meth:`CommandPorts.open_available`."""
        return CommandPorts.open_available(*args, **kwargs)
