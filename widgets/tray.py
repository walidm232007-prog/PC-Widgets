"""
tray.py
=======
The tray icon: click it for the app window, right-click for the quick menu -
add widgets, switch presets, switch theme, change layer, quit. Also hosts the
global hotkey, because ``RegisterHotKey`` needs a window handle to deliver
``WM_HOTKEY`` to and the tray owns a hidden one for exactly this purpose. The
same hidden window is how a second launch of the app reaches this one, and how
one started by Send to hands over its files (see :mod:`main`).
"""

from __future__ import annotations

from PySide6.QtCore import QAbstractNativeEventFilter, QCoreApplication, Qt, QTimer
from PySide6.QtGui import QAction, QActionGroup, QCursor, QIcon
from PySide6.QtWidgets import QMenu, QSystemTrayIcon, QWidget

from .core import displays, mark, startup, winapi
from .core.board import Board, available
from .core.palette import ACCENTS


def _icon() -> QIcon:
    """The mark: four white tiles (core/mark.py).

    Prefers the generated multi-size .ico so the tray, the taskbar and the
    shortcut all show the identical mark; falls back to painting it.
    """
    ico = startup.icon_path()
    if ico:
        return QIcon(ico)
    return QIcon(mark.pixmap(64))


class _HotkeyFilter(QAbstractNativeEventFilter):
    """Turns WM_HOTKEY - and a second launch's knock - into Python callbacks."""

    def __init__(self, hotkey_id: int, callback, show_msg: int = 0,
                 on_show=None) -> None:
        super().__init__()
        self.hotkey_id = hotkey_id
        self.callback = callback
        self.show_msg = show_msg
        self.on_show = on_show
        self.more = {}                  # other hotkeys' ids, and what they call
        self.on_paths = None            # what "Send to" sent

    def nativeEventFilter(self, event_type, message):
        try:
            if event_type in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
                import ctypes
                from ctypes import wintypes

                msg = ctypes.cast(int(message), ctypes.POINTER(wintypes.MSG)).contents
                if msg.message == winapi.WM_HOTKEY and msg.wParam == self.hotkey_id:
                    self.callback()
                elif msg.message == winapi.WM_HOTKEY and msg.wParam in self.more:
                    self.more[msg.wParam]()
                elif msg.message == winapi.WM_COPYDATA and self.on_paths:
                    got = winapi.received_paths(msg.lParam)
                    if got is not None:
                        # The program that sent them waits for the answer, so
                        # they're looked at after it has it.
                        QTimer.singleShot(0, lambda: self.on_paths(got))
                        return True, 1
                elif self.show_msg and msg.message == self.show_msg and self.on_show:
                    self.on_show()
                    return True, 0
        except Exception:
            pass
        return False, 0


VK_S = 0x53

_tray: "WidgetTray | None" = None      # the board's tray icon, once there is one


def notify(title: str, text: str) -> bool:
    """A Windows notification from the tray icon, for a card with something
    to say - a timer running out. False where there's no tray to say it."""
    tray = _tray
    if tray is None or not tray.isVisible():
        return False
    tray.showMessage(title, text, tray.icon(), 8000)
    return True


