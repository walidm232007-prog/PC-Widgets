# Shelf - the design

Drag a file to the top of the screen and let go: it waits on the Shelf, a
small island at the top centre of the main display, until you drag it out to
wherever it is going. The Shelf is a place to put something down for a moment
while you open the folder, the chat or the email it is going to. You don't
have to arrange two windows side by side first.

It is the same island Drop uses (DROP.md, "The island"), drawn the same way:
a black pill with a fine edge, a ring on the left, the name in the middle and
a picture on the right. The Shelf is yellow (`#FFD60A`) so it never reads as
Drop's blue. The look, the four choices under "What it keeps" and the order of
work were settled with the developer on a mockup on 2026-12-06.

Turn it off in **Settings -> Shelf**, or untick **Shelf** in the tray menu. It
is on by default. Turning it off takes the island away and stops watching the
mouse; what was on the Shelf is kept for when it comes back.

## What it keeps

- **It remembers where a file is; it doesn't copy it.** A file or folder
  dropped from Explorer or the desktop stays where it was, and the Shelf holds
  its path. Nothing is duplicated, and a 4 GB video lands as fast as a note.
- **It copies only what would otherwise vanish.** A picture dragged from a web
  page isn't a file anywhere: the browser hands over its bytes. Those are
  written into the Shelf folder during the drop. So is a file that a program
  put in a temp folder for the drag, which it will delete later. And so is a
  file or folder on a USB stick, a memory card or a disc, so the stick can be
  pulled out ("Off a USB stick", below).
- **A file that is moved or deleted by something else becomes a Missing
  tile.** That is the price of remembering rather than copying. The tile says
  so and its X clears it.
- **A file dragged out and moved leaves the Shelf; one copied out stays.**
- **One island for everything.** When Drop arrives, it takes the pill while a
  file comes in and the Shelf waits beside it as a circle with its count; a
  drag offers Keep on the left and Send on the right. Not built yet.

The Shelf never moves, renames or deletes a file of yours by itself. What you
drag out is moved or copied by whatever you drop it on, as it would be from
Explorer. Its own copies live
in the Shelf folder, and taking one off the Shelf sends it to the Recycle Bin,
so a Clear clicked by mistake can still be undone from there.

Whenever the Shelf answers a drag, it says Copy (or Link where Copy isn't
offered), never Move. Explorer deletes the originals after a drop that was
answered with Move.

## The island

Sizes are at 100% scale. The window is 560 x 220, fixed, at the top centre of
the main display. The island is drawn inside it, and the rest is see-through
and lets the mouse through. Growing and shrinking happen in the paint, not by
resizing the window, which stutters.

| | the island | size |
|---|---|---|
| 1 | Nothing on the Shelf: nothing on screen | |
| 2 | A file is dragged to the top: the pill comes down with a 1.5 px yellow edge. The ring's track is white at 22% with a yellow tray arrow inside. "Drop to keep" over "on the Shelf". What is being dragged is on the right: a 30 px picture with up to two 26 px ones fanned behind it | 300 x 44 |
| 3 | Over the island: it grows a little, the edge goes to 2 px and the ring fills yellow. The second line says what is coming: "IMG_4021.jpg", "3 photos", "2 items" | 324 x 50 |
| 4 | Let go: the edge goes back to white at 18% and the count bounces into the ring. "3 photos" over "On the Shelf" ("On the Shelf · 5 items" if more was there already, "Already on the Shelf" if every file was). After 2.6 s it settles into 5 | 300 x 44 |
| 5 | While it holds files: the small pill. The newest file's picture (22 px, 6 px corners, 10 px from the end) and the count in yellow, centred in the space left. Clicks go through it to whatever is underneath, such as a tab or a title bar | 66 x 32 (74 from 10 files) |
| 6 | The pointer rests on the pill for 0.35 s: the Shelf opens, newest first. Across the top are the ring with the count, "Shelf", "3 items · drag one out to use it" and Clear. Below are 64 px tiles with 12 px corners and the name under each, in a row that scrolls sideways. The X on the tile under the pointer takes that one off. It closes 0.35 s after the pointer leaves | 452 x 152, corners 30 |
| 7 | A file moved or deleted by something else: its tile is a faded page with a red ring and "Missing" in red, and the header says "one has gone missing" | |

