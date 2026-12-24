"""Glass Dock checks. Isolated state: never loads or writes the user's board.

    py -3.13 tools/dock_selftest.py --out _selftest/dock
    py -3.13 tools/dock_selftest.py --windows
    py -3.13 tools/dock_selftest.py --live

The default run puts nothing on screen: renders are offscreen grabs, and the
crash-guard test uses a tool window parked off every monitor, which has no
taskbar button either. --windows opens two ordinary test windows (they flash
in the taskbar) to check that real apps get buttons. --live shows the dock
itself and hides and restores the real taskbar.
"""
from __future__ import annotations
import argparse
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "0")
os.environ["PCWIDGETS_NO_AUDIO"] = "1"
os.environ["PCWIDGETS_NO_LIVE_WALLPAPER"] = "1"   # boards keep to the wallpaper files
os.environ["PCWIDGETS_NO_SHELF"] = "1"            # nor watch the real mouse for the Shelf

from PySide6.QtCore import QFileInfo, QObject, QPointF, QRect, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QImage, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QFileIconProvider, QWidget
from widgets.core import audio, dock_shell as shell, media, palette, paths, store, winapi
from widgets.core.glass import GlassBackdrop
from widgets.ui import dock as dockmod
from widgets.ui.dock import Entry, GlassDock, Snapshot, Watcher, paint_windows_logo

NOTEPAD = r"C:\Windows\System32\notepad.exe"


class TestBoard(QObject):
    prefs_changed = Signal()
    glass_changed = Signal()
    displays_changed = Signal()

    def __init__(self):
        super().__init__()
        self.state = store.BoardState()
        self.palette = palette.build()
        self.glass = GlassBackdrop()
        self.glass.refresh()
        # Liquid glass, as the board shows once its clear copy lands - waited
        # for, so every check draws the same glass rather than whichever won.
        self.glass.wait_clear()
        self.dock = None

    def set_dock(self, key, value):
        setattr(self.state, "dock_" + key, value)
        self.prefs_changed.emit()


def pump(app, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)


def fake_snapshot():
    """Running apps with real shell pictures, one with none at all, and a pin."""
    tasks = [shell.Task(101, "Untitled - Notepad", NOTEPAD),
             shell.Task(102, "notes.txt - Notepad", NOTEPAD, minimised=True),
             shell.Task(103, "Downloads", r"C:\Windows\explorer.exe",
                        "Microsoft.Windows.Explorer"),
             shell.Task(104, "Some tool", r"C:\Tools\tool.exe")]
    tasks += [shell.Task(200 + i, f"App {i}", rf"C:\Apps\app{i}.exe") for i in range(6)]
    snap = Snapshot(tasks=tasks, network="ethernet", speakers=(0.42, False),
                    battery=winapi.Battery(True, 76, False, 140))
    for t in tasks:
        snap.names[t.app] = {"exe:" + os.path.normcase(NOTEPAD): "Notepad"}.get(
            t.app, "File Explorer" if t.aumid else t.title)
    for key, name in ((shell.app_key("", NOTEPAD), NOTEPAD),
                      (shell.app_key("Microsoft.Windows.Explorer"),
                       "shell:AppsFolder\\Microsoft.Windows.Explorer")):
        snap.icons[key] = shell.shell_image(name, 32)
    return snap


def check_renders(out, board):
    shell.com_thread()
    dock = GlassDock(board, preview=True)
    snap = fake_snapshot()
    dock._snap = snap
    dock._fg = 101
    art = QImage(300, 300, QImage.Format_ARGB32_Premultiplied)
    art.fill(QColor("#d94f8a"))
    tracks = {"playing": media.NowPlaying(title="A song with a long title that should elide cleanly",
                                          artist="The artist", playing=True, available=True, art=art),
              "idle": media.NowPlaying()}
    count = 0
    for mode in ("glass", "solid"):
        board.state.dock_style = mode
        for theme in ("dark", "light"):
            board.palette = palette.build(theme)
            for side in ("left", "right"):
                board.state.dock_music_side = side
                for width in (560, 760, 1100):
                    for name, np in tracks.items():
                        dock._np = np
                        dock._listening = np.playing
                        dock._levels = (0.3, 0.75, 1.0, 0.6, 0.25)
                        dock.sync()
                        dock.resize(width, 64)
                        dock.invalidate()
                        pix = dock.grab()
                        assert not pix.isNull()
                        assert pix.save(str(out / f"{mode}-{theme}-{side}-{width}-{name}.png"))
                        count += 1
                        rects = [(i, r) for i, r, _ in dock._items]
                        cap = dock._capsule
                        for n, (ident, r) in enumerate(rects):
                            assert cap.contains(r), (width, side, ident, r, cap)
                            assert all(not r.intersects(o) for _, o in rects[n + 1:]), (width, ident)
                        music = next(r for i, r in rects if i == "music")
                        assert music.contains(dock._bars), (width, dock._bars, music)
                        idents = [i for i, _ in rects]
                        assert idents.count("start") == 1 and "clock" in idents
                        if width < 900:
                            assert "more" in idents, "a narrow dock keeps every app reachable"
    # Type and symbols in greyscale: ClearType on the transparent dock showed
    # as red and blue edges on every letter.
    board.state.dock_style, board.state.dock_color = "solid", "#202020"
    board.palette = palette.build("dark")
    dock.sync()
    dock.resize(1100, 64)
    dock.invalidate()
    img = dock.grab().toImage()
    for ident, r, _ in dock._items:
        if ident in ("tray", "quick", "clock"):
            spread = max(max(c.red(), c.green(), c.blue()) - min(c.red(), c.green(), c.blue())
                         for c in (img.pixelColor(x, y) for x in range(int(r.left()), int(r.right()))
                                   for y in range(int(r.top()), int(r.bottom()))))
            assert spread <= 8, f"colour fringes on {ident}: {spread}"
    board.state.dock_style, board.state.dock_color = "glass", ""
    dock.close()
    print(f"PASS: {count} renders; light/dark, glass/solid, music left/right, narrow to wide, "
          "playing and idle; buttons inside the glass and apart; type without colour fringes")


def check_neon(out, board):
    """The neon fits inside the window, runs at an even pace round the
    outline, moves when it should and only then, and is off by default."""
    import numpy as np
    assert store.BoardState().dock_neon is False
    dock = GlassDock(board, preview=True)
    dock._snap = fake_snapshot()
    board.state.dock_neon = True
    dock.sync()
    dock.resize(1000, 74)
    dock.invalidate()
    assert dock._capsule.top() == dockmod.NEON_TOP, "no room above the capsule for the glow"
    frame = lambda motion, t, colours=("#00e5ff", "#ff2bd6"), strength=100: dock._neon.frame(
        dock.size(), dock._capsule, dockmod.RADIUS, 1.0, list(colours), motion, strength, t)
    img = frame("static", 0.0)
    top = max(img.pixelColor(x, 0).alpha() for x in range(img.width()))
    assert top <= 12, f"the glow is cut off at the window's top edge ({top})"
    assert frame("static", 0.0) is frame("static", 2.0), "a still ring was drawn again"
    a, b = frame("circulate", 0.0), frame("circulate", dockmod.LAP_S / 4)
    assert a != b, "circulate did not move"
    f1, f2 = frame("fade", 0.0), frame("fade", dockmod.FADE_S / 2)
    assert f1.pixelColor(500, int(dock._capsule.top())).alpha() < \
        f2.pixelColor(500, int(dock._capsule.top())).alpha(), "fade did not brighten"
    cap = dock._capsule
    xs = np.linspace(cap.left() + 30, cap.right() - 30, 50)
    u = dockmod._perimeter(np, xs, np.full_like(xs, cap.top()), cap, 18.0)
    steps = np.diff(u)
    assert (steps > 0).all() and steps.max() / steps.min() < 1.01, "uneven pace along the edge"
    t0 = time.perf_counter()
    for i in range(20):
        frame("circulate", i * 0.033)
    ms = (time.perf_counter() - t0) / 20 * 1000
    for motion in ("static", "fade", "circulate"):
        board.state.dock_neon_motion = motion
        dock.invalidate()
        assert dock.grab().save(str(out / f"neon-{motion}.png"))
    board.state.dock_neon, board.state.dock_neon_motion = False, "circulate"
    dock.sync()
    assert dock._capsule.top() == dockmod.TOP
    dock.close()
    print(f"PASS: neon fits the window, keeps an even pace round the outline, circulates and "
          f"fades, holds still when static ({ms:.1f} ms a moving frame)")


def check_neon_bars(out, board):
    """The visualiser copies the neon outline when asked, and stays the accent
    by default."""
    from types import SimpleNamespace
    from widgets.core.board import Board
    assert store.BoardState().dock_bars == "default"
    fake = SimpleNamespace(state=store.BoardState(), persist=lambda: None,
                           prefs_changed=SimpleNamespace(emit=lambda: None))
    Board.set_dock(fake, "bars", "rainbow")
    assert fake.state.dock_bars == "default", "an unknown visualiser style was accepted"
    Board.set_dock(fake, "bars", "neon")
    assert fake.state.dock_bars == "neon", "the board refused the neon visualiser"
    cyber = ["#00e5ff", "#ff2bd6"]
    still = dockmod.neon_bars(cyber, "static", 0.0)
    assert still[0][0].name() == cyber[0] and still[-1][0].name() == cyber[1], \
        "still colours do not spread once across the bars"
    assert still == dockmod.neon_bars(cyber, "static", 4.0), "still bars changed over time"
    moved = dockmod.neon_bars(cyber, "circulate", dockmod.LAP_S / 4)
    assert [c.name() for c, _ in moved] != [c.name() for c, _ in
                                            dockmod.neon_bars(cyber, "circulate", 0.0)], \
        "circulating colours did not move"
    comet = [v for _, v in dockmod.neon_bars(["#00e5ff"], "circulate", 1.3)]
    assert min(comet) >= 0.35 and max(comet) - min(comet) > 0.15, f"no comet, or a bar vanished {comet}"
    dim = dockmod.neon_bars(cyber, "fade", 0.0)[0][1]
    bright = dockmod.neon_bars(cyber, "fade", dockmod.FADE_S / 2)[0][1]
    assert dim < bright, "fading bars did not brighten"

    dock = GlassDock(board, preview=True)
    dock._snap = fake_snapshot()
    art = QImage(300, 300, QImage.Format_ARGB32_Premultiplied)
    art.fill(QColor("#d94f8a"))
    dock._np = media.NowPlaying(title="A song", artist="The artist", playing=True,
                                available=True, art=art)
    dock._listening = True
    dock._levels = (0.3, 0.75, 1.0, 0.6, 0.25)
    board.palette = palette.build("dark")
    board.state.dock_neon_colors, board.state.dock_neon_motion = cyber, "static"

    def bars_crop(name):
        dock.sync()
        dock.resize(1000, 64)
        dock.invalidate()
        img = dock.grab().toImage()
        r = dock._bars.toAlignedRect().adjusted(-8, -8, 8, 8)
        crop = img.copy(r)
        crop.scaled(crop.width() * 6, crop.height() * 6, Qt.IgnoreAspectRatio,
                    Qt.FastTransformation).save(str(out / f"bars-{name}.png"))
        return img, dock._bars

    img, bars = bars_crop("default")
    accent = QColor(board.palette.accent)
    mid = img.pixelColor(int(bars.center().x()), int(bars.center().y()))
    assert abs(mid.hue() - accent.hue()) <= 12 or accent.saturation() < 30, \
        f"default bars are not the accent ({mid.name()} vs {accent.name()})"
    board.state.dock_bars = "neon"
    img, bars = bars_crop("neon-static")
    first = img.pixelColor(int(bars.left()) + 1, int(bars.center().y()) + 4)
    last = img.pixelColor(int(bars.right()) - 2, int(bars.center().y()) + 4)
    assert first.blue() > first.red() and last.red() > last.green(), \
        f"neon bars are not cyan to magenta ({first.name()}, {last.name()})"
    for motion, colours in (("circulate", ["#00e5ff"]), ("circulate", ["#21ffb2", "#00c3ff", "#9d4bff"])):
        board.state.dock_neon_colors, board.state.dock_neon_motion = colours, motion
        bars_crop(f"neon-{motion}-{len(colours)}")
    assert dock._bars_moving(), "circulating neon bars would not be redrawn"
    dock._listening = False
    bars_crop("neon-paused")
    board.state.dock_bars, board.state.dock_neon_colors = "default", cyber
    board.state.dock_neon_motion = "circulate"
    assert not dock._bars_moving()
    dock.close()
    print("PASS: the visualiser is the accent by default; Neon copies the outline's colours, "
          "spreads them still, runs them circulating (a comet that never drops a bar), fades, "
          "and dims while paused")