class WidgetTray(QSystemTrayIcon):
    def __init__(self, board: Board, app) -> None:
        global _tray
        super().__init__(_icon())
        _tray = self
        self.board = board
        self.app = app
        self._hk_window: QWidget | None = None
        self._hk_filter: _HotkeyFilter | None = None
        self._hk_id = 0
        self._shelf_key = False          # is Ctrl+Alt+S ours at the moment
        self._window = None
        self._welcome = None             # the first-run welcome while it's open
        self._news = None                # What's new while it's open
        self._menu: QMenu | None = None
        self.updater = None              # widgets/core/updater.Updater (watch_updates)
        self._tip_kind = None            # what clicking the last balloon does
        self.messageClicked.connect(self._tip_clicked)

        self.setToolTip("PC Widgets — click to open · Ctrl+Alt+W to peek")
        self.activated.connect(self._activated)
        # Settings can change from the app window too; keep the ticks honest.
        board.prefs_changed.connect(self.rebuild_menu)
        board.presets_changed.connect(self.rebuild_menu)
        self.rebuild_menu()
        self.show()

    def _activated(self, reason) -> None:
        # A click opens the app, the way every other tray icon behaves; peeking
        # is still on the hotkey, the menu and a middle click.
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.show_window()
        elif reason == QSystemTrayIcon.MiddleClick:
            self.board.toggle_peek()

    def show_window(self, page: str | None = None) -> None:
        """Open the app window, building it the first time it is asked for -
        a board started with Windows may never need it.

        On a fresh install the first opening is the welcome instead, wherever
        it is asked for from: Setup's Finish, the Start menu, the tray, or a
        second launch knocking. A start at sign-in never asks, so it never
        pops up on its own."""
        if self.board.state.setup == "pending" or self._welcome is not None:
            self.show_welcome()
            return
        if self._window is None:
            from .ui.app import MainWindow
            self._window = MainWindow(self.board, self)
        self._window.bring_up(page)

    def show_welcome(self, again: bool = False) -> None:
        """The first-run welcome, or with ``again`` its steps run once more
        from Settings. One at a time: asked for while it's open, it comes to
        the front."""
        if self._welcome is None:
            from .ui.welcome import Welcome
            self._welcome = Welcome(self.board, again=again)
            self._welcome.finished.connect(self._welcome_done)
        self._welcome.open()

    def _welcome_done(self, how: str) -> None:
        first = self._welcome is not None and not self._welcome.again
        self._welcome = None
        self.rebuild_menu()
        if first and how in ("done", "skipped"):
            self._tray_tip()

    def _tray_tip(self) -> None:
        """Said once, as the first-run setup ends: where the app went. The
        widgets are in plain sight; the app itself is a tray icon that Windows
        tucks under the arrow, which nothing else would point out."""
        where = ("Open the dock's tray arrow to find it" if self.board.state.dock_enabled
                 else "Open the arrow by the clock to find it")
        self.showMessage("PC Widgets lives in the tray",
                         f"{where}, and click it to open PC Widgets again.", self.icon(), 8000)

    # ------------------------------------------------------------------ #
    def rebuild_menu(self) -> None:
        m = QMenu()

        open_app = QAction("Open PC Widgets", m)
        f = open_app.font()
        f.setBold(True)
        open_app.setFont(f)
        open_app.triggered.connect(lambda: self.show_window())
        m.addAction(open_app)
        m.addSeparator()

        add = m.addMenu("Add widget")
        for cls in available():
            sub = add.addMenu(cls.title)
            for size in cls.supported_sizes:
                a = QAction(size.capitalize(), sub)
                a.triggered.connect(
                    lambda _c, k=cls.kind, s=size: self._add(k, s))
                sub.addAction(a)

        # Filled as it opens: whether a preset is the one in use depends on
        # where every card is, and that changes without the menu hearing of it.
        presets = m.addMenu("Presets")
        presets.aboutToShow.connect(lambda menu=presets: self._fill_presets(menu))
        self._fill_presets(presets)

        m.addSeparator()

        peek = QAction("Bring to front", m)
        peek.triggered.connect(self.board.toggle_peek)
        m.addAction(peek)

        layer = m.addMenu("Layer")
        grp = QActionGroup(layer)
        for key, label in (("desktop", "On the desktop (behind windows)"),
                           ("normal", "Floating"),
                           ("top", "Always on top")):
            a = QAction(label, layer, checkable=True)
            a.setChecked(self.board.state.layer == key)
            a.setActionGroup(grp)
            a.triggered.connect(lambda _c, k=key: self.board.set_layer(k))
            layer.addAction(a)

        theme = m.addMenu("Theme")
        tg = QActionGroup(theme)
        for key in ("dark", "light"):
            a = QAction(key.capitalize(), theme, checkable=True)
            a.setChecked(self.board.state.theme == key)
            a.setActionGroup(tg)
            a.triggered.connect(lambda _c, k=key: self._set_theme(k))
            theme.addAction(a)

        accent = m.addMenu("Accent")
        ag = QActionGroup(accent)
        for key in ACCENTS:
            a = QAction(key.capitalize(), accent, checkable=True)
            a.setChecked(self.board.state.accent == key)
            a.setActionGroup(ag)
            a.triggered.connect(lambda _c, k=key: self._set_accent(k))
            accent.addAction(a)

        op = m.addMenu("Opacity")
        for pct in (100, 90, 80, 65, 50):
            a = QAction(f"{pct}%", op)
            a.triggered.connect(lambda _c, v=pct: self.board.set_opacity(v / 100))
            op.addAction(a)

        glass = QAction("Glass", m, checkable=True)
        glass.setChecked(self.board.state.glass)
        glass.toggled.connect(self.board.set_glass)
        m.addAction(glass)

        style = m.addMenu("Glass style")
        sg = QActionGroup(style)
        for key, label in (("liquid", "Liquid"), ("frosted", "Frosted")):
            a = QAction(label, style, checkable=True)
            a.setChecked((self.board.state.glass_style == "frosted") == (key == "frosted"))
            a.setActionGroup(sg)
            a.triggered.connect(lambda _c, k=key: self.board.set_glass_style(k))
            style.addAction(a)

        frost = m.addMenu("Glass strength")
        fg = QActionGroup(frost)
        for label, alpha in (("Clearer", 78), ("Balanced", 112), ("Stronger", 158)):
            a = QAction(label, frost, checkable=True)
            a.setChecked(abs(self.board.state.glass_tint - alpha) < 12)
            a.setActionGroup(fg)
            a.triggered.connect(lambda _c, v=alpha: self.board.set_glass_tint(v))
            frost.addAction(a)

        snap = QAction("Snap to grid", m, checkable=True)
        snap.setChecked(self.board.state.snap)
        snap.toggled.connect(self.board.set_snap)
        m.addAction(snap)

        shelf = QAction("Shelf", m, checkable=True)
        shelf.setChecked(self.board.state.shelf_enabled)
        shelf.toggled.connect(self.board.set_shelf)
        m.addAction(shelf)

        lock = QAction("Lock positions", m, checkable=True)
        lock.setChecked(self.board.state.locked)
        lock.toggled.connect(self.board.set_locked)
        m.addAction(lock)

        save_now = QAction("Save layout now", m)
        save_now.triggered.connect(self._save_layout)
        m.addAction(save_now)

        m.addSeparator()

        boot = QAction("Start with Windows", m, checkable=True)
        boot.setChecked(startup.is_enabled())
        boot.toggled.connect(self._set_startup)
        m.addAction(boot)

        shortcut = QAction("Add desktop shortcut", m)
        shortcut.triggered.connect(self._desktop_shortcut)
        m.addAction(shortcut)

        start_menu = QAction("Add to Start menu", m)
        start_menu.triggered.connect(self._start_menu)
        m.addAction(start_menu)

        folder = QAction("Open widgets folder", m)
        folder.triggered.connect(self._open_folder)
        m.addAction(folder)

        m.addSeparator()
        quit_a = QAction("Quit", m)
        quit_a.triggered.connect(self._quit)
        m.addAction(quit_a)

        # The old menu may be the one whose action is running right now, so it
        # is retired with deleteLater rather than dropped on the spot.
        old, self._menu = self._menu, m
        self.setContextMenu(m)
        if old is not None:
            old.deleteLater()

    def _fill_presets(self, menu: QMenu) -> None:
        menu.clear()
        board = self.board
        for preset in board.state.presets:
            a = QAction(preset.name, menu, checkable=True)
            a.setChecked(board.preset_in_use(preset))
            a.triggered.connect(lambda _c, p=preset: self._apply_preset(p))
            menu.addAction(a)
        if not board.state.presets:
            menu.addAction("No presets yet").setEnabled(False)
        menu.addSeparator()
        save = QAction("Save layout as a preset", menu)
        save.setEnabled(bool(board.cards))
        save.triggered.connect(self._save_preset)
        menu.addAction(save)
        manage = QAction("Manage presets…", menu)
        manage.triggered.connect(lambda: self.show_window("presets"))
        menu.addAction(manage)

    # ------------------------------------------------------------------ #
    def _add(self, kind: str, size: str) -> None:
        # On the display the pointer is on: that is where the person picking
        # from the menu is looking.
        at = QCursor.pos()
        here = displays.at(at.x(), at.y(), self.board.screens)
        card = self.board.add(kind, size, display=here.key)
        if card is not None:
            self.board.spotlight(card)

    def _apply_preset(self, preset) -> None:
        if self.board.apply_preset(preset) is None:
            return
        n = len(self.board.cards)
        self.showMessage("PC Widgets",
                         f"“{preset.name}” is on your desktop — "
                         f"{n} widget{'s' if n != 1 else ''}.", self.icon(), 3000)

    def _save_preset(self) -> None:
        from .ui.app import waiting_note
        preset = self.board.save_preset()
        if preset is None:
            return
        note = waiting_note(self.board)
        self.showMessage("PC Widgets",
                         f"Saved as “{preset.name}”. Rename it in the app, "
                         "under Presets." + (f" {note}" if note else ""),
                         self.icon(), 4000)

    def _set_startup(self, on: bool) -> None:
        ok = startup.set_enabled(on)
        self.showMessage(
            "PC Widgets",
            ("Will start with Windows." if on else "Won't start with Windows.")
            if ok else "Couldn't update the Startup folder.",
            self.icon(), 4000)
        self.rebuild_menu()

    def _save_layout(self) -> None:
        """Write the arrangement on demand, and say so either way.

        The board saves itself, but a silent autosave gives you no way to check
        before shutting the machine down.
        """
        from .core import store
        ok = self.board.persist(force=True)
        self.showMessage(
            "PC Widgets",
            f"Layout saved — {len(self.board.cards)} widgets. "
            "It will come back exactly like this."
            if ok else f"Couldn't save the layout. See {store.log_path()}",
            self.icon(), 4000)

    def _desktop_shortcut(self) -> None:
        path = startup.create_desktop_shortcut()
        self.showMessage(
            "PC Widgets",
            f"Shortcut created: {path}" if path
            else "Couldn't create the desktop shortcut.",
            self.icon(), 4000)

    def _start_menu(self) -> None:
        path = startup.create_start_menu_shortcut()
        self.showMessage(
            "PC Widgets",
            "PC Widgets is in your Start menu." if path
            else "Couldn't add it to the Start menu.",
            self.icon(), 4000)

    def _open_folder(self) -> None:
        import os
        os.startfile(os.path.dirname(startup.app_link()))

    def _set_theme(self, key: str) -> None:
        self.board.set_theme(key)

    def _set_accent(self, key: str) -> None:
        self.board.set_accent(key)

    def _quit(self) -> None:
        self.remove_hotkey()
        if self._window is not None:
            self._window.hide()
        self.board.close_all()
        self.hide()
        QCoreApplication.instance().quit()

    # -- updates ------------------------------------------------------------ #
    def tell_news(self, quiet: bool) -> None:
        """Just after a start: if this copy is newer than what it last told
        about, open What's new, once. ``quiet`` leaves the keyboard where it
        is, for a start at sign-in. Behind a full-screen app it waits."""
        u = self.updater
        found = u.news(fresh=self.board.state.setup == "pending") if u is not None else []
        if not found:
            return
        if winapi.foreground_is_fullscreen():
            QTimer.singleShot(30_000, lambda: self.tell_news(True))
            return
        self.show_news(found, quiet)
        u.news_told()

    def show_news(self, found=None, quiet: bool = False) -> None:
        """What's new: ``found``, or from Settings this release's series."""
        from . import releases
        from .ui.whatsnew import WhatsNew
        from .version import VERSION
        if self._news is None:
            version = self.updater.current if self.updater is not None else VERSION
            self._news = WhatsNew(self.board, found or releases.lately(version), version, quiet)
            self._news.closed.connect(self._news_closed)
        self._news.open()

    def _news_closed(self) -> None:
        if self._news is not None:
            self._news.deleteLater()
            self._news = None

    def watch_updates(self, updater) -> None:
        """Keep the updater (widgets/core/updater.py) for Settings, and say
        once, here, when an update has downloaded."""
        self.updater = updater
        updater.changed.connect(self._update_changed)

    def _update_changed(self) -> None:
        u = self.updater
        if u is None or not u.tip_due():
            return
        u.tipped()
        QSystemTrayIcon.showMessage(
            self, f"PC Widgets {u.version} is ready",
            "It installs the next time PC Widgets starts. Click here to restart and update now.",
            self.icon(), 10000)
        self._tip_kind = "update"

    def showMessage(self, *args) -> None:
        """Any other balloon: clicking it mustn't start an update."""
        self._tip_kind = None
        super().showMessage(*args)

    def _tip_clicked(self) -> None:
        if self._tip_kind != "update" or self.updater is None:
            return
        self._tip_kind = None
        window = self._window is not None and self._window.isVisible()
        if self.updater.apply("window" if window else "background", manual=True):
            self._quit()

    # ------------------------------------------------------------------ #
    def install_hotkey(self, hotkey_id: int, mods: int, vk: int) -> bool:
        """RegisterHotKey needs a real HWND, so keep a hidden one alive.

        The window is titled so a second launch can find it with FindWindow,
        and the filter goes in whether or not the hotkey registers - another
        app holding Ctrl+Alt+W must not also stop the launcher opening the app.
        """
        self._hk_window = QWidget()
        self._hk_window.setWindowFlags(Qt.Tool | Qt.FramelessWindowHint)
        self._hk_window.setWindowTitle(winapi.CONTROL_TITLE)
        self._hk_window.resize(1, 1)
        self._hk_window.show()
        self._hk_window.hide()

        self._hk_id = hotkey_id
        ok = winapi.register_hotkey(int(self._hk_window.winId()), hotkey_id, mods, vk)
        self._hk_filter = _HotkeyFilter(
            hotkey_id, self.board.toggle_peek,
            winapi.register_message(winapi.SHOW_MESSAGE), self.show_window)
        self._hk_filter.more[hotkey_id + 1] = self.open_shelf
        self._hk_filter.on_paths = self.take_paths
        self.app.installNativeEventFilter(self._hk_filter)
        self._sync_shelf_key()
        self.board.prefs_changed.connect(self._sync_shelf_key)
        return ok

    def _sync_shelf_key(self) -> None:
        """Ctrl+Alt+S is taken only while the Shelf is on, and never where it
        types a letter."""
        if self._hk_window is None:
            return
        want = self.board.state.shelf_enabled and self.board.island is not None
        if want == self._shelf_key:
            return
        hwnd = int(self._hk_window.winId())
        if want:
            self._shelf_key = not winapi.altgr_types(VK_S) and winapi.register_hotkey(
                hwnd, self._hk_id + 1, winapi.MOD_CONTROL | winapi.MOD_ALT, VK_S)
        else:
            winapi.unregister_hotkey(hwnd, self._hk_id + 1)
            self._shelf_key = False

    # -- the Shelf ---------------------------------------------------------- #
    def open_shelf(self) -> None:
        if self.board.island is not None:
            self.board.island.summon()

    def take_paths(self, paths) -> None:
        """Files from Explorer's Send to menu."""
        island = self.board.island
        if island is None:
            self.showMessage("The Shelf is off",
                             "Turn it on in Settings › Shelf, then send the file again.",
                             self.icon(), 6000)
        elif not paths:
            island.summon()
        elif not island.receive(paths):
            self.showMessage("PC Widgets", "The Shelf couldn't find what was sent.",
                             self.icon(), 5000)

    def remove_hotkey(self) -> None:
        if self._hk_window is not None and self._hk_id:
            winapi.unregister_hotkey(int(self._hk_window.winId()), self._hk_id)
            if self._shelf_key:
                winapi.unregister_hotkey(int(self._hk_window.winId()), self._hk_id + 1)
                self._shelf_key = False
        if self._hk_filter is not None:
            self.app.removeNativeEventFilter(self._hk_filter)
