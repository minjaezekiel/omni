"""Add or remove one directory on the user's Windows PATH.

The Windows installer calls this instead of doing it itself: the
installer's scripting language truncates strings at 1024 characters,
and a truncated PATH written back is somebody's PATH destroyed.

Only the *user's* PATH is touched, never the machine's, and it is
written only when it actually changes.
"""

from __future__ import annotations

import sys


def _same(entry: str, directory: str) -> bool:
    def normal(path: str) -> str:
        return path.strip().strip('"').rstrip("\\/").lower()

    return normal(entry) == normal(directory)


def with_directory(path: str, directory: str) -> str:
    """`path` with `directory` on the end, unless it is already there."""
    if any(_same(entry, directory) for entry in path.split(";")):
        return path
    if not path:
        return directory
    return f"{path}{'' if path.endswith(';') else ';'}{directory}"


def without_directory(path: str, directory: str) -> str:
    """`path` minus `directory`, every other entry left exactly as it was."""
    return ";".join(entry for entry in path.split(";") if not _same(entry, directory))


def main(argv: list[str]) -> int:
    import winreg

    if len(argv) != 2 or argv[0] not in ("add", "remove"):
        print("usage: add|remove DIRECTORY", file=sys.stderr)
        return 2
    change = with_directory if argv[0] == "add" else without_directory
    access = winreg.KEY_READ | winreg.KEY_WRITE
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, "Environment", 0, access) as key:
        try:
            current, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            current, kind = "", winreg.REG_EXPAND_SZ
        # Anything but text is not a PATH this knows how to edit.
        if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
            print("the user PATH is not a string; leaving it alone", file=sys.stderr)
            return 1
        updated = change(current, argv[1])
        if updated == current:
            return 0
        # The same kind it was: REG_EXPAND_SZ is what makes an existing
        # `%USERPROFILE%\\bin` entry keep working.
        winreg.SetValueEx(key, "Path", 0, kind, updated)
    _announce()
    return 0


def _announce() -> None:
    """Tell running programs, so a new terminal sees the change without
    the user signing out."""
    import ctypes

    hwnd_broadcast, wm_settingchange, abort_if_hung = 0xFFFF, 0x001A, 0x0002
    ctypes.windll.user32.SendMessageTimeoutW(
        hwnd_broadcast, wm_settingchange, 0, "Environment", abort_if_hung, 2000, None
    )