def check_row_animation(app, out, board):
    """A new app opens into the row - its slot widening from nothing, the icon
    growing in - and a closed one closes out where it stood, instead of the
    row jumping in one frame. Offscreen; frames saved as a strip."""
    from dataclasses import replace
    board.palette = palette.build("dark")
    board.state.dock_style = "glass"
    dock = GlassDock(board, preview=True)
    dock.setAttribute(Qt.WA_DontShowOnScreen)
    snap = fake_snapshot()
    dock._snap = snap
    dock._np = media.NowPlaying()
    dock.sync()
    dock.resize(1100, 64)
    dock.show()
    dock._animate_rows = True
    pump(app, 0.05)
    key = "app:" + shell.app_key("", r"C:\Apps\new.exe")
    rect = lambda ident: next((r for i, r, _ in dock._items if i == ident), None)
    clock_before = rect("clock").x()
    frames = []

    def change(tasks):
        dock._snap = replace(snap, tasks=tasks)
        dock._rebuild()
        dock._relayout()
        dock.invalidate()

    change(snap.tasks + [shell.Task(300, "New app", r"C:\Apps\new.exe")])
    assert rect(key) is not None and rect(key).width() <= 1, "the new app arrived at full width"
    frames.append(dock.grab())
    widths = []
    end = time.monotonic() + dockmod.ROW_MS / 1000 * 0.5
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.005)
    widths.append(rect(key).width())
    frames.append(dock.grab())
    pump(app, dockmod.ROW_MS / 1000 + 0.2)
    frames.append(dock.grab())
    plate = round(dockmod.PLATE * dock._s)
    assert 1 < widths[0] < plate, f"no in-between width halfway ({widths[0]})"
    assert rect(key).width() == plate and not dock._fading, "did not settle at full width"
    assert rect("clock").x() > clock_before, "the row did not make room"

    t0 = time.perf_counter()
    for _ in range(10):
        dock._static = None
        dock._render()
    ms = (time.perf_counter() - t0) / 10 * 1000

    change(snap.tasks)
    end = time.monotonic() + dockmod.ROW_MS / 1000 * 0.5
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.005)
    closing = rect(key)
    assert closing is not None and 1 < closing.width() < plate, "the closed app vanished at once"
    hit = dock._hit(closing.center())
    assert hit is None or hit[0] != key, "a closing app could still be clicked"
    frames.append(dock.grab())
    pump(app, dockmod.ROW_MS / 1000 + 0.2)
    assert rect(key) is None and not dock._fading, "the closed app's slot stayed"
    assert abs(rect("clock").x() - clock_before) <= 1, "the row did not close up again"
    frames.append(dock.grab())
    dock.close()

    strip = QImage(frames[0].width(), sum(f.height() for f in frames), QImage.Format_ARGB32)
    strip.fill(QColor("#202024"))
    p = QPainter(strip)
    for n, f in enumerate(frames):
        p.drawPixmap(0, n * f.height(), f)
    p.end()
    assert strip.save(str(out / "row-animation.png"))
    print(f"PASS: a new app opens into the row and a closed one closes out, in between frames "
          f"and settling exactly; closing ones can't be clicked ({ms:.1f} ms a frame)")


def count_bends(glass):
    """Wraps the glass's bend to record each one: (width, height, step)."""
    bends, real = [], glass.bend

    def counted(sx, sy, w, h, radius, step=None, part=None):
        bends.append((w, h, step))
        return real(sx, sy, w, h, radius, step, part)
    glass.bend = counted
    return bends