The previews sit concentric with the round end of the pill: the gap round the
curve equals the gap above and below, so the inset is the pill's corner radius
minus the preview's (10 px in the small pill, 15 px in the 44 px ones, 18 px in
the 50 px one).

**Motion.** Size and corners change in 0.34 s on a curve that overshoots a
little (the cubic Bezier 0.3, 1.35, 0.6, 1). The island arrives and leaves by
scaling from 55% at the top edge while it fades, in 0.25 s. The edge and the
shadow change in 0.2 s. New content fades in over 0.2 s. The count arriving in
the ring is the symbol change Apple uses: the old symbol shrinks to 30% and
fades out in 0.13 s, then the new one fades in and bounces - up to 130%, back
to 90%, to 106%, then still - in 0.55 s. Everything steps on the main
display's own refresh, as the dock does (`widgets/core/frameclock.py`).

**Full-screen apps.** While one covers the main display
(`winapi.fullscreen_monitor()`, which the board's quiet mode already uses),
the island is hidden and the mouse isn't watched, beyond the one look a second
that notices the game has gone.

**No opening by accident.** The pill only opens for a pointer that stays on it,
because the top of the screen is where tabs and title bars are. It doesn't open
in the 1.2 s after a drop, so the pill coming down under a pointer that just
let go doesn't spring open.

**Taking the mouse.** The window is solid only while a drag is being caught
and while the pointer is inside the open Shelf. The small pill never is, so its
hover is read from the pointer's position rather than from mouse events. When
the button is let go over the island it stays solid for 0.15 s more, because
the drop itself arrives from the other program a moment after.

## Noticing a drag without eating clicks

Windows has no "a drag has started" event that another program can hear. A
window learns of a drag only when the pointer passes over it. But a window
parked at the top of the screen would take every click aimed at the tabs and
title bars beneath it.

So `widgets/core/dragwatch.py` polls the mouse buttons and the pointer, about
thirty times a second (fifteen milliseconds apart while a button is held).
Only when a button is already held, the press began somewhere else, and the
drag touches the very top edge right above the island, does the island become
a drop target. It is then hit-testable across a 520 x 150 catch area round the
island, painted at alpha 1 so the eye can't see it but Windows can. It goes
back to letting everything through the moment the button is let go, so it can
never take a click. A window being moved or sized, a menu, and a press that
started in that strip are left alone.

What a test on a real desk showed (2026-12-06, `tools/shelf_drag_test.py`):

- Explorer and browser drags reached the island within 0.15 s of touching the
  top. Both were held by OLE's capture window (`CLIPBRDWNDCLASS`) with the
  shell's drag picture showing.
- An Explorer tab drag showed neither sign, yet still raised the catcher. So
  the island doesn't trust signs: the first time a drag reaches it, it looks at
  what the drag carries. If that isn't a file, the island stands down at once
  and stays down until the button is let go, so that drag reaches whatever is
  underneath.
- In every one of four drops the pointer slipped off a 400 x 64 catcher once or
  more before letting go. Hence the bigger catch area once the island is out.
  When the drag does leave it, the island waits 0.4 s before going, so
  overshooting a little doesn't make it vanish.
- Window drags to the top were let through, so Windows' snap layouts still
  open.

## Reading a drop

Qt can't read what a browser hands over. A picture dragged from a page arrives
as a virtual file: a `FileGroupDescriptorW` naming it and `FileContents`
holding it, with no path anywhere. Qt asks for `FileContents` with `lindex` -1,
and Chromium and Explorer only answer for the file's own index, so Qt gets
nothing. So the island doesn't use Qt's drag and drop. `widgets/core/oledrop.py`
registers its own `IDropTarget` on the island's window (plain ctypes, no new
dependency) and reads the formats itself:

- `CF_HDROP` - real paths. These win. Explorer also offers each file as a
  virtual one with the same name and size, and those are ignored whenever real
  paths are there.
- `FileGroupDescriptorW` + `FileContents`, asked for one index at a time, as a
  block of memory or a stream - a browser's picture. Up to 64 MB each.
- `UniformResourceLocatorW` - the page or link it came from, kept with the copy.

Seen from Chrome and Edge: an image dragged from a page is a virtual file only,
with no size given. Dragged from Google Images' results, it is the small
preview ("images.jpg") wrapped in a link to the result. The full picture comes
from the big preview that opens when a result is clicked.

