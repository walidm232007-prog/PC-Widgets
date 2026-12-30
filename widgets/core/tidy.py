"""
tidy.py
=======
Python's garbage collection, kept to the interface's thread.

Python frees most things the moment nothing refers to them. What refers to
itself in a circle - and a widget with a timer that calls it does - waits for
the garbage collector, which runs on whichever thread happens to allocate next.
Here that is often a background one: watching the music, or looking for the
subject of a photo. Qt allows a widget to be destroyed only on the thread it was
made on, and one destroyed elsewhere takes the app down at some later moment
with nothing in Python to show for it.

So the automatic collection is off, and a timer on the interface's thread
collects instead, by Python's own measure of when it's due.
"""

from __future__ import annotations

import gc

from PySide6.QtCore import QObject, QTimer

EVERY = 1000            # ms


def tidy() -> int:
    """Collect whatever is due. Returns the generation, or -1 for nothing."""
    counts, limits = gc.get_count(), gc.get_threshold()
    for gen in (2, 1, 0):
        if counts[gen] > limits[gen] > 0:
            gc.collect(gen)
            return gen
    return -1


def keep_to_this_thread(parent: QObject) -> QTimer:
    """Collect on this thread from now on, for as long as ``parent`` lives."""
    gc.disable()
    timer = QTimer(parent)
    timer.timeout.connect(tidy)
    timer.start(EVERY)
    return timer
