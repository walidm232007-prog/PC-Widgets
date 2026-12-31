"""What's new in each release: one text for the app's What's new window
(widgets/ui/whatsnew.py) and for the release's page on GitHub.

Every release needs an entry here, newest first. The self test fails without
one for VERSION, and the release workflow runs the self test, so an update
can't go out with nothing to say.

- ``features``: what gets a picture. ``art`` names the picture drawn for it in
  widgets/ui/whatsnew.py. Leave them out of a release that only fixes things,
  and the window is a short list.
- ``also``: the smaller changes and the fixes, a sentence each.

    python -m widgets.releases 1.2.1        prints that release's, as Markdown
                                            (or --out FILE writes it)
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import List, Tuple


@dataclass(frozen=True)
class Feature:
    title: str
    text: str
    art: str


@dataclass(frozen=True)
class Release:
    version: str
    features: Tuple[Feature, ...] = ()
    also: Tuple[str, ...] = ()


RELEASES: Tuple[Release, ...] = (
    Release("1.2.1", also=(
        "Your widgets stay on the desktop when you press Win+D.",
        "What's new opens once after each update. See it again in Settings › Updates.",
        "Fixed a fault that could, now and then, crash the app.",
    )),
    Release("1.2.0", features=(
        Feature("The Shelf",
                "Drag files to the top of your main display and they wait there until you "
                "drag them out. Ctrl+Alt+S opens it from anywhere.", "shelf"),
        Feature("Timer", "A timer, a stopwatch, focus sessions and a countdown, in one widget.",
                "timer"),
        Feature("Headlines", "The latest stories from the news feeds you choose.", "headlines"),
        Feature("Due soon", "What's due next, from a calendar feed such as Canvas's.", "duesoon"),
        Feature("Photo clock", "The time stands behind whoever is in your photo. "
                "Drag its corner to stretch the numbers.", "photoclock"),
        Feature("Glass text", "Large numbers can be glass on five widgets. "
                "Right-click one, then Text › Large text.", "glasstext"),
        Feature("Dock magnification", "Icons in the Glass Dock grow under the pointer. "
                "Set how far in Settings › Glass Dock.", "magnify"),
    ), also=(
        "The dock keeps taking clicks after a previewed window closes, and other windows "
        "no longer end up on top of it.",
    )),
)

# The last release before this window existed. A copy with no record of what it
# has shown is told about everything since.
BEFORE = "1.1.1"


def key(version: str) -> Tuple[int, ...]:
    """'1.2.0' as (1, 2, 0), to compare; nonsense comes before everything."""
    try:
        parts = [int(p) for p in str(version).split(".")]
    except ValueError:
        return (0, 0, 0)
    return tuple(parts + [0] * (3 - len(parts)))


def between(seen: str, current: str) -> List[Release]:
    """The releases after ``seen``, up to ``current``: what an update brought,
    those it skipped over included."""
    return [r for r in RELEASES if key(seen) < key(r.version) <= key(current)]


def lately(current: str) -> List[Release]:
    """What Settings shows: this release and the others of its series (1.2)."""
    return [r for r in RELEASES if key(r.version)[:2] == key(current)[:2]
            and key(r.version) <= key(current)]


def markdown(version: str) -> str:
    """One release's entry for its GitHub page. KeyError if it has none."""
    found = next((r for r in RELEASES if r.version == version), None)
    if found is None:
        raise KeyError(f"widgets/releases.py has no entry for {version}")
    lines = [f"### What's new in {version}", ""]
    lines += [f"- **{f.title}.** {f.text}" for f in found.features]
    lines += [f"- {text}" for text in found.also]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    text = markdown(sys.argv[1])
    if sys.argv[2:3] == ["--out"]:
        with open(sys.argv[3], "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
    else:
        sys.stdout.reconfigure(encoding="utf-8")
        print(text, end="")
