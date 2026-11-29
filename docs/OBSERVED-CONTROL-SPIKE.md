# Optional observed control

Setting `tool-computer-use.config.observed_control: true` exposes
`computer.observe` and `computer.act` on a local Linux X11 desktop or the
Windows desktop attached to the local WSL2 backend. Install Tesseract in the
environment running the tool. For WSL2 this is the Linux distribution. The
observer reads the same monitor and scaled screenshot as the ordinary computer
tool. OCR supplies labeled regions in that image. Candidates include single and double clicks on a region,
typing into the currently focused field, bounded key presses (`Tab`, `Return`,
`Escape`, `ctrl+a`, `ctrl+s`, `BackSpace`, `Down`, `Up`), scrolling up/down, wait,
and controller-only DONE/BLOCKED. On Windows the `win` key candidate opens or
closes Start. Focus the intended field before typing. The existing computer
executor translates each selected region to screen coordinates and checks each
action before dispatch.

Each double click is one canonical desktop action on the observed region. A wait
keeps the revision age and target checks, and lets the desktop repaint while the
controller waits for its next observation.

On Windows, a stable foreground window also supplies its title and its visible
rectangle on the selected monitor. The observer reads that portion of the same
screen capture at native resolution before the full desktop is scaled down.
Compact windows keep their original pixels. Larger crops are downsampled to a
maximum edge of 1280 pixels. The observer also looks for sparse text and checks
conflicting or missing labels against their own cropped pixels. Large foreground
words get an additional read at a consistent glyph height. Changing a large
label or adding one found only by the sparse pass requires two matching readings,
using single-line and single-word segmentation. The label keeps its original
screen rectangle. A popup covering the window appears in the crop.
[Tesseract segmentation and borders](https://tesseract-ocr.github.io/tessdoc/ImproveQuality.html)
Window titles provide context. Text verification uses pixels. A click inside a
Windows foreground OCR region requires the same native window handle, title,
bounds, input context and every pixel of the visible window on the selected
monitor. This allows the taskbar or another background window to repaint.
Desktop-wide OCR targets still require the original desktop image. If coordinate
rounding lands a foreground click outside its native window, both images must match.

Before typing, Windows can also identify the child window receiving keyboard
input. The reader samples that handle on both sides of the same capture, checks
that it belongs to the active foreground window, and verifies it again before
the first character. An unchanged, fully visible window can accept typing while
the taskbar repaints. A partially visible recipient also requires the original
desktop image. If the initial capture lacks keyboard-focus evidence, typing uses
its existing desktop-image check. A change to previously verified focus stops
typing even when the pixels are identical.
[Windows GUI thread information](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-getguithreadinfo)

Act resolves an owned observation/candidate into the canonical computer action.
Existing exact-action approval, read-only policy, announcement, presence/halt,
target binding and coordinate conversion remain authoritative. After approval and
presence waits, the executor verifies the same target and its observed pixels immediately
before input. Selection, initial validation and final dispatch see the same
visible operator controls. A window that touches the disclosure bar therefore
includes it in every comparison. A changed window or an occluding popup still
invalidates the original selection. Observations older than 15 seconds are rejected at initial
validation. An initially valid proof may survive a longer exact-action approval
wait only if target identity, authority and pixels still match before input.
Public observation mutation cannot rewrite stored candidates.
An observed action rejected during final validation returns the failed check
in its `detail` field alongside the canonical reason.

Guarded typing checks the screen after the first per-keystroke presence wait,
before the first character. Later characters retain per-keystroke presence, halt,
target and active-proof checks; they do not compare against the initial pixels,
because typing itself changes the screen. Retargeting or revocation before input
stops dispatch. Interruption after a prefix may have landed returns unknown,
without replay. Unguarded typing also rechecks the proof immediately before its
canonical backend call. Uncertain canonical execution always returns unknown.

Whole-screen equality is conservative. Animations, cursors and overlays may cause
frequent stale results. Offline tests use fake capture/input and synthetic approval
and presence waits; they qualify authority and dispatch ordering, not physical
desktop operation. Live human coexistence, accessibility controls, desktop typing
and other platforms need separate qualification. Existing individual tools remain
the first-class recovery path.
