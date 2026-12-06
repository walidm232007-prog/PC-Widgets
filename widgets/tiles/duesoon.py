"""
duesoon.py
==========
What's due next, from your school's calendar feed - Canvas's (Calendar, then
Calendar Feed), or any calendar feed's link (right-click -> Calendar feed...) -
soonest first, each with when it's due and its course. Its circle ticks it
off; a click anywhere else on it opens it in the browser, and a drag still
moves the card.

The feed comes through net.fetch (HTTPS only, at most FEED_LIMIT bytes) on a
thread of its own every FETCH_EVERY seconds and is read by calsource's ICS
parser. A real Canvas feed was read before this was written, and so was the
code in Canvas (app/models/calendar_event.rb) that writes it: every
assignment is an event; one due at 11:59 PM comes as an all-day event on its
date (Canvas counts 23:59 as the end of the day), anything else at its time
in UTC; the course is only its code, in brackets after the title; and the
link goes to the calendar, not the assignment. Some schools' codes are bare
numbers ("42017.202670"), so the codes can be named on the card (Course
names...). Canvas's calendar events - classes, office hours - are the
Calendar card's to show, so only assignments come through; every event of
any other feed counts as something due.

A feed's link is a password in all but name: it's kept in the board's own
layout, fetched from its own address and nowhere else, and never drawn.
Ticks stay on this PC: the feed can't say what's been handed in.

Laid out after Apple's Reminders widget: the count over the two soonest at
small, the count beside the next three at medium, and at large as many as fit,
under a heading for each day.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (QAction, QColor, QDesktopServices, QFont, QFontMetricsF,
                           QMouseEvent, QPainter, QPen, QTextLayout)
from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QFormLayout, QInputDialog,
                               QLabel, QLineEdit, QVBoxLayout)

from ..core import calsource, net
from ..core.card import WidgetCard
from .headlines import SOURCE_COLOURS

FETCH_EVERY = 15 * 60          # s between fetches: a course's deadlines don't move faster
RETRY_AFTER = 2 * 60           # s after a fetch that got nothing
FETCH_TIMEOUT = 12
FEED_LIMIT = 2 * 1024 * 1024   # bytes a feed may be: a whole term of Canvas is ~50 KB
DRAG_AFTER = 6                 # px a press on an item moves before it's a drag, not a click
DONE_HIDES_AFTER = 1.5         # s a ticked item stays - its tick undoable - before it goes
KEEP_DONE_DAYS = 30            # days past due a tick is remembered
NAME_LIMIT = 40                # characters a course's name may be
HEADERS = {"User-Agent": "pc-widgets/1.1"}     # nothing about the person or the board
END_OF_DAY = (23, 59, 59)      # an all-day item is due by then: Canvas's 11:59 PM
CANVAS_EVENT = "event-calendar-event-"         # a Canvas calendar event's UID: not an assignment

# Telling courses apart, a course's by its place among the feed's codes:
# iOS's colours in their higher-contrast forms, as Headlines' sources use.
COURSE_COLOURS = SOURCE_COLOURS
_COURSE = re.compile(r"\s*\[([^\[\]]+)\]\s*$")


@dataclass
class Due:
    key: str                   # what a tick is remembered by: the feed's UID
    title: str
    course: str                # the course's code, "" if the feed gives none
    due: float                 # when it's due, as a timestamp
    all_day: bool = False      # due by the end of its day
    link: str = ""             # where a click goes, "" if nowhere


# --------------------------------------------------------------------------- #
#  Reading a feed
# --------------------------------------------------------------------------- #
def split_course(summary: str) -> Tuple[str, str]:
    """A Canvas title and its course: "Essay 2 [ENG 110]" is ("Essay 2",
    "ENG 110"). A title with no code after it has no course."""
    found = _COURSE.search(summary)
    if not found or not summary[:found.start()].strip():
        return summary.strip(), ""
    return summary[:found.start()].strip(), found.group(1).strip()


def direct_link(url: str) -> str:
    """Where a click goes. Canvas's feed links an assignment through the
    calendar (.../calendar?include_contexts=course_1&...#assignment_2); the
    assignment's own page, /courses/1/assignments/2, is a step nearer and
    opens a quiz or a discussion as one. Any other https:// link as it is;
    anything else, nowhere."""
    url = (url or "").strip()
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() != "https" or not parts.hostname:
        return ""
    if parts.path == "/calendar":
        context = urllib.parse.parse_qs(parts.query).get("include_contexts", [""])[0]
        course = re.fullmatch(r"course_(\d+)", context)
        assignment = re.fullmatch(r"assignment_(\d+)", parts.fragment)
        if course and assignment:
            return (f"https://{parts.netloc}/courses/{course.group(1)}"
                    f"/assignments/{assignment.group(1)}")
    return url


def due_items(text: str) -> List[Due]:
    """The things due in one calendar feed, soonest first, past ones too:
    Canvas's assignments, or every event of any other feed."""
    events = [e for e in calsource.parse_ics(text) if not e.uid.startswith(CANVAS_EVENT)]
    # A repeating event's instances share one UID: their dates tell them apart.
    uids: Dict[str, int] = {}
    for e in events:
        uids[e.uid] = uids.get(e.uid, 0) + 1
    out: List[Due] = []
    for e in events:
        title, course = split_course(e.title)
        if e.all_day:
            due = dt.datetime(e.start.year, e.start.month, e.start.day, *END_OF_DAY).timestamp()
        else:
            due = e.start.timestamp()
        key = e.uid if e.uid and uids[e.uid] == 1 else f"{e.uid or title}|{e.start:%Y%m%d}"
        out.append(Due(key, title, course, due, e.all_day, direct_link(e.url)))
    return sorted(out, key=lambda d: (d.due, d.title.lower()))


def fetch(feeds: Sequence[str]) -> Tuple[List[Due], List[str]]:
    """Every feed's items together, soonest first, each once: (the items,
    the feeds that couldn't be read)."""
    found: List[Due] = []
    failed: List[str] = []
    for url in feeds:
        try:
            link = calsource.https_link(url)
            if link is None:
                raise ValueError("a calendar feed is fetched over HTTPS only")
            text = net.fetch(link, headers=HEADERS, timeout=FETCH_TIMEOUT,
                             limit=FEED_LIMIT).decode("utf-8", "replace")
            if "BEGIN:VCALENDAR" not in text:
                raise ValueError("not a calendar feed")
            found += due_items(text)
        except Exception:
            failed.append(url)
    seen, items = set(), []
    for item in sorted(found, key=lambda d: (d.due, d.title.lower())):
        if item.key not in seen:
            seen.add(item.key)
            items.append(item)
    return items, failed


def clean_feeds(text: str) -> List[str]:
    """Feed links typed one to a line: https:// ones kept, webcal:// - how
    calendars hand out the same link - and http:// ones asked for over
    https://, anything else and repeats dropped."""
    feeds: List[str] = []
    for line in text.splitlines():
        url = line.strip()
        if not url:
            continue
        if url.lower().startswith("webcal://"):
            url = "https://" + url[len("webcal://"):]
        elif url.lower().startswith("http://"):
            url = "https://" + url[len("http://"):]
        elif "://" not in url:
            url = "https://" + url
        parts = urllib.parse.urlsplit(url)
        if parts.scheme.lower() == "https" and parts.hostname and "." in parts.hostname \
                and url not in feeds:
            feeds.append(url)
    return feeds


def clock_text(when: dt.datetime) -> str:
    """11:59 PM, as the board writes a time of day."""
    return f"{when.hour % 12 or 12}:{when.minute:02d} {'AM' if when.hour < 12 else 'PM'}"


def day_text(day: dt.date, today: dt.date, short: bool = False) -> str:
    """Today, Tomorrow, the weekday within the week ahead, then the date."""
    days = (day - today).days
    if days <= 0:
        return "Today"
    if days == 1:
        return "Tomorrow"
    if days < 7:
        return day.strftime("%a" if short else "%A")
    return f"{day.day} {day.strftime('%b')}"


def when_text(item: Due, now: float, short: bool = False, day: bool = True) -> str:
    """When it's due, as Reminders says it: Today, 11:59 PM; Tomorrow,
    9:00 AM; Wednesday, 11:59 PM; then 21 Dec, 11:59 PM. Only the time with
    ``day`` False, under a heading that says the day."""
    due = dt.datetime.fromtimestamp(item.due)
    if not day:
        return clock_text(due)
    return f"{day_text(due.date(), dt.date.fromtimestamp(now), short)}, {clock_text(due)}"


# --------------------------------------------------------------------------- #
#  The card
# --------------------------------------------------------------------------- #
class DueSoonWidget(WidgetCard):
    kind = "duesoon"
    title = "Due soon"
    customizable = True
    allow_image = True              # a photo can sit behind the list, as on every card but Now Playing
    supported_sizes = ("small", "medium", "large")
    refresh_ms = 30 * 1000          # deadlines pass and days turn; the feed is fetched every FETCH_EVERY
    repaint_on_tick = False
    # Emitted from the fetch thread: Qt queues it across to the board's.
    data_ready = Signal()

    def __init__(self, *a, **kw) -> None:
        super().__init__(*a, **kw)
        self._now: Callable[[], float] = time.time       # the self-test's and samples' way in
        self._open: Callable[[str], None] = lambda url: QDesktopServices.openUrl(QUrl(url))
        self.items: List[Due] = []
        self.failed: List[str] = []
        self._result: Tuple[List[Due], List[str]] = ([], [])
        self._busy = False
        self._fetched_at = 0.0
        self._ok: Optional[bool] = None       # the last fetch: None before any
        self._shown: List[Due] = []           # what was last drawn, in order
        self._rows: List[Tuple[int, QRectF, QRectF]] = []   # (place in _shown, row, its circle)
        self._press = None                    # (row, on its circle, where, where on screen)
        self._pressed_row: Optional[int] = None
        self._hover_row: Optional[int] = None
        self._just_ticked: Dict[str, float] = {}   # key: when, for DONE_HIDES_AFTER
        self._painted = None                  # what the last paint showed, to know when to repaint
        self._hide = QTimer(self)             # puts away an item once its tick has stood
        self._hide.setSingleShot(True)
        self._hide.timeout.connect(self._ticked_away)
        self.data_ready.connect(self._fetched)
        self.setAccessibleName("Due soon")
        self.speak()

    @classmethod
    def new_config(cls) -> dict:
        return {"feeds": [], "courses": {}, "done": {}}

    @property
    def feeds(self) -> List[str]:
        feeds = self.config.get("feeds")
        return [f for f in feeds if isinstance(f, str)] if isinstance(feeds, list) else []

    def _done(self) -> Dict[str, float]:
        done = self.config.get("done")
        if not isinstance(done, dict):
            return {}
        return {k: float(v) for k, v in done.items()
                if isinstance(k, str) and isinstance(v, (int, float))}

    def courses(self) -> List[str]:
        """The courses in the feed, past items' too, so a course keeps its
        colour as its last deadline goes by."""
        return sorted({i.course for i in self.items if i.course})

    def course_name(self, code: str) -> str:
        names = self.config.get("courses")
        name = names.get(code) if isinstance(names, dict) else None
        return name if isinstance(name, str) and name.strip() else code

    def shown(self, now: float) -> List[Due]:
        """What the card lists: everything not yet due, soonest first, less
        what's ticked off - unless Show done is on, or it was ticked a moment
        ago and can still be unticked."""
        done = self._done()
        every = bool(self.config.get("show_done"))
        out = []
        for item in self.items:
            if item.due <= now:
                continue
            if item.key in done and not every:
                ticked = self._just_ticked.get(item.key)
                if ticked is None or now - ticked >= DONE_HIDES_AFTER:
                    continue
            out.append(item)
        return out

    def count(self, now: float) -> int:
        """How many are still to do."""
        done = self._done()
        return sum(1 for i in self.items if i.due > now and i.key not in done)

    def toggle_done(self, item: Due) -> None:
        """Tick an item off, or back on. A tick stays DONE_HIDES_AFTER, when
        it can still be taken back, then the item goes; ticks are kept
        KEEP_DONE_DAYS past their due dates, then forgotten."""
        now = self._now()
        done = self._done()
        if item.key in done:
            del done[item.key]
            self._just_ticked.pop(item.key, None)
        else:
            done[item.key] = item.due
            self._just_ticked[item.key] = now
            self._hide.start(int(DONE_HIDES_AFTER * 1000) + 60)
        cutoff = now - KEEP_DONE_DAYS * 86400
        self.config["done"] = {k: v for k, v in done.items() if v >= cutoff}
        self.changed.emit()
        self.speak()
        self.update()

    def _ticked_away(self) -> None:
        now = self._now()
        self._just_ticked = {k: t for k, t in self._just_ticked.items()
                             if now - t < DONE_HIDES_AFTER}
        if self._just_ticked:
            self._hide.start(int(DONE_HIDES_AFTER * 1000))
        self.speak()
        self.update()

    # -- fetching --------------------------------------------------------- #
    def on_start(self) -> None:
        self.refresh()

    def on_tick(self) -> None:
        now = self._now()
        if self.feeds and now - self._fetched_at >= (
                RETRY_AFTER if self._ok is False else FETCH_EVERY):
            self.refresh()
        if self._look(now, self.shown(now)) != self._painted:
            self.speak()
            self.update()

    def refresh(self) -> None:
        """Fetch the feed again, on a thread of its own. Not in the self-test
        (PCWIDGETS_NO_FEEDS): its boards must never reach out."""
        if self._busy or os.environ.get("PCWIDGETS_NO_FEEDS"):
            return
        feeds = self.feeds
        if not feeds:
            self.items, self.failed, self._ok = [], [], None
            self.speak()
            self.update()
            return
        self._busy = True
        self._fetched_at = self._now()

        def work() -> None:
            try:
                result = fetch(feeds)
            except Exception:
                result = ([], list(feeds))
            self._result = result
            self._busy = False
            try:
                self.data_ready.emit()        # hops back to the board's thread
            except RuntimeError:
                pass                          # the card has gone meanwhile

        threading.Thread(target=work, name="due-soon", daemon=True).start()

    def _fetched(self) -> None:
        """A fetch's items, back on the board's thread. One that failed
        outright keeps what's shown; one that worked replaces it, even with
        nothing - nothing due is news too."""
        items, failed = self._result
        if items or not failed:
            self.items = items
        self.failed = failed
        self._ok = bool(items) or not failed
        self.speak()
        self.update()

    def speak(self) -> None:
        """What a screen reader says: everything shown is painted."""
        now = self._now()
        done = self._done()
        left = [i for i in self.shown(now) if i.key not in done]
        if left:
            said = " ".join(f"{i.title}, {when_text(i, now)}." for i in left[:3])
            self.setAccessibleDescription(f"{len(left)} due soon. {said}")
        elif not self.feeds:
            self.setAccessibleDescription("No calendar feed yet.")
        else:
            self.setAccessibleDescription("Nothing due." if self._ok else "Nothing to show yet.")

    # -- input: a circle ticks, a click opens, a drag moves the card ------ #
    def _hit(self, pos) -> Tuple[Optional[int], bool]:
        """The row under ``pos``, and whether it's on the row's circle."""
        for index, row, circle in self._rows:
            if row.contains(pos):
                return index, circle.contains(pos)
        return None, False

    def mousePressEvent(self, ev) -> None:
        if ev.button() == Qt.LeftButton:
            row, on_circle = self._hit(ev.position())
            if row is not None:
                # Not picked up yet: it's a click unless the mouse moves.
                self._press = (row, on_circle, QPointF(ev.position()),
                               QPointF(ev.globalPosition()))
                self._pressed_row = row
                self.update()
                ev.accept()
                return
        super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev) -> None:
        if self._press is not None:
            row, on_circle, at, at_screen = self._press
            moved = ev.position() - at
            if abs(moved.x()) + abs(moved.y()) > DRAG_AFTER:
                # A drag after all: pick the card up where the press was.
                self._press = self._pressed_row = None
                super().mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, at, at_screen,
                                                    Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
                super().mouseMoveEvent(ev)
                self.update()
            ev.accept()
            return
        hover = None if self._drag_from is not None else self._hit(ev.position())[0]
        if hover != self._hover_row:
            self._hover_row = hover
            self.setCursor(Qt.PointingHandCursor if hover is not None else Qt.ArrowCursor)
            self.update()
        super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev) -> None:
        if self._press is not None:
            row, on_circle = self._press[0], self._press[1]
            self._press = self._pressed_row = None
            hit, circle = self._hit(ev.position())
            if hit == row and row < len(self._shown):
                item = self._shown[row]
                if on_circle and circle:
                    self.toggle_done(item)
                elif not on_circle and item.link:
                    self._open(item.link)
            self.update()
            ev.accept()
            return
        super().mouseReleaseEvent(ev)

    def leaveEvent(self, ev) -> None:
        self._hover_row = None
        self.unsetCursor()
        super().leaveEvent(ev)

    # -- menu ------------------------------------------------------------- #
    def context_actions(self, menu) -> None:
        menu.addAction("Calendar feed…", self._ask_feeds)
        if self.courses():
            menu.addAction("Course names…", self._ask_courses)
        every = QAction("Show done", menu, checkable=True)
        every.setChecked(bool(self.config.get("show_done")))
        every.triggered.connect(self._show_done)
        menu.addAction(every)
        if self.feeds:
            menu.addAction("Refresh now", self.refresh)

    def _ask_feeds(self) -> None:
        text, ok = QInputDialog.getMultiLineText(
            self, "Due soon",
            "Your calendar feed's link. In Canvas: Calendar, then Calendar Feed at\n"
            "the bottom right. Any calendar feed works too (https:// or webcal://),\n"
            "one to a line. Keep the link private: it opens your calendar to anyone\n"
            "who has it. It's kept on this PC and used only to read the feed.",
            "\n".join(self.feeds))
        if not ok:
            return
        feeds = clean_feeds(text)
        if feeds != self.feeds:
            self.items, self.failed, self._ok = [], [], None   # nothing left from the old one
            self._fetched_at = 0.0
        self.config["feeds"] = feeds
        self.changed.emit()
        self.speak()
        self.update()
        self.refresh()

    def _ask_courses(self, run: Optional[Callable[[QDialog], int]] = None) -> None:
        """Name the feed's courses, each shown with its code and one of its
        assignments to tell it by. ``run`` stands in for exec() in the
        self-test."""
        codes = self.courses()
        if not codes:
            return
        names = self.config.get("courses")
        names = names if isinstance(names, dict) else {}
        dialog = QDialog(self)
        dialog.setWindowTitle("Course names")
        dialog.setMinimumWidth(460)
        layout = QVBoxLayout(dialog)
        intro = QLabel("Your calendar names each course by its code. Name them as "
                       "you'd like them shown; one assignment from each is there "
                       "to tell them apart.")
        intro.setWordWrap(True)
        layout.addWidget(intro)
        form = QFormLayout()
        fields: Dict[str, QLineEdit] = {}
        for code in codes:
            example = next((i.title for i in self.items if i.course == code), "")
            label = QLabel(f"{code}\n{example[:48]}{'…' if len(example) > 48 else ''}")
            label.setTextFormat(Qt.PlainText)          # feed text is never markup
            edit = QLineEdit(names.get(code, "") if isinstance(names.get(code), str) else "")
            edit.setPlaceholderText(code)
            edit.setMaxLength(NAME_LIMIT)
            form.addRow(label, edit)
            fields[code] = edit
        layout.addLayout(form)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        result = (run or (lambda d: d.exec()))(dialog)
        if result == QDialog.Accepted:
            self.config["courses"] = {code: " ".join(edit.text().split())[:NAME_LIMIT]
                                      for code, edit in fields.items() if edit.text().strip()}
            self.changed.emit()
            self.speak()
            self.update()
        dialog.deleteLater()

    def _show_done(self, on: bool) -> None:
        if on:
            self.config["show_done"] = True
        else:
            self.config.pop("show_done", None)
        self.changed.emit()
        self.speak()
        self.update()

    # -- drawing ---------------------------------------------------------- #
    def _look(self, now: float, shown: List[Due]) -> tuple:
        """What a paint would show, to tell whether one is needed."""
        done = self._done()
        return (dt.date.fromtimestamp(now), self._ok, bool(self.feeds), self.count(now),
                tuple((i.key, when_text(i, now), i.key in done) for i in shown[:12]))

    def _red(self) -> str:
        """Today's red, in the high-contrast form small text needs on glass."""
        return COURSE_COLOURS[self.palette_.dark][0]

    def _course_colour(self, code: str) -> str:
        codes = self.courses()
        if code not in codes:
            return self.palette_.accent
        colours = COURSE_COLOURS[self.palette_.dark]
        return colours[codes.index(code) % len(colours)]

    def _font(self, size: float, weight=QFont.Normal, caps: bool = False) -> QFont:
        f = self.font(size, weight)
        if caps:
            f.setCapitalization(QFont.AllUppercase)
            f.setLetterSpacing(QFont.PercentageSpacing, 104)
        return f

    @staticmethod
    def _spans(text: str, font: QFont, width: float) -> List[Tuple[int, int]]:
        """Where ``text`` breaks into lines ``width`` wide: (start, length)s."""
        layout = QTextLayout(text, font)
        layout.beginLayout()
        spans = []
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(width)
            spans.append((line.textStart(), line.textLength()))
        layout.endLayout()
        return spans

    def _wrapped(self, p, rect: QRectF, text: str, font: QFont, colour, lines: int) -> float:
        """``text`` in up to ``lines`` lines across ``rect``, the last cut with
        an ellipsis if it runs on. The height used."""
        fm = QFontMetricsF(font)
        spans = self._spans(text, font, rect.width())
        p.setFont(font)
        p.setPen(QColor(colour))
        step = fm.lineSpacing()
        shown = spans[:lines]
        for i, (start, length) in enumerate(shown):
            s = text[start:start + length].strip()
            if i == len(shown) - 1 and len(spans) > lines:
                s = fm.elidedText(text[start:].strip(), Qt.ElideRight, rect.width())
            p.drawText(QRectF(rect.left(), rect.top() + i * step, rect.width(), step),
                       Qt.AlignLeft | Qt.AlignVCenter, s)
        return len(shown) * step

    def _highlight(self, p, index: int, rect: QRectF) -> None:
        """A row under the pointer, or pressed, shows it."""
        if index == self._pressed_row:
            alpha = 30
        elif index == self._hover_row and self._press is None:
            alpha = 16
        else:
            return
        fill = QColor(self.palette_.text)
        fill.setAlpha(alpha)
        p.setPen(Qt.NoPen)
        p.setBrush(fill)
        p.drawRoundedRect(rect, 10, 10)

    def _circle(self, p, centre: QPointF, d: float, colour: str, done: bool,
                pressed: bool) -> None:
        """Reminders' circle in the course's colour: a ring to tick, and
        once ticked a dot in it."""
        ring = QRectF(centre.x() - d / 2, centre.y() - d / 2, d, d)
        p.save()
        p.setRenderHint(QPainter.Antialiasing, True)
        c = QColor(colour)
        if pressed and not done:
            fill = QColor(c)
            fill.setAlpha(70)
            p.setBrush(fill)
        else:
            p.setBrush(Qt.NoBrush)
        p.setPen(QPen(c, 1.6))
        p.drawEllipse(ring.adjusted(0.8, 0.8, -0.8, -0.8))
        if done:
            p.setPen(Qt.NoPen)
            p.setBrush(c)
            dot = d * 0.56
            p.drawEllipse(QRectF(centre.x() - dot / 2, centre.y() - dot / 2, dot, dot))
        p.restore()

    def _row(self, p, index: int, rect: QRectF, now: float, size: float,
             short: bool = False, day: bool = True, lines: int = 1) -> None:
        """An item as a row: its circle, its title, and under it when it's
        due - red if that's today - and its course in the course's colour."""
        pal = self.palette_
        item = self._shown[index]
        done = item.key in self._done()
        title_font = self._font(size, QFont.DemiBold)
        when_font = self._font(size - 2)
        step = QFontMetricsF(title_font).lineSpacing()
        when_h = QFontMetricsF(when_font).lineSpacing()
        d = 13.0 if size < 12 else 14.0
        x = rect.left() + d + 8
        w = max(1.0, rect.right() - x)
        lines = max(1, min(lines, len(self._spans(item.title, title_font, w))))
        top = rect.center().y() - (lines * step + 1 + when_h) / 2
        circle = QRectF(rect.left() - 6, rect.top(), d + 12, rect.height())
        self._rows.append((index, QRectF(rect), circle))
        self._highlight(p, index, rect.adjusted(-6, -2, 6, 2))
        pressed = index == self._pressed_row and bool(self._press and self._press[1])
        self._circle(p, QPointF(rect.left() + d / 2, top + step / 2), d,
                     self._course_colour(item.course), done, pressed)
        self._wrapped(p, QRectF(x, top, w, lines * step), item.title, title_font,
                      pal.text_faint if done else pal.text, lines)
        when = when_text(item, now, short, day)
        today = dt.date.fromtimestamp(item.due) == dt.date.fromtimestamp(now)
        line = QRectF(x, top + lines * step + 1, w, when_h)
        fm = QFontMetricsF(when_font)
        p.setFont(when_font)
        p.setPen(QColor(pal.text_faint if done else (self._red() if today else pal.text_dim)))
        when = fm.elidedText(when, Qt.ElideRight, w)
        p.drawText(line, Qt.AlignLeft | Qt.AlignVCenter, when)
        if item.course:
            used = fm.horizontalAdvance(when)
            gap = fm.horizontalAdvance("  ·  ")
            room = w - used - gap
            if room > fm.horizontalAdvance("MMM"):
                p.setPen(QColor(pal.text_faint))
                p.drawText(QRectF(x + used, line.top(), gap, when_h), Qt.AlignCenter, "·")
                p.setPen(QColor(pal.text_faint if done else self._course_colour(item.course)))
                p.drawText(QRectF(x + used + gap, line.top(), room, when_h),
                           Qt.AlignLeft | Qt.AlignVCenter,
                           fm.elidedText(self.course_name(item.course), Qt.ElideRight, room))

    def paint_content(self, p: QPainter, r: QRectF) -> None:
        self._rows = []
        now = self._now()
        self._shown = self.shown(now)
        self._painted = self._look(now, self._shown)
        if not self._shown:
            self._paint_empty(p, r)
        elif self.size_class == "small":
            self._paint_small(p, r, now)
        elif self.size_class == "medium":
            self._paint_medium(p, r, now)
        else:
            self._paint_large(p, r, now)

    def _count(self, p, rect: QRectF, size: float, align) -> None:
        p.setFont(self._font(size, QFont.Bold))
        p.setPen(QColor(self.palette_.accent))
        p.drawText(rect, align, str(self.count(self._now())))

    def _paint_empty(self, p, r: QRectF) -> None:
        pal = self.palette_
        self.label(p, QRectF(r.left(), r.top(), r.width(), 12), "Due soon")
        if not self.feeds:
            lines = ("Add your calendar", "Right-click, then Calendar feed…, to paste its link.")
        elif self._ok is False:
            lines = ("Couldn't reach your calendar", "Trying again in a couple of minutes.")
        elif self._ok:
            lines = ("Nothing due", "You're all caught up.")
        else:
            # Before the first fetch lands: the shape of what's coming.
            bar = QColor(pal.text)
            bar.setAlpha(38)
            rows = 2 if self.size_class != "large" else 5
            x = r.left() + (r.width() * 0.34 if self.size_class == "medium" else 0)
            top = r.top() + (6 if self.size_class == "medium" else 28)
            step = (r.bottom() - top) / rows
            p.setPen(Qt.NoPen)
            for i in range(rows):
                y = top + i * step + step / 2 - 12
                p.setBrush(Qt.NoBrush)
                p.setPen(QPen(bar, 1.6))
                p.drawEllipse(QRectF(x + 0.8, y + 0.8, 11.4, 11.4))
                p.setPen(Qt.NoPen)
                p.setBrush(bar)
                p.drawRoundedRect(QRectF(x + 21, y + 1, (r.right() - x - 21) * 0.8, 10), 5, 5)
                p.drawRoundedRect(QRectF(x + 21, y + 17, (r.right() - x - 21) * 0.45, 8), 4, 4)
            return
        # Wrapped: "Couldn't reach your calendar" is wider than a small card.
        used = self._wrapped(p, QRectF(r.left(), r.top() + 22, r.width(), 44), lines[0],
                             self._font(12.5, QFont.DemiBold), pal.text, 2)
        top = r.top() + 22 + used + 3
        p.setFont(self.font(10))
        p.setPen(QColor(pal.text_dim))
        p.drawText(QRectF(r.left(), top, r.width(), max(0.0, r.bottom() - top)),
                   Qt.AlignLeft | Qt.AlignTop | Qt.TextWordWrap, lines[1])

    def _paint_small(self, p, r: QRectF, now: float) -> None:
        """The count, then the two soonest, a title running to two lines
        where there's room."""
        self.label(p, QRectF(r.left(), r.top(), r.width() * 0.7, 12), "Due soon")
        self._count(p, QRectF(r.left(), r.top() - 7, r.width(), 30), 20, Qt.AlignRight | Qt.AlignVCenter)
        top = r.top() + 28
        count = min(2, len(self._shown))
        step = (r.bottom() + 4 - top) / 2
        for i in range(count):
            self._row(p, i, QRectF(r.left(), top + i * step, r.width(), step), now, 11,
                      short=True, lines=2 if step >= 48 else 1)

    def _paint_medium(self, p, r: QRectF, now: float) -> None:
        """The count large on the left, what's due today under it; the next
        three beside it."""
        pal = self.palette_
        side = 92.0
        self.label(p, QRectF(r.left(), r.top(), side, 12), "Due soon")
        self._count(p, QRectF(r.left(), r.top() + 14, side, 46), 34, Qt.AlignLeft | Qt.AlignVCenter)
        today = dt.date.fromtimestamp(now)
        done = self._done()
        due_today = sum(1 for i in self.items if i.due > now and i.key not in done
                        and dt.date.fromtimestamp(i.due) == today)
        if due_today:
            note, colour = f"{due_today} today", self._red()
        else:
            nxt = next((i for i in self._shown if i.key not in done), None)
            note = f"Next: {day_text(dt.date.fromtimestamp(nxt.due), today, True)}" if nxt else ""
            colour = pal.text_dim
        if note:
            p.setFont(self._font(10, QFont.DemiBold))
            p.setPen(QColor(colour))
            p.drawText(QRectF(r.left(), r.bottom() - 18, side, 18),
                       Qt.AlignLeft | Qt.AlignVCenter, note)
        x = r.left() + side + 12
        count = min(3, len(self._shown))
        step = (r.height() + 4) / 3
        for i in range(count):
            self._row(p, i, QRectF(x, r.top() - 2 + i * step, r.right() - x, step), now, 11.5)

    def _paint_large(self, p, r: QRectF, now: float) -> None:
        """As many as fit, under a heading for each day: Today in red,
        Tomorrow, the weekday, then the date."""
        pal = self.palette_
        self.label(p, QRectF(r.left(), r.top(), r.width() * 0.7, 12), "Due soon")
        self._count(p, QRectF(r.left(), r.top() - 7, r.width(), 30), 22, Qt.AlignRight | Qt.AlignVCenter)
        today = dt.date.fromtimestamp(now)
        head_h, row_h = 22.0, 40.0
        y = r.top() + 30
        last_day = None
        for i, item in enumerate(self._shown):
            day = dt.date.fromtimestamp(item.due)
            heading = day != last_day
            need = row_h + (head_h if heading else 0)
            if y + need > r.bottom() + 6:
                break
            if heading:
                text = day_text(day, today)
                if (day - today).days >= 7:
                    text = f"{day.strftime('%a')} {text}"
                p.setFont(self._font(8.5, QFont.DemiBold, caps=True))
                p.setPen(QColor(self._red() if day == today else pal.text_dim))
                p.drawText(QRectF(r.left(), y + 4, r.width(), head_h - 4),
                           Qt.AlignLeft | Qt.AlignVCenter, text)
                y += head_h
                last_day = day
            self._row(p, i, QRectF(r.left(), y, r.width(), row_h), now, 12, day=False)
            y += row_h