## Off a USB stick

The copying is done on a thread (`widgets/core/shelfcopy.py`), one thing after
another, since a stick is slow and a video is big. The item is on the Shelf at
once, at its place on the stick, with a yellow ring filling over its picture. The
island says "Copying · leave the drive in", then "Copied · the drive can go".

- *Whole or not at all.* A copy is made in `<id>.part` and renamed to `<id>` once
  every byte is there. Half a copy is never offered, and one left by a power cut
  is cleared away before the next copy.
- *Pulled out half way,* it is a Missing tile. Put the stick back and the copying
  starts again, also after a restart.
- *Too big* - over 4 GB, or enough to leave the PC less than 2 GB free - stays on
  the stick, and the island says so. A whole drive dropped on it is only
  remembered.
- While it is being copied it can be dragged out, but only as a copy.
- "Removable" is Windows' word for it. Most USB hard drives and SSDs call
  themselves fixed, and are treated as the PC's own disks: remembered in place.

## Out of the Shelf

A file is offered as Explorer offers one: Copy, Move and Link. The place it's
dropped on picks. A folder on the same drive moves it, one on another drive
copies it, and Ctrl and Shift choose, as ever. A web page or a chat takes a copy.

What the drop says it did is no guide. Explorer moves the file itself and then
answers "nothing", the same as for a drag given up; tried on Windows 11
(2026-12-25), and checked by the self-test. So the Shelf looks at the disk, at
once and a few more times over ten minutes, because a big file takes a while to
reach another drive. If the file has gone from where it was, it was moved, and it
leaves the Shelf. If it is still there, it stays. The Shelf itself deletes nothing
either way.

## Send to, and Ctrl+Alt+S

*Send to* is a folder of shortcuts, and Explorer adds the paths of what was sent
to the shortcut's command line. Ours runs `--shelf`. If the app is already
running, that second launch hands the paths over with `WM_COPYDATA`, to the same
hidden window a second launch knocks on, and ends. Otherwise it becomes the app,
without its window. Any program could send that message, so its size and marker
are checked, and all it can do is put a file that exists on the Shelf.

The shortcut is put there when the Shelf is on and taken out when it's switched
off or the app is uninstalled. One somebody deleted isn't put back at the next
start, and a "Shelf" that isn't ours is never touched.

*Ctrl+Alt+S* opens the Shelf even when it's empty, with a dashed frame saying
where to drop. Differences from opening it with the pointer:

- it stays until the pointer has been on it and left, or the keys are pressed
  again, and lets clicks through until the pointer arrives;
- it is a drop target as it stands. A drag comes straight on to it, with no need
  to touch the edge, and it keeps its size, with a yellow edge;
- a drop shows as a tile, so the island doesn't announce it as well.

AltGr is Ctrl+Alt to Windows, so on a keyboard where AltGr+S types a letter the
keys aren't taken. Nor are they while the Shelf is off.

## Where things are kept

- The list: `shelf.json` beside `board.json` in `%APPDATA%\PCWidgets`, with a
  second copy in the app's own folder, written the same careful way as the
  layout (see `store.py`). Newest last on disk, newest first on screen.
- The copies: `%LOCALAPPDATA%\PCWidgets\Shelf`, one folder per item so a
  picture keeps its own name when it is dragged out.

## Order of work

- **M1 (done):** the drag watcher and a stand-alone test app,
  `tools/shelf_drag_test.py`, tried on a real desk.
- **M2 (done):** this island in the board. Every state above, the list kept across
  restarts, its own drop target, browser pictures and temp files copied, the
  switch in Settings and the tray.
- **M3 (done):** files out the way Explorer does it: dragged within a drive they move,
  and leave the Shelf; across drives they copy, and stay. Files on removable
  drives are copied in. Copies leave the Shelf folder when moved out.
- **M4 (done):** "Shelf" in Explorer's Send to menu, Ctrl+Alt+S, and a section in
  the README.

## Testing without a mouse

`python main.py --selftest` walks the drag watcher through made-up pointer
paths, checks what a drop keeps against the rules above, reads paths and a
virtual file through the real `IDropTarget` from a shell data object made in
the test, and renders every state of the island to `_selftest/`.
`tools/shelf_drag_test.py` is still there for trying a real desk: it logs what
each drag carried and the signs Windows gave.
