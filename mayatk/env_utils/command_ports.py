# !/usr/bin/python
# coding=utf-8
"""The command ports of the running Maya, for an external script editor.

A person opens them in their own session, by a button or their ``userSetup.py``.
Nothing of ours connects to one: a script that needs a Maya runs through
``MayaSceneFiles.operation_host()``.
"""

from typing import Dict, Iterable, List, Optional, Tuple

try:
    import maya.cmds as cmds
    import maya.mel as mel
except Exception:
    cmds = mel = None
import pythontk as ptk


class _CommandPortsInternal:
    #: ``{":7001": "mel", ":7002": "python"}``: what this class opened here.
    _opened: Dict[str, str] = {}

    @classmethod
    def _open_free_pair(
        cls, mel_start: int, python_start: int, max_offset: int = 50
    ) -> Dict[str, str]:
        """Open the pair asked for, or the first free one after it."""
        pairs = [(mel_start, python_start)]
        pairs += [(mel_start + 2 * i, mel_start + 2 * i + 1) for i in range(1, max_offset)]
        for pair in pairs:
            # Bindable, not merely silent: a hung Maya holds a port it never answers on.
            if all(ptk.NetUtils.is_port_bindable(port) for port in pair):
                return cls.open(mel=f":{pair[0]}", python=f":{pair[1]}")
        raise RuntimeError(f"No available port pair found near {mel_start}/{python_start}")

    @staticmethod
    def _tag_window(python_port: str) -> None:
        """Name the Python port in the main window's title."""
        window, tag = "MayaWindow", f" [Port: {python_port.lstrip(':')}]"
        if cmds.window(window, exists=True):
            title = cmds.window(window, query=True, title=True) or "Maya"
            if tag not in title:
                cmds.window(window, edit=True, title=f"{title}{tag}")


class CommandPorts(_CommandPortsInternal):
    """Open and close this Maya's command ports.

    ``open_available`` is the one for a ``userSetup.py``: each Maya gets a pair of
    its own. ``toggle`` is the one for a button.
    """

    @classmethod
    def open(cls, **ports: str) -> Dict[str, str]:
        """Open ports by source type, e.g. ``open(mel=":7001", python=":7002")``.

        A port already open is closed first, so it takes the type asked for.

        Returns:
            ``{port name: source type}`` of those Maya opened; one it refused is
            printed.
        """
        opened = {}
        for source_type, port in ports.items():
            # ``cmds.commandPort`` cannot ask whether a name is open (its ``name``
            # flag wants a bool in a query); MEL can.
            if mel.eval(f'commandPort -q -name "{port}"'):
                cmds.commandPort(name=port, close=True)
            try:
                cmds.commandPort(name=port, sourceType=source_type)
            except RuntimeError as error:
                print(f"[commandPort] Failed to open {port} ({source_type}): {error}")
            else:
                opened[port] = source_type
        cls._opened.update(opened)
        return opened

    @classmethod
    def close(cls, ports: Optional[Iterable[str]] = None) -> List[str]:
        """Close *ports* by name, or every one this class opened.

        Returns:
            The names of those that closed.
        """
        closed = []
        for port in list(cls._opened if ports is None else ports):
            try:
                cmds.commandPort(name=port, close=True)
                closed.append(port)
            except RuntimeError as error:
                print(f"[commandPort] Failed to close {port}: {error}")
            cls._opened.pop(port, None)
        return closed

    @classmethod
    def open_available(
        cls,
        mel_start: int = 7001,
        python_start: int = 7002,
        max_offset: int = 50,
        tag_window: bool = True,
    ) -> Dict[str, str]:
        """Open a MEL and a Python port, on the next free pair where these are taken.

        For ``userSetup.py``: several Mayas at once each get a pair of their own.
        Also switches off Maya's own ``commandportDefault`` at startup (from the next
        start), which two Mayas would fight over.

        Parameters:
            mel_start: The MEL port wanted.
            python_start: The Python port wanted.
            max_offset: How many pairs to try.
            tag_window: Add ``[Port: <python port>]`` to the main window's title, so
                one Maya can be told from another.

        Returns:
            ``{port name: source type}`` of those opened.

        Raises:
            RuntimeError: No pair near these is free.
        """
        default = "commandportOpenByDefault"
        if cmds.optionVar(exists=default) and cmds.optionVar(query=default):
            cmds.optionVar(intValue=(default, 0))
            print(
                f"[commandPort] Disabled built-in '{default}' pref to prevent name "
                "collisions on next launch."
            )
        opened = cls._open_free_pair(mel_start, python_start, max_offset)
        names = {source: port for port, source in opened.items()}
        if tag_window and "python" in names:
            cls._tag_window(names["python"])
        # Silent where the pair asked for was free.
        if opened and not {f":{mel_start}", f":{python_start}"} & set(opened):
            listed = ", ".join(f"{source}{port}" for source, port in names.items())
            print(f"# Info: Command ports auto-negotiated - {listed}")
        return opened

    @classmethod
    def toggle(
        cls, mel_port: int = 7001, python_port: int = 7002
    ) -> Tuple[bool, Dict[str, str]]:
        """Close the ports this class opened, or open a pair where it has none open.

        Returns:
            ``(is_open, ports)``: the new state, and ``{port name: source type}``
            of those opened or ``{port name: "closed"}``.
        """
        if cls._opened:
            closed = cls.close()
            print(f"[commandPort] Closed: {', '.join(closed)}")
            return False, {port: "closed" for port in closed}
        opened = cls._open_free_pair(mel_port, python_port)
        listed = ", ".join(f"{port} ({source})" for port, source in opened.items())
        print(f"[commandPort] Opened: {listed}")
        return True, opened