def check_magnify(app, out, board):
    """The row swells round the pointer: the button under it largest and
    exactly where it was, its neighbours less, nothing overlapping or leaving
    the capsule or the window; raised icons take clicks and the air beside
    them doesn't; it settles back to the very same picture. Offscreen; a strip
    of the steps is saved."""
    from types import SimpleNamespace
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QMouseEvent
    from widgets.core.board import Board
    fake = SimpleNamespace(state=store.BoardState(), persist=lambda: None,
                           prefs_changed=SimpleNamespace(emit=lambda: None))
    for given, kept in ((150, 150), (900, 200), (5, 120), ("wide", 120)):
        Board.set_dock(fake, "magnify_size", given)
        assert fake.state.dock_magnify_size == kept, (given, fake.state.dock_magnify_size)
    Board.set_dock(fake, "magnify", 0)
    assert fake.state.dock_magnify is False

    from widgets.ui.theme import Slider
    slider, picked = Slider(120, 200, 5), []
    slider.changed.connect(picked.append)
    slider.set_current(160)
    assert slider.value == 160 and not picked, "showing a value set it again"

    def press(kind, x):
        at = QPointF(x, 14)
        app.sendEvent(slider, QMouseEvent(kind, at, at, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))

    press(QEvent.MouseButtonPress, slider.width() / 2 + 1)
    assert picked == [], "a press where the knob already is changed it"
    for x in range(int(slider.width() / 2), slider.width() + 40, 3):
        press(QEvent.MouseMove, x)
    assert picked == [165, 170, 175, 180, 185, 190, 195, 200], picked
    press(QEvent.MouseMove, -50)
    assert picked[-1] == 120

    board.palette = palette.build("dark")
    state = board.state
    state.dock_style, state.dock_magnify = "glass", True
    state.dock_neon_motion = "static"           # running round, no two pictures match
    motion, minute = dockmod.winapi.animations_enabled, dockmod._time
    dockmod._time = lambda: "12:34 PM"          # nor if the clock moves on meanwhile
    dockmod.winapi.animations_enabled = lambda: True
    dock = GlassDock(board, preview=True)
    dock._can_magnify = True
    dock.setAttribute(Qt.WA_DontShowOnScreen)
    snap = fake_snapshot()
    for key, image in list(snap.icons.items()):
        snap.large[key] = image.scaled(64, 64, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    dock._snap, dock._fg = snap, 101
    dock._np = media.NowPlaying()
    frames, times = [], []

    def move(x, y):
        at = QPointF(x, y)
        app.sendEvent(dock, QMouseEvent(QEvent.MouseMove, at, at, Qt.NoButton, Qt.NoButton,
                                        Qt.NoModifier))

    def leave():
        app.sendEvent(dock, QEvent(QEvent.Leave))

    def settle():
        end = time.monotonic() + 2.0
        while dock._swell_tick.isActive() and time.monotonic() < end:
            app.processEvents()
            time.sleep(0.002)
        assert not dock._swell_tick.isActive(), "still working with the pointer at rest"

    try:
        for size in (120, 160, 200):
            for neon in (False, True):
                state.dock_magnify_size, state.dock_neon = size, neon
                dock._limit = 1400
                dock.sync()
                dock.resize(1100, round(dock._top() + dockmod.WINDOW_H - dockmod.TOP))
                dock.show()
                pump(app, 0.05)
                rest = {i: QRectF(r) for i, r, _ in dock._items}
                capsule, before = QRectF(dock._capsule), dock.grab().toImage()
                row = [i for i in rest if dockmod._in_row(i)]
                middle = capsule.center().y()
                y0 = dock._capsule.top() + 26
                ends = set()
                for ident in row:
                    x = rest[ident].center().x()
                    move(x, y0)
                    settle()
                    now = {i: r for i, r, _ in dock._items}
                    assert dock._hover == ident, (ident, dock._hover)
                    assert max(dock._scale, key=dock._scale.get) == ident
                    assert abs(dock._scale[ident] - size / 100) < 0.01, dock._scale[ident]
                    assert abs(now[ident].center().x() - x) < 0.6, "the button left the pointer"
                    rects = sorted(now.values(), key=lambda r: r.left())
                    assert all(a.right() <= b.left() + 0.6 for a, b in zip(rects, rects[1:]))
                    icons = [(r.center().x() - 16 * dock._scale[i], r.center().x() + 16 * dock._scale[i])
                             for i, r, _ in dock._items if i in dock._scale]
                    assert all(a[1] < b[0] for a, b in zip(icons, icons[1:])), "icons overlap"
                    cap = dock._capsule
                    assert cap.left() >= dockmod.SIDE and cap.right() <= dock.width() - dockmod.SIDE
                    assert rects[0].left() >= cap.left() and rects[-1].right() <= cap.right()
                    top = dock._raised(ident, now[ident]).top()
                    assert top >= 1, f"the icon is cut off at the top ({top})"
                    if ident in row[3:-3]:
                        ends.add((cap.left(), cap.right()))
                assert len(ends) == 1, f"the dock's ends moved as the pointer ran along it: {ends}"
                ident = row[5]
                move(rest[ident].center().x(), y0)
                settle()
                frames.append(dock.grab().toImage())
                if neon and size > 120:
                    r = next(r for i, r, _ in dock._items if i == ident)
                    c = frames[-1].pixelColor(round(r.center().x()) - 11, round(dock._capsule.top()) + 1)
                    tile = frames[-1].pixelColor(round(r.center().x()) - 11, round(dock._capsule.top()) + 8)
                    assert max(abs(c.red() - tile.red()), abs(c.green() - tile.green()),
                               abs(c.blue() - tile.blue())) < 12, "the neon crosses a raised icon"
                if size == 200:
                    img = frames[-1]
                    r = next(r for i, r, _ in dock._items if i == ident)
                    up = dock._raised(ident, r)
                    corner = QPointF(up.left() + 1, up.top() + 1)
                    assert corner.y() < dock._capsule.top() - 10
                    assert img.pixelColor(int(corner.x()), int(corner.y()) + 1).alpha() >= 1, \
                        "a click in a raised icon's corner would go through the dock"
                    assert dock._hit(corner)[0] == ident
                    move(corner.x(), corner.y())
                    assert dock._over_row, "the top of a raised icon let the pointer go"
                    if not neon:
                        assert img.pixelColor(int(dock._capsule.left()) + 30, 2).alpha() == 0, \
                            "the air above the dock would take clicks"
                    assert dock.holds(int(corner.x()) + dock.x() + 1, int(corner.y()) + dock.y() + 1)
                    assert not dock.holds(dock.x() + 1, dock.y() + 1)
                # In over the music: the row settles, to the pixel.
                move(rest["music"].center().x(), y0)
                settle()
                leave()
                settle()
                pump(app, 0.05)
                assert not dock._scale and dock._capsule == capsule
                assert {i: r for i, r, _ in dock._items} == rest
                assert dock.grab().toImage() == before, "it didn't settle back to what it was"

        # Halfway in, and a pointer that comes back at the other end: no jump.
        state.dock_magnify_size, state.dock_neon = 200, False
        dock.sync()
        first, last = row[1], row[-2]
        move(rest[first].center().x(), y0)
        seen = []
        end = time.monotonic() + 0.4
        while time.monotonic() < end:
            app.processEvents()
            seen.append(max(dock._scale.values(), default=1.0))
            time.sleep(0.004)
        assert any(1.15 < v < 1.8 for v in seen), "it appeared at full size"
        assert seen == sorted(seen), "it didn't grow steadily"
        leave()
        pump(app, 0.03)
        at = dock._bent[1]
        move(rest[last].center().x(), y0)
        dock._swell_step()
        assert abs(dock._bent[1] - at) < abs(dock._bent[1] - rest[last].center().x()), "it jumped"
        settle()
        assert max(dock._scale, key=dock._scale.get) == last

        # The picture behind it keeps still while the dock's ends move over it:
        # what is inside, past an end's own bend, is the same in every frame.
        import numpy as np
        settle()

        def glass():
            img = QImage(dock.size(), QImage.Format_RGB32)
            img.fill(QColor("black"))
            q = QPainter(img)
            dockmod.paint_material(q, dock._capsule, dock._s, dock.board.palette, dock.board,
                                   QColor(0, 0, 0), QRectF(dock.rect()), dock.x(), dock.y(),
                                   owner=dock, source=dock._through,
                                   span=(dockmod.SIDE, dock.width() - dockmod.SIDE))
            q.end()
            return np.frombuffer(img.constBits(), np.uint8).reshape(
                img.height(), img.width(), 4)[..., :3].astype(int).copy()

        for ident in (row[0], row[-1]):
            for deep, allowed in ((58, 0), (30, 24)):
                shots, caps = [], []
                for i in range(24):
                    dock._rise = 1.0
                    dock._point = rest[ident].left() + rest[ident].width() * i / 23
                    dock._bend_row()
                    shots.append(glass())
                    caps.append(dock._capsule)
                assert len({(c.left(), c.right()) for c in caps}) > 5, "its ends never moved"
                a = round(max(c.left() for c in caps)) + deep
                b = round(min(c.right() for c in caps)) - deep
                inside = slice(round(caps[0].top()) + 3, round(caps[0].bottom()) - 3)
                worst = max(int(abs(f[inside, a:b] - shots[0][inside, a:b]).max()) for f in shots)
                assert shots[0][inside, a:b].std() > 2, "nothing behind the glass to see move"
                assert worst <= allowed, f"the picture behind moved with the dock's end ({worst}, {deep})"

        # Over a window, an end is bent from the capture of it, though the pane
        # that end is cut from reaches past what was captured.
        from widgets.core import behind
        strip = QRect(100, 900, 1016, 80)
        planes = np.zeros((3, 40, 508), np.uint8)
        planes[0] = planes[2] = 255
        seen = SimpleNamespace(rect=strip, planes=planes, bent={}, generation=1,
                               holds=lambda x, y, w, h: strip.contains(QRect(x, y, w, h)))
        over = behind.LiveGlass(SimpleNamespace(patch=seen, base=board.glass, want=lambda key: None))
        end = over.bend(60, 910, 1000, 52, 12, step=1, part=(944, 1000))
        assert end.width() == 56 and end.pixelColor(28, 26) == QColor(255, 0, 255), \
            "the dock's end showed the wallpaper over a window"

        # What a frame costs: running along the row, and while the ends move.
        def cost(step):
            spent = []
            for i in range(60):
                t0 = time.perf_counter()
                step(i)
                dock._bend_row()
                dock._static = None
                dock._render()
                spent.append((time.perf_counter() - t0) * 1000)
            return sorted(spent)[len(spent) // 2]

        dock._swell_tick.start()
        a, b = rest[row[3]].center().x(), rest[row[-4]].center().x()

        def along(i):
            dock._point = a + (b - a) * i / 60

        def swelling(i):
            dock._rise = i / 60
            dock._base = None

        running, growing = cost(along), cost(swelling)
        dock._settle_row()
        assert not dock._scale
        # Off, and in the set-up's preview, nothing moves.
        state.dock_magnify = False
        dock.sync()
        assert dock._top() == dockmod.TOP
        move(rest[row[4]].center().x(), y0)
        assert not dock._swell_tick.isActive() and not dock._scale
    finally:
        dockmod.winapi.animations_enabled, dockmod._time = motion, minute
        dock.close()
        state.dock_magnify, state.dock_magnify_size, state.dock_neon = True, 160, False
        state.dock_neon_motion = "circulate"
    strip = QImage(1100, sum(f.height() for f in frames), QImage.Format_RGB32)
    strip.fill(QColor("#5b6b80"))
    p = QPainter(strip)
    y = 0
    for f in frames:
        p.drawImage(0, y, f)
        y += f.height()
    p.end()
    assert strip.save(str(out / "magnify.png"))
    print(f"PASS: the row swells round the pointer at every size - largest under it and still "
          f"under it, nothing overlapping, the dock's ends still as it runs along, the picture behind still as they move - raised icons "
          f"take clicks and the air beside them doesn't, and it settles back to the pixel "
          f"({running:.1f} ms a frame along the row, {growing:.1f} as it swells)")


def check_liquid(app, out):
    """The dock's glass is liquid, as the cards' is: bent once for where it
    rests and drawn again from that - a hover, a redraw - with its lit rim.
    While the row grows it's bent on the coarse grid, a handful of widths
    rounded up, and in full once it settles. Offscreen; renders saved."""
    from dataclasses import replace
    b = TestBoard()
    if not b.glass.ready:
        print("PASS: liquid glass skipped - no clear copy of the desktop (no numpy?)")
        return
    from widgets.core import lens
    b.palette = palette.build("dark")
    b.state.dock_style = "glass"
    bends = count_bends(b.glass)
    dock = GlassDock(b, preview=True)
    dock.setAttribute(Qt.WA_DontShowOnScreen)
    snap = fake_snapshot()
    dock._snap = snap
    dock._np = media.NowPlaying()
    dock.sync()
    dock.resize(1100, 64)
    dock.move(420, 700)
    bends.clear()
    dock.show()
    pump(app, 0.05)
    for theme in ("dark", "light"):
        b.palette = palette.build(theme)
        dock.invalidate()
        assert dock.grab().save(str(out / f"liquid-{theme}.png"))
    assert dock._liquid is not None and dock._liquid[0][1] == b.glass.generation, \
        "the dock's glass isn't liquid"
    cap = dock._capsule
    assert len(bends) == 1 and bends[0] == (round(cap.width()), round(cap.height()), None), \
        f"two looks at the same spot bent it {len(bends)} times: {bends}"
    for _ in range(3):
        dock._hover = "start"
        dock.invalidate()
        dock.grab()
        dock._hover = ""
    assert len(bends) == 1, f"a hover bent the glass again ({len(bends)} bends)"

    # The row grows: coarse and rounded up while it moves, in full when it stops.
    dock._animate_rows = True
    bends.clear()
    dock._snap = replace(snap, tasks=snap.tasks + [shell.Task(300, "New app", r"C:\Apps\new.exe")])
    dock._rebuild()
    dock._relayout()
    dock.invalidate()
    end = time.monotonic() + dockmod.ROW_MS / 1000 + 0.25
    while time.monotonic() < end:
        app.processEvents()
        dock.grab()
        time.sleep(0.005)
    growing = [bd for bd in bends[:-1]]
    cap = dock._capsule
    assert growing and all(step for _w, _h, step in growing), \
        f"the growing capsule was bent in full: {growing}"
    # It stays centred as it grows, so it moves every frame and is bent again -
    # cheaply, on the coarse grid - but for only a few widths, each of whose
    # field is worked out once.
    widths = {w for w, _h, _s in growing}
    assert all(w % 16 == 0 for w in widths), "a growing width wasn't rounded up"
    assert len(widths) <= 6, f"{len(widths)} widths worked out while the row grew"
    assert bends[-1] == (round(cap.width()), round(cap.height()), None), \
        f"it wasn't bent in full when it settled: {bends[-1]}"
    dock.close()
    from widgets.core.card import DRAG_STEP

    def best(step):
        ms = []
        for _ in range(7):
            t0 = time.perf_counter()
            lens.bend(b.glass.clear, 2, b.glass.clear_origin, 420, 700, round(cap.width()),
                      round(cap.height()), dockmod.RADIUS, step)
            ms.append((time.perf_counter() - t0) * 1000)
        return min(ms)
    full, coarse = best(lens.STEP), best(DRAG_STEP)
    assert coarse < 3.0, f"a coarse bend of the dock takes {coarse:.1f} ms, too long for 200 Hz"
    print(f"PASS: the dock's glass is liquid with its lit rim, bent once where it rests "
          f"({full:.1f} ms) and not again for a hover; while the row grew, {len(growing)} coarse "
          f"bends ({coarse:.1f} ms each) over {len(widths)} widths, then one in full")


def check_previews(app, out):
    """Hovering an app with windows raises live previews of them after a
    moment, one card each, laid out without overlap above its button; moving
    off lets them go; a pinned app with none keeps its tooltip. The windows
    previewed are tool windows parked off every monitor, and the dock and its
    panel are never mapped: nothing reaches the screen."""
    from unittest.mock import patch
    from widgets.ui.dock_previews import WindowPreviews
    sources = []
    for i, (w, h) in enumerate(((800, 500), (400, 600))):
        src = QWidget(None, Qt.Tool | Qt.FramelessWindowHint)
        src.setAttribute(Qt.WA_ShowWithoutActivating)
        src.setGeometry(-32000 + i * 1000, -32000, w, h)
        src.show()
        sources.append(src)
    pump(app, 0.1)
    from widgets.ui import dock_previews as dp
    b = TestBoard()
    b.state.dock_replace_taskbar = False
    with patch.object(GlassDock, "_poll"), patch.object(Watcher, "start"), \
            patch.object(shell, "WindowEvents"), patch.object(shell.WorkArea, "reserve"), \
            patch.object(winapi, "fullscreen_monitor", lambda: None), \
            patch.object(shell, "maximised_on", lambda hwnds, monitor: False), \
            patch.object(WindowPreviews, "offscreen", True):
        dock = GlassDock(b)
        dock.setAttribute(Qt.WA_DontShowOnScreen)
        try:
            b.set_dock("enabled", True)
            tasks = [shell.Task(int(s.winId()), f"Preview test {n}", r"C:\Apps\preview.exe")
                     for n, s in enumerate(sources)]
            dock._snap = Snapshot(tasks=tasks, taskbar_pins=[NOTEPAD])
            dock._rebuild()
            dock._row_key = None
            dock._place()
            app_hit = next(item for item in dock._items
                           if item[0].startswith("app:") and item[2].windows)
            pin_hit = next(item for item in dock._items
                           if item[0].startswith("app:") and not item[2].windows)
            assert dock._tip(app_hit) == "", "an app with windows still shows a tooltip"
            assert dock._tip(pin_hit), "a pinned app with no windows lost its tooltip"

            dock._hover = app_hit[0]
            bends = count_bends(b.glass)
            dock._hover_previews(app_hit)
            pump(app, dockmod.PEEK_MS / 1000 * 0.5)
            assert not dock._previews_up(), "previews rose before the hover delay"
            # It rises: shorter than it will be, its bottom edge already in
            # place, its content partly faded in.
            end = time.monotonic() + dockmod.PEEK_MS / 1000 * 0.5 + dp.SHOW_MS / 1000 * 0.4
            while time.monotonic() < end:
                app.processEvents()
                time.sleep(0.005)
            assert dock._previews_up(), "previews did not rise on hover"
            panel = dock._previews
            final = panel._target
            mid, mid_alpha = panel.geometry(), panel._alpha
            assert final.height() > mid.height() and abs(mid.bottom() - final.bottom()) <= 1 \
                and 0.0 < mid_alpha < 1.0, f"no rise: {mid} -> {final}, alpha {mid_alpha:.2f}"
            pump(app, dp.SHOW_MS / 1000 + 0.1)
            assert panel.geometry() == final and panel._alpha == 1.0, "did not settle"
            if b.glass.ready:
                # Liquid, the whole panel bent once for where it ends up and
                # drawn there as it unfolds - not once per frame of growing.
                mine = [bd for bd in bends if bd[:2] == (final.width(), final.height())]
                others = [bd for bd in bends if bd[:2] != (final.width(), final.height())
                          and bd[1] == final.height()]
                assert panel._liquid is not None and len(mine) == 1 and not others, \
                    f"the previews' glass was bent {len(mine)} times as it rose: {bends}"
            ex = shell.u.GetWindowLongPtrW(int(panel.winId()), -20)
            assert not ex & 0x80000, "the panel is layered: the compositor draws no thumbnails there"
            assert len(panel.cards) == 2 and all(c.picture is not None for c in panel.cards), \
                "a window's live thumbnail did not register"
            for c, src in zip(panel.cards, sources):
                sw, sh = c.picture.size()
                assert (sw, sh) == (src.width(), src.height()), f"source size {sw}x{sh}"
                assert abs(c.thumb.width() / c.thumb.height() - sw / sh) < 0.05, "picture stretched"
                assert c.rect.contains(c.thumb) and c.rect.contains(c.close), "spills off its card"
            a, z = panel.cards
            assert not a.rect.intersects(z.rect), "cards overlap"
            cx = dock.x() + app_hit[1].center().x()
            assert abs(panel.geometry().center().x() - cx) <= 2 or panel.x() <= 8 or \
                panel.geometry().right() >= app.primaryScreen().geometry().right() - 8, \
                "not centred over its button"
            assert panel.geometry().bottom() < dock.y() + dock._capsule.top(), "not above the dock"
            panel.grab().save(str(out / "previews.png"))

            # Neon on: an outline window behind the panel, glowing just past
            # its edge, Windows' own border off; off again, both back.
            assert panel.halo is None or not panel.halo.isVisible(), "an outline with neon off"
            b.state.dock_neon = True
            panel._frame(panel.geometry(), 1.0)
            halo = panel.halo
            m = round(dp.HALO * dock._s)
            assert halo is not None and halo.isVisible() and \
                halo.geometry() == panel.geometry().adjusted(-m, -m, m, m), "no outline round the panel"
            ring = halo.frame()
            glow = ring.pixelColor(m - 3, halo.height() // 2).alpha()
            far = ring.pixelColor(1, halo.height() // 2).alpha()
            assert glow > 40 and glow > far, f"no glow beside the panel's edge ({glow}, {far})"
            assert not panel._border, "Windows' border still drawn over the neon"
            assert not shell.u.GetWindowLongPtrW(int(panel.winId()), -20) & 0x80000, \
                "the panel turned layered"
            halo.grab().save(str(out / "previews-neon.png"))
            b.state.dock_neon = False
            panel._frame(panel.geometry(), 1.0)
            assert not halo.isVisible() and panel._border, "the outline stayed with neon off"

            # Along to another app: the panel glides there, its cards fading in.
            before = panel.geometry()
            other = shell.Task(int(sources[1].winId()), "Other", r"C:\Apps\other.exe")
            fake = Entry("other", "Other", [other])
            panel.show_for("app:other", fake, before.center().x() + 300, dock.y() + dock._capsule.top())
            end = time.monotonic() + dp.MOVE_MS / 1000 * 0.4
            while time.monotonic() < end:
                app.processEvents()
                time.sleep(0.005)
            glide = panel.geometry()
            assert glide != before and glide != panel._target and panel._alpha < 1.0, \
                f"jumped instead of gliding ({before} -> {glide} -> {panel._target})"
            pump(app, dp.MOVE_MS / 1000 + 0.1)
            assert panel.geometry() == panel._target, "did not settle on the other app"
            dock._hover = app_hit[0]
            dock._show_previews()
            pump(app, dp.MOVE_MS / 1000 + 0.1)

            dock._snap = Snapshot(tasks=tasks[:1], taskbar_pins=[NOTEPAD])
            dock._rebuild()
            dock._relayout()
            dock._refresh_previews()
            assert dock._previews_up() and len(panel.cards) == 1, "a closed window kept its card"

            # Away: it folds back down, fading, and only then goes.
            top_before = panel.geometry().top()
            dock._hover = ""
            dock._hover_previews(None)
            end = time.monotonic() + dockmod.UNPEEK_MS / 1000 + dp.HIDE_MS / 1000 * 0.6
            while time.monotonic() < end:
                app.processEvents()
                time.sleep(0.005)
            assert panel.isVisible() and not dock._previews_up() and \
                panel.geometry().top() > top_before, "did not fold down before going"
            pump(app, dp.HIDE_MS / 1000 + 0.15)
            assert not panel.isVisible() and not panel.cards, "previews stayed after leaving"
            dock._hover = pin_hit[0]
            dock._hover_previews(pin_hit)
            pump(app, dockmod.PEEK_MS / 1000 + 0.2)
            assert not dock._previews_up(), "a pinned app with no windows raised previews"
        finally:
            dock.close()
            for s in sources:
                s.close()
    print("PASS: hovering an app raises live previews of its windows after a moment, unlayered, "
          "one card each, unstretched and apart, above its button; they rise, glide to another "
          "app, follow a window closing and fold away; with neon on, a neon outline glows round "
          "them")


def check_music_menu(app, out):
    """A click on the music opens its menu - cover, track, progress, previous,
    play/pause, next, volume - rising like the previews; the buttons reach the
    player, the slider and wheel set the volume, the speaker mutes, and a click
    outside or on the music again closes it. The speakers and the player are
    stand-ins: the real volume and music are never touched."""
    from unittest.mock import patch
    from PySide6.QtCore import QPoint
    from PySide6.QtTest import QTest
    from widgets.ui import dock_panel as dpn
    from widgets.ui.dock_music import MusicPanel

    class Speakers:
        def __init__(self):
            self.level, self.muted, self.sets = 0.5, False, []

        def read(self):
            return self.level, self.muted

        def set_level(self, level):
            self.level = level
            self.sets.append(level)
            return True

        def set_muted(self, muted):
            self.muted = muted
            return True

        def close(self):
            pass

    speakers = Speakers()
    calls = []
    clicks = {"down": False, "at": (0, 0, True)}
    art = QImage(300, 300, QImage.Format_ARGB32_Premultiplied)
    art.fill(QColor("#d94f8a"))
    playing = media.NowPlaying(title="A song with a long title that should elide cleanly",
                               artist="The artist", album="The album", source="Spotify",
                               playing=True, available=True, art=art, position=42.0,
                               duration=215.0)
    b = TestBoard()
    b.state.dock_replace_taskbar = False
    with patch.object(GlassDock, "_poll"), patch.object(Watcher, "start"), \
            patch.object(shell, "WindowEvents"), patch.object(shell.WorkArea, "reserve"), \
            patch.object(winapi, "fullscreen_monitor", lambda: None), \
            patch.object(shell, "maximised_on", lambda hwnds, monitor: False), \
            patch.object(MusicPanel, "offscreen", True), \
            patch.object(shell, "Speakers", lambda: speakers), \
            patch.object(shell, "buttons_down", lambda: clicks["down"]), \
            patch.object(shell, "cursor", lambda: clicks["at"]), \
            patch.object(media, "play_pause", lambda: calls.append("play")), \
            patch.object(media, "next_track", lambda: calls.append("next")), \
            patch.object(media, "prev_track", lambda: calls.append("prev")):
        dock = GlassDock(b)
        dock.setAttribute(Qt.WA_DontShowOnScreen)
        try:
            b.set_dock("enabled", True)
            dock._np, dock._live = playing, (playing, time.monotonic())
            music = next(item for item in dock._items if item[0] == "music")
            bends = count_bends(b.glass)
            dock._click(*music)
            panel = dock._music
            assert panel is not None and panel.up, "the click did not open the menu"
            assert calls == [], "the click still played or paused the track"
            # See-through like the dock: it slides up as it fades in.
            assert panel.testAttribute(Qt.WA_TranslucentBackground), "the menu is opaque"
            end = time.monotonic() + dpn.SHOW_MS / 1000 * 0.4
            while time.monotonic() < end:
                app.processEvents()
                time.sleep(0.005)
            assert panel.geometry().y() > panel._target.y() and 0.0 < panel._alpha < 1.0, \
                "the menu did not slide up fading in"
            pump(app, dpn.SHOW_MS / 1000 + 0.1)
            assert panel.geometry() == panel._target and panel._alpha == 1.0
            if b.glass.ready:
                # Liquid like the dock, its glass bent once for where it rests,
                # not at every step of the rise.
                size = (round(panel._capsule.width()), round(panel._capsule.height()))
                mine = [bd for bd in bends if bd[:2] == size]
                assert panel._liquid is not None and len(mine) == 1, \
                    f"the menu's glass was bent {len(mine)} times as it rose"
            cap = panel.capsule_on_screen()
            assert cap.bottom() < dock.y() + dock._capsule.top(), "not above the dock"
            assert abs(cap.center().x() - (dock.x() + music[1].center().x())) <= 2 or \
                cap.left() <= 8, "not over the music"
            assert panel._capsule.width() <= 270 * dock._s and panel._capsule.height() <= 160 * dock._s, \
                f"not compact: {panel._capsule}"
            rects = [panel._art_rect, panel._bar] + [panel._rects[k] for k in
                                                     ("prev", "play", "next", "mute", "volume")]
            for n, r in enumerate(rects):
                assert panel._capsule.contains(r), f"control {n} spills out of the menu"
                assert all(not r.intersects(o) for o in rects[n + 1:]), f"control {n} overlaps"
            # The dock's own corners: the capsule's corner pixel is clear,
            # as the dock's squircle leaves it, and its edge midpoints are not.
            img = panel.grab().toImage()
            c = panel._capsule
            corner = img.pixelColor(int(c.left()) + 1, int(c.top()) + 1).alpha()
            edge = img.pixelColor(int(c.center().x()), int(c.top()) + 2).alpha()
            assert corner < edge, f"corners not rounded like the dock's ({corner}, {edge})"

            def centre(name):
                c = panel._rects[name].center()
                return QPoint(round(c.x() + panel._offset.x()), round(c.y() + panel._offset.y()))
            QTest.mouseClick(panel, Qt.LeftButton, Qt.NoModifier, centre("play"))
            assert calls == ["play"] and not panel._playing(playing), \
                "play/pause did not reach the player, or the button did not flip at once"
            QTest.mouseClick(panel, Qt.LeftButton, Qt.NoModifier, centre("next"))
            QTest.mouseClick(panel, Qt.LeftButton, Qt.NoModifier, centre("prev"))
            assert calls == ["play", "next", "prev"], calls
            track = panel._rects["volume"]
            y = round(track.center().y() + panel._offset.y())
            QTest.mousePress(panel, Qt.LeftButton, Qt.NoModifier,
                             QPoint(round(track.left() + track.width() * 0.2), y))
            QTest.mouseMove(panel, QPoint(round(track.left() + track.width() * 0.8), y))
            QTest.mouseRelease(panel, Qt.LeftButton, Qt.NoModifier,
                               QPoint(round(track.left() + track.width() * 0.8), y))
            assert abs(speakers.sets[0] - 0.2) < 0.03 and abs(speakers.level - 0.8) < 0.03, \
                f"the slider did not set the volume ({speakers.sets})"
            panel.set_volume(speakers.level + 0.02)
            assert abs(speakers.level - 0.82) < 0.03
            QTest.mouseClick(panel, Qt.LeftButton, Qt.NoModifier, centre("mute"))
            assert speakers.muted and panel._volume[1], "the speaker did not mute"
            QTest.mouseClick(panel, Qt.LeftButton, Qt.NoModifier, centre("mute"))
            assert not speakers.muted

            for theme in ("dark", "light"):
                b.palette = palette.build(theme)
                dock._pal = None
                panel._override = None
                for name, np in (("playing", playing),
                                 ("paused", media.NowPlaying(title="Paused song", artist="Someone",
                                                             source="Apple Music", available=True,
                                                             position=10.0, duration=180.0)),
                                 ("idle", media.NowPlaying())):
                    dock._np, dock._live = np, (np, time.monotonic())
                    panel.refresh()
                    pump(app, dpn.MOVE_MS / 1000 + 0.1)
                    panel.grab().save(str(out / f"music-{theme}-{name}.png"))
            b.palette = palette.build("dark")
            calls.clear()
            QTest.mouseClick(panel, Qt.LeftButton, Qt.NoModifier, centre("play"))
            assert calls == [], "the buttons acted with nothing playing"

            # Neon drawn round its own capsule, as the dock draws its own:
            # glow in the clear margin above the top edge, none without it.
            c = panel._capsule
            spot = (int(c.center().x()), int(c.top()) - 4)
            plain = panel.grab().toImage().pixelColor(*spot)
            b.state.dock_neon = True
            panel._frame(panel.geometry(), 1.0)
            lit = panel.grab().toImage().pixelColor(*spot)
            assert lit.alpha() > plain.alpha() + 30 and (panel.halo is None or not panel.halo.isVisible()), \
                f"no neon round the menu ({plain.alpha()} -> {lit.alpha()})"
            panel.grab().save(str(out / "music-neon.png"))
            b.state.dock_neon = False
            panel._frame(panel.geometry(), 1.0)

            # A click elsewhere on the screen closes it; one inside does not.
            g = panel.geometry()
            clicks["at"], clicks["down"] = (g.center().x(), g.center().y(), True), True
            pump(app, 0.1)
            clicks["down"] = False
            pump(app, 0.1)
            assert panel.up, "a click inside closed the menu"
            clicks["at"], clicks["down"] = (g.center().x(), g.top() - 200, True), True
            pump(app, 0.1)
            clicks["down"] = False
            assert not panel.up, "a click outside did not close the menu"
            pump(app, dpn.HIDE_MS / 1000 + 0.15)
            assert not panel.isVisible()
            dock._click(*music)
            assert panel.up
            pump(app, 0.05)
            dock._click(*music)
            assert not panel.up, "a second click on the music did not close it"
        finally:
            dock.close()
    print("PASS: the music opens a menu that rises above it - cover, track, progress, previous, "
          "play/pause (flipping at once), next, volume slider, wheel and mute - in both themes, "
          "with neon when on; a click outside or on the music again closes it")


def _tool_window(app, x, y, w, h, on_top=False):
    """A frameless tool window parked off every monitor: no taskbar button,
    never activated, never on screen."""
    flags = Qt.Tool | Qt.FramelessWindowHint | (Qt.WindowStaysOnTopHint if on_top else Qt.Widget)
    win = QWidget(None, flags)
    win.setAttribute(Qt.WA_ShowWithoutActivating)
    win.setGeometry(x, y, w, h)
    win.show()
    return win


def _test_dock(b):
    """A dock that reads no desktop and reserves no strip of the screen, never mapped."""
    from contextlib import ExitStack
    from unittest.mock import patch
    from widgets.ui.dock_previews import WindowPreviews
    stack = ExitStack()
    for target, name, value in ((GlassDock, "_poll", None), (Watcher, "start", None),
                                (shell, "WindowEvents", None), (shell.WorkArea, "reserve", None),
                                (winapi, "fullscreen_monitor", lambda: None),
                                (shell, "maximised_on", lambda hwnds, monitor: False),
                                (WindowPreviews, "offscreen", True)):
        stack.enter_context(patch.object(target, name, value) if value is not None
                            else patch.object(target, name))
    dock = GlassDock(b)
    dock.setAttribute(Qt.WA_DontShowOnScreen)
    return dock, stack


def _click(dock, at, button=Qt.LeftButton):
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QMouseEvent
    where = dock.mapToGlobal(at)
    dock.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, at, where, button, button,
                                     Qt.NoModifier))
    dock.mouseReleaseEvent(QMouseEvent(QEvent.MouseButtonRelease, at, where, button,
                                       Qt.NoButton, Qt.NoModifier))


def check_previews_window_closed(app):
    """A window closing while its preview is up - from the preview's own close
    button, say - leaves a thumbnail the compositor has already dropped, and
    every call on it fails. Its card goes at the dock's next read, the panel
    still folds away, and a click on the dock still lands. Before, letting go
    of such a thumbnail raised every time, and every click on the dock put the
    previews away first, so the dock ignored clicks until the board restarted.
    The windows are tool windows parked off every monitor; nothing is mapped."""
    from widgets.ui import dock_previews as dp

    # A thumbnail on its own: once its window is destroyed, nothing on it raises.
    host, gone = _tool_window(app, -32000, -32000, 300, 200), _tool_window(app, -31000, -32000, 300, 200)
    pump(app, 0.1)
    thumb = shell.Thumbnail(int(host.winId()), int(gone.winId()))
    assert thumb.size() == (300, 200), f"source size {thumb.size()}"
    gone_hwnd = int(gone.winId())
    gone.destroy()
    assert not shell.u.IsWindow(gone_hwnd), "the window pictured was not destroyed"
    assert thumb.size() == (0, 0), "a closed window's thumbnail still has a size"
    thumb.place(0, 0, 30, 20)
    thumb.close()
    assert thumb.handle is None, "closing a closed window's thumbnail kept its handle"
    thumb.close()
    host.close()

    sources = [_tool_window(app, -30000 + i * 1000, -31000, w, h)
               for i, (w, h) in enumerate(((800, 500), (400, 600), (600, 400)))]
    pump(app, 0.1)
    b = TestBoard()
    b.state.dock_replace_taskbar = False
    dock, patches = _test_dock(b)
    try:
        b.set_dock("enabled", True)
        tasks = [shell.Task(int(s.winId()), f"Closing test {n}", r"C:\Apps\closing.exe")
                 for n, s in enumerate(sources)]
        dock._snap = Snapshot(tasks=tasks)
        dock._rebuild()
        dock._row_key = None
        dock._place()
        app_hit = next(item for item in dock._items
                       if item[0].startswith("app:") and item[2].windows)
        dock._hover = app_hit[0]
        dock._show_previews()
        pump(app, dp.SHOW_MS / 1000 + 0.1)
        panel = dock._previews
        assert dock._previews_up() and len(panel.cards) == 3 and \
            all(c.picture is not None for c in panel.cards), "the previews did not come up"

        # One window closes while its preview shows; the dock reads the desktop.
        sources[2].destroy()
        panel._frame(panel.geometry(), 1.0)          # its picture placed again
        dock._snap = Snapshot(tasks=tasks[:2])
        dock._rebuild()
        dock._relayout()
        dock._refresh_previews()
        assert dock._previews_up() and len(panel.cards) == 2, "a closed window kept its card"

        # Another closes and the previews are put away before the next read.
        sources[1].destroy()
        dock.hide_previews()
        pump(app, dp.HIDE_MS / 1000 + 0.15)
        assert not panel.isVisible() and not panel.cards, \
            "the previews kept a closed window's card after folding away"

        # The click: it reaches the app.
        opened = []
        dock._open = opened.append
        dock._snap = Snapshot(tasks=tasks[:1])
        dock._rebuild()
        dock._relayout()
        hit = next(item for item in dock._items if item[0].startswith("app:"))
        _click(dock, hit[1].center())
        assert len(opened) == 1, "a click on the dock did not reach the app"

        # Even if putting the previews away fails, the click is already taken.
        def broken():
            raise RuntimeError("the previews failed")
        dock.hide_previews = broken
        try:
            _click(dock, hit[1].center())
        except RuntimeError:
            pass
        from PySide6.QtCore import QEvent
        from PySide6.QtGui import QMouseEvent
        at = hit[1].center()
        dock.mouseReleaseEvent(QMouseEvent(QEvent.MouseButtonRelease, at, dock.mapToGlobal(at),
                                           Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
        assert len(opened) == 2, "the previews failing cost the click"
        del dock.hide_previews
    finally:
        dock.close()
        patches.close()
        for s in sources:
            s.close()
    print("PASS: a window closing under its preview leaves no stuck thumbnail: its card goes, "
          "the previews fold away, and clicks on the dock still reach the app - even when "
          "putting the previews away fails")


def check_stays_on_top(app):
    """An ordinary window stacked over the dock where they overlap is noticed
    (shell.buried) and the dock comes back on top; one below it, or above it
    elsewhere, is not and nothing moves. Two tool windows parked off every
    monitor play the dock and an app's window: neither reaches the screen or
    takes the focus."""
    from unittest.mock import patch
    top = _tool_window(app, -30000, -30000, 200, 80, on_top=True)
    plain = _tool_window(app, -30000, -30000, 200, 80)
    pump(app, 0.1)
    t, p = int(top.winId()), int(plain.winId())
    NO_MOVE_SIZE_ACTIVATE = 0x1 | 0x2 | 0x10

    def plain_over_top():
        # As such a window gets there: the always-on-top one is out of its
        # layer and the other comes forward, landing just above it.
        winapi.bring_to_front(t, topmost=False)
        shell.u.SetWindowPos(p, None, 0, 0, 0, 0, NO_MOVE_SIZE_ACTIVATE)   # HWND_TOP
    try:
        assert not shell.buried(t), "an always-on-top window counted as buried"
        plain_over_top()
        assert shell.buried(t), "an ordinary window on top of it went unnoticed"
        winapi.bring_to_front(t, topmost=True)
        assert not shell.buried(t), "back on top, still counted as buried"
        plain.move(-25000, -25000)
        pump(app, 0.05)
        plain_over_top()
        assert not shell.buried(t), "a window above it but elsewhere counted"
    finally:
        top.close()
        plain.close()

    b = TestBoard()
    b.state.dock_replace_taskbar = False
    raised = []
    dock, patches = _test_dock(b)
    try:
        with patch.object(winapi, "bring_to_front",
                          lambda hwnd, topmost: raised.append((hwnd, topmost))):
            b.set_dock("enabled", True)
            assert dock.isVisible(), "the dock did not come up"
            hwnd = int(dock.winId())
            with patch.object(shell, "buried", lambda h: False):
                raised.clear()
                dock._refresh()
                assert not raised, f"raised with nothing over it: {raised}"
                dock._slide(True)
                assert raised == [(hwnd, True)], f"not on top as it rose: {raised}"
                pump(app, 0.25)
            with patch.object(shell, "buried", lambda h: h == hwnd):
                raised.clear()
                dock._refresh()
                assert raised == [(hwnd, True)], f"not back on top when buried: {raised}"
    finally:
        dock.close()
        patches.close()
    print("PASS: an ordinary window stacked over the dock is noticed, and the dock comes back "
          "on top - checked at every read and on rising from the edge; one beside it or "
          "under it moves nothing")


def check_cover_fade(app, out, board):
    """Covers cross-fade as on the Now Playing widget: a new track dissolves
    one into the next over ART_FADE_MS; a fresh copy of the same sleeve -
    the backend decodes it on every poll - never restarts it; a title that
    lands before its cover fades the cover in when it arrives; and the cached
    dock ends on the new cover, not a frame short of it."""
    def sleeve(colour):
        img = QImage(120, 120, QImage.Format_ARGB32_Premultiplied)
        img.fill(QColor(colour))
        return img

    def track(title, art):
        return media.NowPlaying(title=title, artist="Someone", playing=True, available=True, art=art)

    board.palette = palette.build("dark")
    dock = GlassDock(board, preview=True)
    dock._snap = fake_snapshot()
    dock.sync()
    dock.resize(1000, 64)

    def shown(np):
        dock._np = np
        dock._check_artwork(np)
        dock.invalidate()

    def pixel():
        img = dock.grab().toImage()         # lays the dock out; read the cover's place after
        music = next(r for i, r, _ in dock._items if i == "music")
        return img.pixelColor(int(music.x() + 6 * dock._s + dockmod.ICON * dock._s / 2),
                              int(music.center().y()))
    shown(track("One", sleeve("#ff0000")))
    assert not dock._art_fade.active, "the first cover faded in from nothing"
    assert pixel().red() > 200
    shown(track("One", sleeve("#ff0000")))             # the same sleeve, decoded again
    assert not dock._art_fade.active, "a fresh copy of the same cover restarted the fade"
    shown(track("Two", sleeve("#0000ff")))
    assert dock._art_fade.active, "a new track's cover did not fade"
    frames = [dock.grab()]
    end = time.monotonic() + dockmod.ART_FADE_MS / 1000 * 0.5
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.005)
    mid = pixel()
    frames.append(dock.grab())
    assert mid.red() > 40 and mid.blue() > 40, f"no dissolve halfway ({mid.name()})"
    assert mid.red() + mid.blue() > 200, f"the dock shows through mid-fade ({mid.name()})"
    assert dock.covers(dock._np)[1] is not None, "the music menu would not see the outgoing cover"
    pump(app, dockmod.ART_FADE_MS / 1000 + 0.15)
    end_px = pixel()
    frames.append(dock.grab())
    assert not dock._art_fade.active and end_px.blue() > 200 and end_px.red() < 30, \
        f"did not end on the new cover ({end_px.name()})"
    shown(track("Three", None))                        # the title, before its cover
    pump(app, dockmod.ART_FADE_MS / 1000 + 0.15)
    shown(track("Three", sleeve("#00ff00")))
    assert dock._art_fade.active, "a cover arriving after its title did not fade in"
    pump(app, dockmod.ART_FADE_MS / 1000 + 0.15)
    assert pixel().green() > 200
    dock.close()
    strip = QImage(frames[0].width(), sum(f.height() for f in frames), QImage.Format_ARGB32)
    strip.fill(QColor("#202024"))
    p = QPainter(strip)
    for n, f in enumerate(frames):
        p.drawPixmap(0, n * f.height(), f)
    p.end()
    strip.save(str(out / "cover-fade.png"))
    print("PASS: covers cross-fade as on the widget - a new track dissolves, the same sleeve "
          "decoded again doesn't restart it, a late cover fades in, and the dock ends on it")


def check_glass_fade(app, out, board):
    """The dock fades into new glass as the cards do: a change behind it
    dissolves the old dock into the new over GLASS_FADE_MS - added, not laid
    over, so its see-through edges don't thicken - and a change elsewhere on
    the desk (a live wallpaper moving behind a card) leaves it alone, not even
    redrawn."""
    import numpy as np
    from widgets.core.card import GLASS_FADE_MS

    g = board.glass
    saved = (g.image, g.origin, g.clear, g.clear_origin)
    vl, vt, vr, vb = winapi.virtual_screen()

    def glass(rgb, regions=None, fade=True):
        img = QImage(vr - vl, vb - vt, QImage.Format_RGB32)
        img.fill(QColor(*rgb))
        planes = np.empty((3, (vb - vt) // 2, (vr - vl) // 2), np.uint8)
        for i in range(3):
            planes[i] = rgb[i]
        with g._lock:
            g.image, g.origin, g.clear, g.clear_origin = img, (vl, vt), planes, (vl, vt)
            g._bump(regions, fade=fade)
        board.glass_changed.emit()

    def tone(with_alpha=False):
        """The dock's glass, as the mean red and blue across its capsule (and
        the least opaque pixel there)."""
        img = dock.grab().toImage()
        c = dock._capsule
        reds, blues, alphas = [], [], []
        for y in range(int(c.top()) + 4, int(c.bottom()) - 4, 4):
            for x in range(int(c.left()) + 8, int(c.right()) - 8, 6):
                px = img.pixelColor(x, y)
                reds.append(px.red())
                blues.append(px.blue())
                alphas.append(px.alpha())
        mean = (sum(reds) / len(reds), sum(blues) / len(blues))
        return (mean, min(alphas)) if with_alpha else mean

    board.palette = palette.build("dark")
    board.state.dock_style = "glass"
    dock = GlassDock(board, preview=True)
    dock._snap = fake_snapshot()
    dock.sync()
    dock.resize(1000, 64)
    try:
        glass((220, 30, 40))
        dock.invalidate()
        red = tone()
        assert red[0] > red[1] + 20, f"the dock doesn't show red glass: {red}"
        assert not dock._glass_fade.active, "the dock faded with nothing drawn before"
        glass((30, 60, 220))
        assert dock._glass_fade.active and dock._glass_from is not None, (
            "new glass behind the dock didn't start a fade")
        before_blue = dock._glass_from
        start = tone()
        assert abs(start[0] - red[0]) < 12 and abs(start[1] - red[1]) < 12, (
            f"the fade didn't start from the old glass: {start} vs {red}")
        pump(app, GLASS_FADE_MS / 1000 + 0.15)
        end = tone()
        assert not dock._glass_fade.active and end[1] > end[0] + 20, f"didn't end on blue: {end}"
        # Halfway, held there: an even blend of the two, and as solid as
        # either - laid on with Qt's clamping, the dock went a quarter
        # see-through and brighter.
        dock._glass_from = before_blue
        dock._glass_fade._value = 0.5
        (mid, solid) = tone(with_alpha=True)
        dock._glass_fade.finish()
        want = ((red[0] + end[0]) / 2, (red[1] + end[1]) / 2)
        assert abs(mid[0] - want[0]) < 8 and abs(mid[1] - want[1]) < 8, (
            f"halfway isn't an even blend: {mid} where {want}")
        assert solid >= 250, f"the dock is see-through halfway through the fade (alpha {solid})"
        before = dock._static
        glass((240, 240, 240), regions=[(vr + 500, vb + 500, 50, 50)])
        assert dock._static is before and not dock._glass_fade.active, (
            "a change behind no part of the dock redrew or faded it")
        # A live glass frame behind it: drawn again at once, no fade - they
        # follow each other ten a second.
        glass((40, 200, 90), fade=False)
        assert dock._static is None and not dock._glass_fade.active, (
            "a live glass frame faded the dock, or left it as it was")
        green = tone()
        assert green[0] < 80 and green[1] < 120, f"the dock didn't take the live frame: {green}"
    finally:
        dock.close()
        with g._lock:
            g.image, g.origin, g.clear, g.clear_origin = saved
            g._bump()
        board.glass_changed.emit()
    print(f"PASS: the dock fades into new glass over {GLASS_FADE_MS:.0f} ms (red {red[0]:.0f}/"
          f"{red[1]:.0f}, halfway {mid[0]:.0f}/{mid[1]:.0f}, blue {end[0]:.0f}/{end[1]:.0f}), "
          "takes live glass frames without fading, and a change behind none of it leaves it alone")


def check_pictures():
    """The shell's pictures come out the right way up, with their transparency."""
    img = shell.shell_image(NOTEPAD, 32)
    assert img is not None and img.size().width() == 32
    alpha = [img.pixelColor(x, y).alpha() for x in range(32) for y in range(32)]
    assert min(alpha) == 0 and max(alpha) == 255, "lost the alpha channel"
    ref = QFileIconProvider().icon(QFileInfo(NOTEPAD)).pixmap(32, 32).toImage().convertToFormat(
        QImage.Format_ARGB32_Premultiplied)

    def diff(a, b):
        return sum(abs(a.pixelColor(x, y).alpha() - b.pixelColor(x, y).alpha())
                   for x in range(32) for y in range(32))
    upright, flipped = diff(img, ref), diff(img.flipped(Qt.Vertical), ref)
    assert upright < flipped, ("upside down", upright, flipped)
    print(f"PASS: shell icons keep transparency and orientation (difference {upright} upright "
          f"vs {flipped} flipped against Qt's own)")


def check_logo(out):
    """The Start logo matches the one Windows ships, where Windows has it."""
    svg = Path(r"C:\Windows\SystemApps\MicrosoftWindows.Client.Core_cw5n1h2txyewy\Icons"
               r"\WindowsLogo.svg")
    ours = QImage(230, 230, QImage.Format_ARGB32_Premultiplied)
    ours.fill(Qt.transparent)
    p = QPainter(ours)
    p.setRenderHint(QPainter.Antialiasing)
    paint_windows_logo(p, QPointF(115, 115), 230)
    p.end()
    ours.save(str(out / "start-logo.png"))
    try:
        from PySide6.QtSvg import QSvgRenderer
    except ImportError:
        QSvgRenderer = None
    if not svg.exists() or QSvgRenderer is None:
        print("SKIP: Windows' own logo is not on this machine to compare against")
        return
    theirs = QImage(240, 240, QImage.Format_ARGB32_Premultiplied)    # 12 units; logo 11.5
    theirs.fill(Qt.transparent)
    p = QPainter(theirs)
    QSvgRenderer(str(svg)).render(p, QRectF(0, 0, 240, 240))
    p.end()
    worst = 0
    for x in range(4, 226, 3):
        for y in range(4, 226, 3):
            a, b = ours.pixelColor(x, y), theirs.pixelColor(x, y)
            if a.alpha() > 250 and b.alpha() > 250:
                worst = max(worst, abs(a.red() - b.red()), abs(a.green() - b.green()),
                            abs(a.blue() - b.blue()))
    assert worst <= 6, f"colour differs from Windows' logo by {worst}"
    print(f"PASS: Start logo matches Windows' own WindowsLogo.svg (worst channel difference {worst})")


def check_rows(board):
    """Pins first and shared with their windows; web apps stay apart; clicks."""
    from unittest.mock import patch
    dock = GlassDock(board, preview=True)
    chrome = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
    tasks = [shell.Task(1, "Inbox - Chrome", chrome, "Chrome"),
             shell.Task(2, "Music - web app", chrome, "Chrome._crx_abc"),
             shell.Task(3, "Notes", NOTEPAD),
             shell.Task(4, "Notes 2", NOTEPAD)]
    pin = r"C:\ProgramData\Microsoft\Windows\Start Menu\Programs\Google Chrome.lnk"
    board.state.dock_pins = [pin, "shell:AppsFolder\\Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"]
    dock._snap = Snapshot(tasks=tasks, pins={pin: (shell.app_key("Chrome"), "Chrome", chrome)})
    dock._rebuild()
    keys = [(e.key, [t.hwnd for t in e.windows]) for e in dock._entries]
    assert keys[0] == (shell.app_key("Chrome"), [1]), keys
    assert keys[1][1] == [] and keys[1][0].startswith("id:microsoft.windowscalculator"), keys
    assert [k for k, _ in keys[2:]] == [shell.app_key("Chrome._crx_abc"),
                                        shell.app_key("", NOTEPAD)], keys
    notes = dock._entries[3]
    calls = []
    with patch.object(shell, "activate", lambda h: calls.append(("activate", h))), \
            patch.object(shell, "minimise", lambda h: calls.append(("minimise", h))), \
            patch.object(shell, "foreground", lambda: 3):
        dock._open(notes)               # in front: the next of its windows
        dock._open(dock._entries[0])    # behind: brought forward
    with patch.object(shell, "activate", lambda h: calls.append(("activate", h))), \
            patch.object(shell, "minimise", lambda h: calls.append(("minimise", h))), \
            patch.object(shell, "foreground", lambda: 1):
        dock._open(dock._entries[0])    # its only window is in front: minimised
    assert calls == [("activate", 4), ("activate", 1), ("minimise", 1)], calls

    # The taskbar's pins come first, in its order; one also pinned in the dock
    # shows once; one removed from the dock stays off it, the taskbar untouched.
    code = r"C:\Apps\Code\Code.lnk"
    board.state.dock_pins = [pin]
    dock._snap = Snapshot(tasks=tasks, taskbar_pins=[code, pin], pins={
        pin: (shell.app_key("Chrome"), "Chrome", chrome),
        code: (shell.app_key("Microsoft.VisualStudioCode"), "Microsoft.VisualStudioCode", "")})
    dock._rebuild()
    assert [e.pin for e in dock._entries[:2]] == [code, pin], [e.pin for e in dock._entries]
    assert sum(1 for e in dock._entries if e.pin == pin) == 1
    dock._unpin(code)
    dock._rebuild()
    assert board.state.dock_hidden == [code] and code not in [e.pin for e in dock._entries]
    dock._pin(code)
    assert board.state.dock_hidden == []
    board.state.dock_pins = []
    dock.close()
    print("PASS: the taskbar's pins lead in its order without duplicates, removing one leaves "
          "the taskbar alone; pins own their app's windows, a web app keeps its own button, "
          "clicks cycle, bring forward and minimise")


def check_start_host():
    """Only Start's and search's host processes count as Start."""
    from unittest.mock import patch
    paths = {11: r"C:\Windows\SystemApps\Microsoft.Windows.StartMenuExperienceHost_x\StartMenuExperienceHost.exe",
             12: r"C:\Windows\SystemApps\MicrosoftWindows.Client.CBS_x\SearchHost.exe",
             13: NOTEPAD}

    def pid_of(hwnd, out):
        out._obj.value = hwnd - 100
        return 1
    shell._start_pids.clear()
    with patch.object(shell.u, "GetWindowThreadProcessId", pid_of), \
            patch.object(shell, "process_path", lambda pid: paths.get(pid, "")):
        assert shell.is_start(111) and shell.is_start(112), "Start or search not recognised"
        assert not shell.is_start(113) and not shell.is_start(0), "an app taken for Start"
    shell._start_pids.clear()
    print("PASS: Start and search are told apart from apps by their host process")


def check_native():
    assert isinstance(shell.tasks(), list)
    assert shell.network() in ("ethernet", "wifi", "cellular", "offline")
    speakers = shell.Speakers()
    try:
        level = speakers.read()
        assert level is None or (0.0 <= level[0] <= 1.0 and isinstance(level[1], bool))
    finally:
        speakers.close()
    pins = shell.taskbar_pins()
    assert all(p.startswith("shell:AppsFolder\\") or p[1:3] == ":\\" for p in pins), pins
    assert shell.overflow_window() == 0 or shell.u.IsWindowVisible(shell.overflow_window())
    w = Watcher(shell.own_aumid())
    snap = w.read()
    assert snap.signature() == w.read().signature(), "a quiet desktop reads the same twice"
    assert snap.taskbar_pins == pins and all(p in snap.pins for p in pins)
    print(f"PASS: native reads - {len(snap.tasks)} app window(s), {len(pins)} taskbar pin(s), "
          f"{shell.network()}, speakers {level}")


def check_watcher(app):
    """The real worker thread: a snapshot arrives on the GUI thread, pictures
    included, and the window-event hooks go in and come out cleanly."""
    import threading
    got = []
    watcher = Watcher(shell.own_aumid())
    watcher.ready.connect(lambda snap: got.append((snap, threading.current_thread())))
    events = shell.WindowEvents(lambda event, hwnd: None)
    try:
        watcher.start()
        end = time.monotonic() + 10
        while not got and time.monotonic() < end:
            app.processEvents()
            time.sleep(0.02)
        assert got, "no snapshot from the watcher thread"
        snap, thread = got[0]
        assert thread is threading.main_thread(), "snapshot delivered off the GUI thread"
        assert snap.network in dockmod.NETWORK_NAME
        missing = [t.title for t in snap.tasks if t.pid != os.getpid() and
                   snap.icons.get(t.app) is None]
        assert not missing, f"no picture for {missing}"
    finally:
        watcher.stop()
        events.close()
    print(f"PASS: watcher thread hands {len(snap.tasks)} app window(s) with pictures to the GUI "
          "thread; window-event hooks install and remove")


def check_guard(app):
    """A guard must restore even when the process owning its pipe is killed.
    The window is a tool window parked off every monitor: nothing to see."""
    window = QWidget(None, Qt.Tool | Qt.FramelessWindowHint)
    window.setAttribute(Qt.WA_ShowWithoutActivating)
    window.setGeometry(-32000, -32000, 40, 40)
    window.show()
    pump(app, 0.1)
    hwnd = int(window.winId())
    # The command the dock itself starts the guard with, whichever form the
    # app is in (see widgets/core/paths.py).
    command = paths.helper("--guard", os.path.abspath(shell.__file__), str(hwnd))
    if os.environ.get("PCWIDGETS_EXE"):
        command = [os.environ["PCWIDGETS_EXE"], "--guard", str(hwnd)]
    script = (
        "import json,subprocess,sys,time; "
        "p=subprocess.Popen(json.loads(sys.argv[1]),"
        "stdin=subprocess.PIPE,creationflags=0x08000000); "
        "print('ready',flush=True); time.sleep(30)"
    )
    parent = subprocess.Popen([sys.executable, "-c", script, json.dumps(command)],
                              stdout=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        assert parent.stdout.readline().strip() == b"ready"
        shell.u.ShowWindow(hwnd, 0)
        assert not shell.u.IsWindowVisible(hwnd)
        parent.kill()
        parent.wait(timeout=3)
        pump(app, 1.5)
        assert shell.u.IsWindowVisible(hwnd), "guard did not restore after parent termination"
    finally:
        if parent.poll() is None:
            parent.kill()
        parent.stdout.close()
        window.close()
    print("PASS: taskbar guard restores a hidden window after its parent is killed")


def check_autohide(app):
    """Replacing the taskbar frees its strip of screen on every PC, not just one
    with auto-hide on: the lease turns Windows' "Automatically hide the
    taskbar" on if it was off, and the dock, the guard and the next start all
    put it back. Windows' setting, the guard process and the taskbar are
    stand-ins here - a tool window parked off every monitor - so the real
    taskbar and its setting are never touched."""
    from unittest.mock import patch

    window = QWidget(None, Qt.Tool | Qt.FramelessWindowHint)
    window.setAttribute(Qt.WA_ShowWithoutActivating)
    window.setGeometry(-32000, -32000, 40, 40)
    window.show()
    pump(app, 0.1)
    hwnd = int(window.winId())
    setting = {"on": False}
    sets, guards = [], []

    class Guard:
        def __init__(self, args, **_kw):
            guards.append(list(args))
            self.stdin = self

        def poll(self):
            return None

        def close(self):
            pass

        def wait(self, timeout=None):
            return 0

    def set_autohide(on, bar=0):
        sets.append(on)
        setting["on"] = on

    visible = lambda: bool(shell.u.IsWindowVisible(hwnd))
    try:
        with patch.object(shell, "taskbar", lambda: hwnd), \
                patch.object(shell, "taskbar_autohides", lambda: setting["on"]), \
                patch.object(shell, "set_taskbar_autohide", set_autohide), \
                patch.object(shell.subprocess, "Popen", Guard):
            # Off, as on most PCs: on while the dock has the bar, off after.
            lease = shell.TaskbarLease()
            assert lease.hide() and setting["on"] and lease.autohid and not visible(), \
                "replacing a taskbar that doesn't auto-hide left its strip reserved"
            assert guards[-1][-1] == "1", "the guard won't turn auto-hide back off after a crash"
            lease.restore()
            assert not setting["on"] and not lease.autohid and visible(), \
                "letting the taskbar go left auto-hide on"

            # On already, as the user's own choice: left alone both ways.
            setting["on"], sets[:] = True, []
            lease = shell.TaskbarLease()
            assert lease.hide() and not lease.autohid and guards[-1][-1] == "0"
            lease.restore()
            assert setting["on"] and sets == [], "the user's own auto-hide was changed"

            # A power cut left it on: the next lease to let go turns it off.
            lease = shell.TaskbarLease()
            lease.autohid = True
            lease.restore()
            assert not setting["on"], "auto-hide a power cut left on stayed on"
            # A crash, whose guard already turned it off: the next lease turns
            # it on again, and still owns putting it back.
            lease = shell.TaskbarLease()
            lease.autohid = True
            assert lease.hide() and setting["on"] and lease.autohid and guards[-1][-1] == "1"
            lease.restore()
            assert not setting["on"] and visible()

            # The guard itself, after a crash.
            class Pipe:
                buffer = io.BytesIO(b"")
            setting["on"], sets[:] = True, []
            shell.u.ShowWindow(hwnd, 0)
            with patch.object(sys, "stdin", Pipe()):
                shell._guard(hwnd, True)
            assert sets == [False] and visible(), "the guard didn't put auto-hide back"
            sets[:] = []
            with patch.object(sys, "stdin", Pipe()):
                shell._guard(hwnd, False)
            assert sets == [], "a guard with nothing to undo changed auto-hide"
            assert shell.guard_args(["dock_shell.py", "--guard", "12", "1"]) == (12, True)
            assert shell.guard_args(["PC Widgets.exe", "--guard", "12"]) == (12, False)

            # The dock: what the lease turned on is saved, and a dock that
            # starts with replacement off puts back what a crash left on.
            b = TestBoard()
            b.state.dock_enabled, b.state.dock_autohid_taskbar = False, True
            setting["on"] = True
            dock = GlassDock(b)
            dock.setAttribute(Qt.WA_DontShowOnScreen)
            try:
                assert not setting["on"] and b.state.dock_autohid_taskbar is False, \
                    "a crash's auto-hide outlived the next start"
                dock.lease.hide()
                dock._keep_autohid()
                assert b.state.dock_autohid_taskbar is True, "what the lease turned on wasn't saved"
                dock.shutdown()
                assert not setting["on"] and b.state.dock_autohid_taskbar is False
            finally:
                dock.lease.restore()
                dock.close()
    finally:
        window.close()
    print("PASS: replacing the taskbar turns Windows' auto-hide on when it was off (its strip "
          "is freed) and back off when the dock lets go, the guard after a crash, the next "
          "start after a power cut; a user's own auto-hide is left alone")


def check_store():
    with tempfile.TemporaryDirectory() as tmp:
        original = store._both_paths
        original_dir, original_mirror = store._dir, store._mirror_dir
        store._dir = lambda: tmp
        store._mirror_dir = lambda: tmp
        store._both_paths = lambda: [str(Path(tmp) / "board.json")]
        try:
            state = store.BoardState()
            state.dock_enabled = True
            state.dock_pins = ["example.exe", "shell:AppsFolder\\Some.App_1234!App"]
            assert store.save(state, allow_empty=True)
            loaded = store.load()
            assert loaded.dock_enabled and loaded.dock_pins == state.dock_pins
            Path(tmp, "board.json").write_text('{"theme":"dark"}', encoding="utf-8")
            assert not store.load().dock_enabled
        finally:
            store._both_paths, store._dir, store._mirror_dir = original, original_dir, original_mirror
    print("PASS: dock preferences roundtrip and old layouts default to dock off")


def check_positions():
    from dataclasses import replace
    from unittest.mock import patch
    from main import _sandboxed_layout, _fake_displays, _desk
    from widgets.core.board import Board, load_builtin_tiles
    from widgets.core.card import WidgetCard
    load_builtin_tiles()
    primary, secondary = _desk()
    reduced = replace(primary, work=(0, 0, 1920, 992))
    placements = [store.Placement("clock", "small", 1600, 846, display=primary.key,
                                  area=list(primary.work)),
                  store.Placement("clock", "small", -700, 900, display=secondary.key,
                                  area=list(secondary.work))]
    with _sandboxed_layout(), _fake_displays([primary, secondary]) as desk, \
            patch.object(WidgetCard, "show"), patch.object(Board, "apply_layer"):
        board = Board(store.BoardState(placements=placements))
        board.build()
        before = [(c.x(), c.y()) for c in board.cards]
        for _ in range(3):
            for screen in (reduced, primary):
                desk["screens"] = [screen, secondary]
                # Simulate the OS clamping a window before delivering its
                # work-area notification; the board must undo that nudge too.
                board.cards[0].move(1600, 800)
                board._displays_moved()
                board._reassert_spots()
                board.persist()
                assert [(c.x(), c.y()) for c in board.cards] == before
                assert [(p.x, p.y) for p in store.load().placements] == before
        desk["screens"] = [reduced, secondary]
        board._displays_moved()
        board.close_all()
        saved = store.load()
        desk["screens"] = [primary, secondary]
        restarted = Board(saved)
        restarted.build()
        assert [(c.x(), c.y()) for c in restarted.cards] == before, "restart shifted widgets"
        restarted.close_all()
    print("PASS: widget coordinates and saved positions survive repeated work-area changes and restart")


def check_listening():
    """The dock shares Now Playing's capture and opens it only while a track
    plays: a paused or idle dock must not hold the speakers open."""
    from unittest.mock import patch
    initial = audio._users, audio._listeners
    card_tap = audio.acquire()          # a music card already holds the capture
    b = TestBoard()
    with patch.object(GlassDock, "_refresh"), patch.object(GlassDock, "_poll"), \
            patch.object(Watcher, "start"), patch.object(shell, "WindowEvents"):
        dock = GlassDock(b)
        try:
            for _ in range(3):
                b.set_dock("enabled", True)
                assert dock._tap is card_tap, "dock opened a second audio capture"
                assert audio._listeners == initial[1], "listening with nothing playing"
                dock._on_track(media.NowPlaying(title="x", playing=True, available=True))
                assert audio._listeners == initial[1] + 1
                dock._on_track(media.NowPlaying(title="x", playing=False, available=True))
                assert audio._listeners == initial[1], "still listening after pause"
                dock._on_track(media.NowPlaying(title="x", playing=True, available=True))
                b.set_dock("enabled", False)
                assert (audio._users, audio._listeners) == (initial[0] + 1, initial[1])
        finally:
            dock.close()
            audio.release()
    assert (audio._users, audio._listeners) == initial
    print("PASS: one shared capture, open only while a track plays, balanced across on/off")


def check_fullscreen(app):
    """Fullscreen: the dock slides off the edge; the pointer resting on the
    bottom edge brings it up, leaving lets it go, and a hidden pointer (a game
    holding the mouse) never does. Nothing reaches the screen: the window is
    never mapped, and the work area and taskbar are left alone."""
    from unittest.mock import patch
    b = TestBoard()
    b.state.dock_replace_taskbar = False
    g = app.primaryScreen().geometry()
    full, maxed, start = [None], [False], [False]
    pointer = [(g.center().x(), g.center().y(), True)]
    with patch.object(GlassDock, "_poll"), patch.object(Watcher, "start"), \
            patch.object(shell, "WindowEvents"), patch.object(shell.WorkArea, "reserve"), \
            patch.object(winapi, "fullscreen_monitor", lambda: full[0]), \
            patch.object(shell, "maximised_on", lambda hwnds, monitor: maxed[0]), \
            patch.object(shell, "cursor", lambda: pointer[0]), \
            patch.object(shell, "is_start", lambda hwnd: start[0]):
        dock = GlassDock(b)
        dock.setAttribute(Qt.WA_DontShowOnScreen)
        try:
            b.set_dock("enabled", True)
            up_y = dock.y()
            assert dock.isVisible()
            maxed[0] = True
            dock._refresh()
            pump(app, 0.5)
            assert not dock.isVisible(), "stayed up over a maximised window"
            pointer[0] = (g.center().x(), g.y() + g.height() - 1, False)
            pump(app, 0.6)
            assert not dock.isVisible(), "came up for a hidden (captured) pointer"
            pointer[0] = (g.center().x(), g.y() + g.height() - 1, True)
            pump(app, 0.6)
            assert dock.isVisible() and dock.y() == up_y, "the bottom edge did not bring it up"
            dock._refresh()
            assert dock.isVisible(), "the 1 s refresh sent it back down under the pointer"
            pointer[0] = (g.center().x(), g.center().y(), True)
            pump(app, 1.2)
            assert not dock.isVisible(), "did not go back down when the pointer left"
            start[0] = True
            pump(app, 0.5)
            assert dock.isVisible() and dock.y() == up_y, "Start did not bring it up"
            pump(app, 1.0)
            assert dock.isVisible(), "went down while Start was still open"
            start[0] = False
            pump(app, 1.2)
            assert not dock.isVisible(), "stayed up after Start closed"
            maxed[0] = False
            dock._refresh()
            pump(app, 0.5)
            assert dock.isVisible() and dock.y() == up_y, "did not come back after the window"
            full[0] = (g.x(), g.y(), g.x() + g.width(), g.y() + g.height())
            dock._refresh()
            pump(app, 0.5)
            assert not dock.isVisible(), "stayed up over a fullscreen app"
            full[0] = None
            dock._refresh()
            pump(app, 0.5)
            assert dock.isVisible(), "did not come back after fullscreen"
        finally:
            dock.close()
    print("PASS: a maximised or fullscreen window sends the dock below the edge; resting on the "
          "edge or opening Start brings it up, leaving or closing Start lets it down, a "
          "captured pointer never does, and it returns afterwards")


def check_motion(app):
    """The slide steps once per refresh of the main display, evenly and in
    one direction, and draws the dock once for the whole way, not per step.
    Unmapped, with the work area and taskbar left alone, as above."""
    from unittest.mock import patch
    from PySide6.QtCore import QAbstractAnimation, QEventLoop, QTimer
    from widgets.core import frameclock

    def run(seconds):
        # A real event loop: pump()'s 10 ms naps would merge frames at 200 Hz.
        loop = QEventLoop()
        QTimer.singleShot(round(seconds * 1000), loop.quit)
        loop.exec()

    b = TestBoard()
    b.state.dock_replace_taskbar = False
    clock = frameclock.clock()
    hz = frameclock.refresh_rate(frameclock.main_display())
    maxed = [False]
    with patch.object(GlassDock, "_poll"), patch.object(Watcher, "start"), \
            patch.object(shell, "WindowEvents"), patch.object(shell.WorkArea, "reserve"), \
            patch.object(winapi, "fullscreen_monitor", lambda: None), \
            patch.object(shell, "maximised_on", lambda hwnds, monitor: maxed[0]), \
            patch.object(shell, "cursor", lambda: (0, 0, False)), \
            patch.object(shell, "is_start", lambda hwnd: False):
        dock = GlassDock(b)
        dock.setAttribute(Qt.WA_DontShowOnScreen)
        try:
            b.set_dock("enabled", True)
            run(0.2)
            renders, steps = [0], []
            real = dock._render

            def counted():
                renders[0] += 1
                return real()
            dock._render = counted
            dock._slider.valueChanged.connect(lambda v: steps.append((clock.frame_time, v)))
            for up, ms in ((False, 240), (True, 180)):
                renders[0], steps[:] = 0, []
                if up:
                    dock._slide(True)
                else:
                    maxed[0] = True
                    dock._refresh()
                run(ms / 1000 + 0.25)
                assert dock._slider.state() != QAbstractAnimation.Running, "the slide never ended"
                ys = [v for _, v in steps]
                assert ys == sorted(ys, reverse=up), "the slide went back on itself"
                # The first step is the start value, emitted before any tick.
                gaps = [b2 - a for (a, _), (b2, _) in zip(steps[1:], steps[2:])]
                want = ms * hz / 1000
                assert len(steps) - 1 >= 0.8 * want, \
                    f"{len(steps) - 1} steps in {ms} ms, want ~{want:.0f} at {hz} Hz"
                assert max(gaps) < 2.5 / hz, f"a {max(gaps) * 1000:.1f} ms hitch mid-slide"
                dock.repaint()
                assert renders[0] <= 2, f"the dock was drawn {renders[0]} times on one slide"
            maxed[0] = False
            dock._refresh()
        finally:
            dock.close()
        # The neon is capped to a whole number of frames near 60 fps.
        stamps = []
        neon = frameclock.Ticker(lambda: stamps.append(clock.frame_time), max_fps=dockmod.NEON_FPS)
        neon.start()
        run(0.6)
        neon.stop()
        every = max(1, round(hz / dockmod.NEON_FPS))
        gaps = [b2 - a for a, b2 in zip(stamps, stamps[1:])]
        rate = len(gaps) / (stamps[-1] - stamps[0])
        assert abs(rate - hz / every) < 0.1 * hz / every, f"neon at {rate:.0f} fps, want {hz / every:.0f}"
        assert max(gaps) < (every + 1.5) / hz, f"a {max(gaps) * 1000:.1f} ms neon hitch"
    print(f"PASS: the dock slides on the main display's refresh ({hz} Hz, {clock.source}), "
          f"one even step a frame, drawn once per slide; the neon every {every} frame(s), "
          f"{rate:.0f} fps")


def check_clock_never_spins(app):
    """The frame clock never trusts the driver to do its waiting. A wait that
    comes back at once - what some drivers do while the display is off or
    changing mode - costs a few calls and slow ticks, not a core; a driver that
    refuses the wait, the same; and a working one still gets a tick per
    refresh, so the guard costs nothing when all is well. Before this, a wait
    that never blocked was retried in a tight loop for as long as the screen
    stayed off."""
    from unittest.mock import patch
    from PySide6.QtCore import QEventLoop, QTimer
    from widgets.core import frameclock

    def run(seconds):
        loop = QEventLoop()
        QTimer.singleShot(round(seconds * 1000), loop.quit)
        loop.exec()

    class Fake:
        calls = 0

        def __init__(self, device):
            self.ok = True

        def wait(self):
            type(self).calls += 1
            return self.behave()

        def close(self):
            pass

    class NeverWaits(Fake):             # back at once, every time
        def behave(self):
            return True

    class Refuses(Fake):                # an error from the driver
        def behave(self):
            return False

    class Works(Fake):                  # a 100 Hz display, waiting properly
        def behave(self):
            time.sleep(0.01)
            return True

    class Listener:
        def __init__(self):
            self.ticks = 0

        def _tick(self, now):
            self.ticks += 1

    results = {}
    for name, fake, seconds in (("never waits", NeverWaits, 2.5),
                                ("refuses", Refuses, 2.5),
                                ("works", Works, 1.0)):
        clock = frameclock.FrameClock()
        listener = Listener()
        with patch.object(frameclock, "_VBlank", fake), \
                patch.object(frameclock, "main_display", lambda: r"\\.\DISPLAY1"), \
                patch.object(frameclock, "refresh_rate", lambda device="": 100):
            fake.calls = 0
            clock.add(listener)
            run(seconds)
            clock.discard(listener)
            run(0.05)
            results[name] = (fake.calls, listener.ticks, clock.source)
    calls, ticks, source = results["never waits"]
    # A spinning loop makes hundreds of thousands of calls in 2.5 s.
    assert calls <= 20, f"a driver that never waits was called {calls} times in 2.5 s"
    assert source == "idle", f"the clock is on {source!r}, not the slow fallback"
    assert ticks <= 2.5 * frameclock.IDLE_HZ * 2, f"{ticks} ticks in 2.5 s with the screen off"
    calls_r, ticks_r, source_r = results["refuses"]
    assert calls_r <= 10, f"a driver that refuses was called {calls_r} times in 2.5 s"
    assert source_r == "idle", f"after errors the clock is on {source_r!r}"
    calls_w, ticks_w, source_w = results["works"]
    assert source_w == "vblank", f"a working driver left the clock on {source_w!r}"
    assert ticks_w >= 80, f"a working 100 Hz driver gave {ticks_w} ticks in 1 s"
    print(f"PASS: the frame clock never spins - a driver that stops waiting got {calls} "
          f"calls and {ticks} slow ticks in 2.5 s, one that refuses {calls_r} calls; "
          f"a working 100 Hz one still ticks {ticks_w} times a second")


def check_rehide(app):
    """Explorer re-shows a hidden auto-hiding taskbar when the pointer touches
    the bottom edge, the same move that brings the dock up over a maximised
    window. The dock must hide it again, there too, but leave alone a bar
    raised on purpose for its tray. A stand-in lease: the real bar is never
    touched."""
    from unittest.mock import patch

    class Lease:
        hwnd = 4242

        def __init__(self):
            self.calls = []

        def hide(self):
            self.calls.append("hide")
            return True

        def rehide(self):
            self.calls.append("rehide")

        def reveal(self):
            self.calls.append("reveal")

        def restore(self):
            self.calls.append("restore")

    b = TestBoard()
    b.state.dock_replace_taskbar = True
    with patch.object(GlassDock, "_poll"), patch.object(Watcher, "start"), \
            patch.object(shell, "WindowEvents"), patch.object(shell.WorkArea, "reserve"), \
            patch.object(winapi, "fullscreen_monitor", lambda: None), \
            patch.object(shell, "maximised_on", lambda hwnds, monitor: True):
        dock = GlassDock(b)
        dock.setAttribute(Qt.WA_DontShowOnScreen)
        lease = dock.lease = Lease()
        try:
            b.set_dock("enabled", True)
            assert "hide" in lease.calls, "a maximised window stopped the dock hiding the taskbar"
            lease.calls.clear()
            dock._window_event(shell.EVENT_SHOW, Lease.hwnd)
            assert lease.calls == ["rehide"], "Explorer showing the bar was not undone"
            lease.calls.clear()
            dock._window_event(shell.EVENT_SHOW, 777)
            assert "rehide" not in lease.calls, "hid a window that is not the taskbar"
            dock._tray_since = time.monotonic()
            lease.calls.clear()
            dock._window_event(shell.EVENT_SHOW, Lease.hwnd)
            dock._refresh()
            assert not {"hide", "rehide"} & set(lease.calls), "hid the bar raised for its tray"
            dock._tray_since = 0.0
            b.state.dock_replace_taskbar = False
            lease.calls.clear()
            dock._window_event(shell.EVENT_SHOW, Lease.hwnd)
            assert "rehide" not in lease.calls, "hid the bar with 'replace the taskbar' off"
        finally:
            dock.close()
    print("PASS: Explorer re-showing the hidden taskbar is undone, over maximised windows too, "
          "but not when it was raised for its tray or the dock sits beside it")


def check_windows(app, board, out):
    """Real app windows get buttons with their own icons; tool windows do not."""
    windows = []
    try:
        for name, colour in (("Dock app test A", "#26cc70"), ("Dock app test B", "#ff7518")):
            w = QWidget()
            w.setWindowTitle(name)
            pix = QPixmap(32, 32)
            pix.fill(QColor(colour))
            w.setWindowIcon(QIcon(pix))
            w.show()
            windows.append(w)
        tool = QWidget(None, Qt.Tool)
        tool.setWindowTitle("Dock tool test")
        tool.show()
        windows.append(tool)
        windows[1].showMinimized()
        pump(app, 0.2)
        found = {t.hwnd: t for t in shell.tasks(shell.own_aumid())}
        assert {int(w.winId()) for w in windows[:2]} <= set(found), "visible/minimised apps missing"
        assert int(tool.winId()) not in found, "tool window leaked into the app list"
        assert found[int(windows[1].winId())].minimised
    finally:
        for w in windows:
            w.close()
    print("PASS: real app windows (shown and minimised) are listed; tool windows are not")


def check_live(app, board, out):
    board.state.dock_enabled = True
    board.state.dock_pins = []
    board.state.dock_style = "glass"
    board.state.dock_music_side = "left"
    board.palette = palette.build()
    native = shell.taskbar()
    was_visible = bool(shell.u.IsWindowVisible(native))
    old_work = winapi.work_area()
    live = GlassDock(board)
    try:
        pump(app, 3)
        assert live.isVisible()
        if was_visible:
            assert live.lease.hwnd, "could not acquire the native taskbar"
            assert not shell.u.IsWindowVisible(native)
        assert winapi.work_area() == old_work, "the dock took screen space it moves out of"
        live.grab().save(str(out / "live.png"))
        board.set_dock("enabled", False)
        pump(app, 0.3)
        assert not live.isVisible()
        if was_visible:
            assert shell.u.IsWindowVisible(native), "native taskbar was not restored"
        assert winapi.work_area() == old_work, "work area was not restored"
    finally:
        live.shutdown()
        live.close()
    print("PASS: live dock shows, reserves its space, and gives the taskbar and work area back")


def check_see_through(app, out):
    """With a window behind it, the dock's glass shows that window, not the
    wallpaper: a capture (behind.py) stands in for the desktop in both the
    liquid and the frosted glass, and the wallpaper comes back when it goes.
    The capture here is made up - a magenta window - so nothing is grabbed."""
    import numpy as np
    from widgets.core import behind
    b = TestBoard()
    b.palette = palette.build("dark")
    b.state.dock_style = "glass"
    dock = GlassDock(b, preview=True)
    dock.setAttribute(Qt.WA_DontShowOnScreen)
    dock._snap = fake_snapshot()
    dock._np = media.NowPlaying()
    dock.sync()
    dock.resize(1100, 64)
    dock.move(420, 700)
    dock.show()
    pump(app, 0.05)
    assert dock._behind._thread is None, "a preview dock started grabbing the screen"

    def middle():
        dock.invalidate()
        img = dock.grab().toImage()
        cap = dock._capsule
        # Between the buttons, on the glass: the capsule's left end, mid-height.
        return QColor(img.pixel(round(cap.left() + 6), round(cap.center().y())))

    rect = (420 - behind.MARGIN, 700 - behind.MARGIN, 420 + 1100 + behind.MARGIN,
            700 + 64 + behind.MARGIN)
    px = np.zeros((rect[3] - rect[1], rect[2] - rect[0], 4), np.uint8)
    px[...] = (255, 0, 255, 0)                  # blue, green, red, x: magenta
    seen = []
    for liquid in (True, False):
        b.glass.liquid = liquid
        dock._behind.patch = None
        wall = middle()
        dock._behind.patch = behind.build(px, rect, liquid, (1, 3), 1 + liquid)
        dock._on_behind()
        live = middle()
        assert live.red() - live.green() > 60 and live.blue() - live.green() > 60, \
            f"{'liquid' if liquid else 'frosted'} glass doesn't show the window: {live.name()}"
        assert dock.grab().save(str(out / f"see-through-{'liquid' if liquid else 'frosted'}.png"))
        dock._behind.patch = None
        dock._on_behind()
        assert middle() == wall, "the wallpaper didn't come back when the window went"
        seen.append(live.name())
    b.glass.liquid = True
    dock.close()

    # The watcher's thread ends when it stops and starts again when asked.
    w = behind.Behind(b.glass)
    w.watch([QRect(0, 0, 8, 8)])
    w.stop()
    end = time.monotonic() + 2.0
    while w._thread is not None and time.monotonic() < end:
        time.sleep(0.01)
    assert w._thread is None, "the capture thread didn't stop"

    # Pacing, on made-up grabs that take 5 ms like a real one: close to 60 a
    # second while what's behind moves, ten while it's still, and each new
    # capture already bent for the pane the dock asked for.
    real = behind.grab, behind.covered
    frames = {"n": 0, "moving": True}

    def fake_grab(r):
        time.sleep(0.005)
        frames["n"] += 1
        out = np.zeros((r[3] - r[1], r[2] - r[0], 4), np.uint8)
        out[...] = (frames["n"] * 37 % 256) if frames["moving"] else 90
        return out
    behind.grab, behind.covered = fake_grab, (lambda r, skip=(): True)
    logs = tempfile.TemporaryDirectory()
    original_dir, store._dir = store._dir, (lambda: logs.name)      # never the board's log
    try:
        b.glass.liquid = True
        w = behind.Behind(b.glass)
        got = []
        w.changed.connect(lambda: got.append(time.monotonic()))
        w.watch([QRect(420, 700, 1100, 64)])
        pump(app, 0.1)
        w.want((444, 706, 1052, 52, 20.0))
        got.clear()
        pump(app, 1.0)
        moving = len(got)
        assert w.patch is not None and (444, 706, 1052, 52, 20.0) in w.patch.bent, \
            "a new capture wasn't bent ahead for the pane the dock wants"
        frames["moving"] = False
        pump(app, 0.5)                          # settles
        start = frames["n"]
        pump(app, 1.0)
        still = frames["n"] - start
        w.stop()
        report = w.last_report
        logged = open(store.log_path(), encoding="utf-8").read() if             os.path.exists(store.log_path()) else ""
    finally:
        behind.grab, behind.covered = real
        store._dir = original_dir
        logs.cleanup()
    assert report and report in logged, f"the stretch of movement wasn't logged: {report!r}"
    assert moving >= 30, f"only {moving} captures a second while the window behind moved"
    assert still <= 13, f"{still} grabs a second while nothing behind moved"
    print(f"PASS: with a window behind the dock its glass shows it, liquid {seen[0]} and frosted "
          f"{seen[1]} over a magenta window, and the wallpaper returns when it goes; "
          f"{moving} captures a second while it moves, bent ahead, {still} grabs while it's still")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(ROOT / "_selftest" / "dock"))
    parser.add_argument("--windows", action="store_true")
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    board = TestBoard()
    check_pictures()
    check_logo(out)
    check_renders(out, board)
    check_neon(out, board)
    check_neon_bars(out, board)
    check_row_animation(app, out, board)
    check_magnify(app, out, board)
    check_liquid(app, out)
    check_see_through(app, out)
    check_cover_fade(app, out, board)
    check_glass_fade(app, out, board)
    check_rows(board)
    check_native()
    check_start_host()
    check_watcher(app)
    check_store()
    check_guard(app)
    check_autohide(app)
    check_positions()
    check_listening()
    check_fullscreen(app)
    check_motion(app)
    check_clock_never_spins(app)
    check_rehide(app)
    check_previews(app, out)
    check_music_menu(app, out)
    check_previews_window_closed(app)
    check_stays_on_top(app)
    if args.windows:
        check_windows(app, board, out)
    if args.live:
        check_live(app, board, out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
