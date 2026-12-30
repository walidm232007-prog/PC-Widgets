"""
startup.py
==========
Shortcuts: one in the Startup folder so the board comes back when the PC does,
one on the Desktop and one in the Start menu so it can be launched, searched
for or pinned like any other app. And "Shelf" in Explorer's Send to menu, which
is only a folder of shortcuts too.

The Startup *folder* is used rather than a registry Run key or a scheduled
task. All three work without admin, but only this one is somewhere the user can
find, see, and delete without being told how - which is the right property for
something that silently runs at every boot.

Shortcuts are created through ``WScript.Shell`` via PowerShell. That avoids a
pywin32 dependency for what is a handful of lines, and it is the same COM
interface Explorer itself uses, so the .lnk is a completely ordinary shortcut.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from typing import Callable, Optional

APP_NAME = "PC Widgets"
LNK = f"{APP_NAME}.lnk"
# Starting with Windows brings the widgets back without opening the app window;
# every other launcher opens it.
BACKGROUND = "--background"
# Explorer adds the paths of what was sent after this.
SHELF = "--shelf"


def _project_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def pythonw() -> str:
    """The windowed interpreter, so no console flashes up at boot."""
    exe = sys.executable
    cand = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return cand if os.path.exists(cand) else exe


def start_menu_dir() -> str:
    """The user's own Start menu Programs folder - no admin needed, and what
    the Start menu searches when you type the app's name."""
    return os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows",
                        "Start Menu", "Programs")


def startup_dir() -> str:
    return os.path.join(start_menu_dir(), "Startup")


def desktop_dir() -> str:
    return os.path.join(os.environ.get("USERPROFILE", ""), "Desktop")


def startup_link() -> str:
    return os.path.join(startup_dir(), LNK)


def desktop_link() -> str:
    return os.path.join(desktop_dir(), LNK)


def start_menu_link() -> str:
    return os.path.join(start_menu_dir(), LNK)


def app_link() -> str:
    """A launcher inside the project folder itself.

    ``run.bat`` already worked, but a .bat shows a generic script icon and
    flashes a console on the way through. This is the same shortcut as the
    desktop one, sitting next to the code, so the folder has an obvious thing
    to double-click.
    """
    return os.path.join(_project_root(), LNK)


def send_to_link() -> str:
    return os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows",
                        "SendTo", "Shelf.lnk")


def icon_path() -> Optional[str]:
    p = os.path.join(_project_root(), "assets", "widgets.ico")
    return p if os.path.exists(p) else None


# --------------------------------------------------------------------------- #
def _make_shortcut(path: str, args: str = "main.py", style: int = 1) -> bool:
    """``style`` is the shortcut's Run setting: 1 normal, 7 minimised.

    Launchers that open the app window must be normal. Windows applies a
    minimised Run setting to the first ordinary window the process shows, which
    is now the app window - it would open straight onto the taskbar.
    """
    root = _project_root()
    target = pythonw()
    icon = icon_path() or target
    script = (
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:LNK_PATH); "
        "$s.TargetPath = $env:LNK_TARGET; "
        "$s.Arguments = $env:LNK_ARGS; "
        "$s.WorkingDirectory = $env:LNK_CWD; "
        "$s.IconLocation = $env:LNK_ICON; "
        "$s.Description = 'Desktop widgets'; "
        "$s.WindowStyle = [int]$env:LNK_STYLE; "
        "$s.Save()"
    )
    env = dict(os.environ, LNK_PATH=path, LNK_TARGET=target, LNK_ARGS=args,
               LNK_CWD=root, LNK_ICON=icon, LNK_STYLE=str(style))
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            env=env, capture_output=True, text=True, timeout=30,
            creationflags=0x08000000)      # CREATE_NO_WINDOW
        return res.returncode == 0 and os.path.exists(path)
    except Exception:
        return False


def _remove(path: str) -> bool:
    try:
        if os.path.exists(path):
            os.remove(path)
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------- #
def is_enabled() -> bool:
    return os.path.exists(startup_link())


def enable() -> bool:
    os.makedirs(startup_dir(), exist_ok=True)
    # Minimised is harmless here: a background start shows no ordinary window.
    return _make_shortcut(startup_link(), f"main.py {BACKGROUND}", style=7)


def startup_link_is_current() -> bool:
    """Does the Startup shortcut, if there is one, start the board quietly?

    Shortcuts made before the app had a window launch plain ``main.py``, which
    now opens the window - at every boot. A .lnk keeps its arguments as UTF-16
    text, so the flag can be looked for in the file without a COM round trip.
    """
    try:
        with open(startup_link(), "rb") as fh:
            return BACKGROUND.encode("utf-16-le") in fh.read()
    except OSError:
        return True             # no shortcut, nothing to bring up to date


def refresh_startup_link() -> None:
    """Rewrite an out-of-date Startup shortcut. Cheap when there is nothing to do."""
    if is_enabled() and not startup_link_is_current():
        enable()


def disable() -> bool:
    return _remove(startup_link())


def set_enabled(on: bool) -> bool:
    return enable() if on else disable()


def create_desktop_shortcut() -> Optional[str]:
    if not os.path.isdir(desktop_dir()):
        return None
    return desktop_link() if _make_shortcut(desktop_link()) else None


def has_start_menu_shortcut() -> bool:
    return os.path.exists(start_menu_link())


def create_start_menu_shortcut() -> Optional[str]:
    """PC Widgets in the Start menu: found by typing its name, and pinnable to
    Start or the taskbar. Opens the app window, like the desktop shortcut."""
    os.makedirs(start_menu_dir(), exist_ok=True)
    return start_menu_link() if _make_shortcut(start_menu_link()) else None


def create_app_shortcut() -> Optional[str]:
    return app_link() if _make_shortcut(app_link()) else None


# --------------------------------------------------------------------------- #
#  Explorer's Send to menu
# --------------------------------------------------------------------------- #
_send_to_busy = threading.Lock()


def _send_to_state() -> str:
    """The Shelf entry in Send to: "none", "ours", "old" - ours, but of a copy
    of the app somewhere else - or "other", which belongs to something else."""
    try:
        with open(send_to_link(), "rb") as fh:
            data = fh.read().lower()
    except FileNotFoundError:
        return "none"
    except OSError:
        return "other"
    if SHELF.encode("utf-16-le") not in data:
        return "other"
    root = _project_root().lower().encode("utf-16-le")
    return "ours" if root in data else "old"


def sync_send_to(wanted: Callable[[], bool], made: bool) -> bool:
    """Put "Shelf" in Send to, or take it out. True if it is there now.

    ``made`` says it was put there before: if it's gone since, somebody deleted
    it, and it isn't put back. Slow, for a thread; ``wanted`` is asked once any
    earlier change is done, so the last word wins.
    """
    with _send_to_busy:
        state = _send_to_state()
        if state == "other":
            return False
        if not wanted():
            if state != "none":
                _remove(send_to_link())
            return False
        if state == "ours":
            return True
        if (state == "none" and made) or not os.path.isdir(os.path.dirname(send_to_link())):
            return False
        return _make_shortcut(send_to_link(), f"main.py {SHELF}")
