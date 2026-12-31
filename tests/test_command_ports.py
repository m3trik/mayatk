# !/usr/bin/python
# coding=utf-8
"""Tests for ``mayatk.CommandPorts``: a session's ports for an external editor.

The classes on a stand-in session run anywhere; the last one opens real ports in
the Maya that runs it, and closes them.
"""

import socket
import unittest
import warnings
from unittest import mock

import mayatk as mtk
from mayatk.env_utils import command_ports

try:
    import maya.cmds as cmds

    # ``commandPort`` is a command of a whole Maya: batch has none.
    HAS_PORTS = not isinstance(cmds, mock.MagicMock) and not cmds.about(batch=True)
except (ImportError, AttributeError):
    HAS_PORTS = False


class _Session:
    """A Maya's port table, as ``cmds`` and ``mel`` answer it."""

    def __init__(self, taken=()):
        self.open, self.taken = {}, set(taken)
        self.options = {"commandportOpenByDefault": 1}
        self.title = "Autodesk Maya"

    # -- cmds
    def commandPort(self, name=None, sourceType=None, close=False):
        if close:
            if name not in self.open:
                raise RuntimeError(f"no port {name}")
            del self.open[name]
        elif name in self.taken:
            raise RuntimeError(f"Could not open command port {name}")
        else:
            self.open[name] = sourceType

    def optionVar(self, exists=None, query=None, intValue=None):
        if intValue:
            self.options[intValue[0]] = intValue[1]
        return self.options.get(query or exists)

    def window(self, _name, exists=False, query=False, edit=False, title=None):
        if edit:
            self.title = title
        return True if exists else self.title

    # -- mel
    def eval(self, line):
        return line.split('"')[1] in self.open


class _PortsCase(unittest.TestCase):
    def setUp(self):
        self.session = _Session()
        for name in ("cmds", "mel"):
            patcher = mock.patch.object(command_ports, name, self.session)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.dict(mtk.CommandPorts._opened, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _bindable(*busy):
        """Every port could be bound but the *busy* ones."""
        return mock.patch.object(
            command_ports.ptk.NetUtils, "is_port_bindable", side_effect=lambda port: port not in busy
        )


class OpenAndCloseTest(_PortsCase):
    def test_a_port_already_open_is_opened_again_as_asked(self):
        self.session.open[":7001"] = "python"
        opened = mtk.CommandPorts.open(mel=":7001", python=":7002")
        self.assertEqual(opened, {":7001": "mel", ":7002": "python"})
        self.assertEqual(self.session.open, opened)

    def test_a_port_maya_refuses_is_said_and_left_out(self):
        self.session.taken = {":7001"}
        with mock.patch("builtins.print") as said:
            opened = mtk.CommandPorts.open(mel=":7001", python=":7002")
        self.assertEqual(opened, {":7002": "python"})
        self.assertIn(":7001", said.call_args.args[0])

    def test_close_closes_what_this_class_opened_and_no_other_port(self):
        self.session.open[":9000"] = "mel"  # another tool's
        mtk.CommandPorts.open(mel=":7001", python=":7002")
        self.assertEqual(mtk.CommandPorts.close(), [":7001", ":7002"])
        self.assertEqual(self.session.open, {":9000": "mel"})
        self.assertEqual(mtk.CommandPorts.close(), [])


class OpenAvailableTest(_PortsCase):
    """What a ``userSetup.py`` calls, once per Maya."""

    def test_the_ports_asked_for_are_opened_quietly_and_shown_in_the_title(self):
        with self._bindable(), mock.patch("builtins.print") as said:
            opened = mtk.CommandPorts.open_available()
        self.assertEqual(opened, {":7001": "mel", ":7002": "python"})
        self.assertEqual(self.session.title, "Autodesk Maya [Port: 7002]")
        self.assertFalse([c for c in said.call_args_list if "auto-negotiated" in c.args[0]])

    def test_a_second_maya_takes_the_next_free_pair_and_says_so(self):
        with self._bindable(7002, 7003), mock.patch("builtins.print") as said:
            opened = mtk.CommandPorts.open_available()
        self.assertEqual(opened, {":7005": "mel", ":7006": "python"})
        self.assertIn("mel:7005, python:7006", said.call_args.args[0])

    def test_mayas_own_port_at_startup_is_switched_off(self):
        """Two Mayas both opening ``commandportDefault`` is a warning at every start."""
        with self._bindable():
            mtk.CommandPorts.open_available()
        self.assertEqual(self.session.options["commandportOpenByDefault"], 0)

    def test_no_free_pair_is_an_error(self):
        with mock.patch.object(command_ports.ptk.NetUtils, "is_port_bindable", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "7001/7002"):
                mtk.CommandPorts.open_available(max_offset=3)

    def test_a_port_held_but_not_listening_is_not_free(self):
        """A hung Maya holds its port bound and silent: a probe that only connects
        reads it as free, and the pair chosen there never opens (2026-07-09)."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as held:
            held.bind(("127.0.0.1", 0))  # bound, deliberately NOT listening
            port = held.getsockname()[1]
            opened = mtk.CommandPorts.open_available(port, port + 1)
        self.assertEqual(len(opened), 2)
        self.assertNotIn(f":{port}", opened)


class ToggleTest(_PortsCase):
    def test_it_opens_then_closes(self):
        with self._bindable():
            self.assertEqual(
                mtk.CommandPorts.toggle(), (True, {":7001": "mel", ":7002": "python"})
            )
            self.assertEqual(
                mtk.CommandPorts.toggle(), (False, {":7001": "closed", ":7002": "closed"})
            )
        self.assertEqual(self.session.open, {})


class RetiredNameTest(_PortsCase):
    """``MayaConnection`` in a person's own ``userSetup.py``."""

    def test_the_startup_call_still_opens_the_ports_and_names_the_new_one(self):
        from mayatk.env_utils.maya_connection import MayaConnection

        with self._bindable(), warnings.catch_warnings(record=True) as told:
            warnings.simplefilter("always")
            opened = MayaConnection.open_available_command_ports(
                mel_start=7001, python_start=7002
            )
        self.assertEqual(opened, {":7001": "mel", ":7002": "python"})
        self.assertIn("CommandPorts.open_available", str(told[0].message))


@unittest.skipUnless(HAS_PORTS, "opens real ports in a whole Maya")
class LivePortsTest(unittest.TestCase):
    def test_what_is_opened_listens_and_what_is_closed_does_not(self):
        def listening(ports):
            probe = command_ports.ptk.NetUtils.is_port_open
            return [probe("127.0.0.1", int(name[1:])) for name in ports]

        # Its own table: ports this session already has open stay open.
        with mock.patch.dict(mtk.CommandPorts._opened, clear=True):
            is_open, opened = mtk.CommandPorts.toggle(7801, 7802)
            try:
                self.assertTrue(is_open)
                self.assertEqual(sorted(opened.values()), ["mel", "python"])
                self.assertEqual(listening(opened), [True, True])
            finally:
                is_open, closed = mtk.CommandPorts.toggle()
        self.assertFalse(is_open)
        self.assertEqual(list(closed), list(opened))
        self.assertEqual(listening(opened), [False, False])


if __name__ == "__main__":
    unittest.main()
