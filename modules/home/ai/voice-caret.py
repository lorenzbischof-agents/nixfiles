"""Pulse a few dots at the text cursor while auto-dictate records.

auto-dictate types through wtype, which never learns where the caret is.
Sway does: it places an input method's popup at the cursor rectangle the
focused app reports through text-input-v3. So while a segment is recorded,
this registers as the seat's input method (zwp_input_method_v2), without
grabbing the keyboard, so typing goes to apps as before, and commits nothing.
Its popup surface shows the dots just below the caret, but only while Sway
says a text field is active.

Between segments it is no input method at all: apps get text-input's leave
and go back to how they run without one, and each segment's enter has the
app report where its caret is now. Only one input method can run on a seat:
with another (fcitx5, ibus) running, it says so and shows nothing.

auto-dictate writes its state to stdin, one line each time it changes:
"recording" shows the dots, anything else hides them; end of input exits.

Usage: voice-caret RRGGBB
"""

import math
import mmap
import os
import select
import sys
import time

import numpy as np
from pywayland.client import Display
from pywayland.protocol.wayland import WlCompositor, WlSeat, WlShm
from wayland_im.input_method_unstable_v2 import ZwpInputMethodManagerV2

# Logical pixels. The popup's top-left corner sits at the caret's bottom-left,
# so the dots hang just under where the next word lands.
DOTS = 3
DIAMETER = 4
GAP = 3
TOP = 2  # clear of the caret's own underline
WIDTH = DOTS * DIAMETER + (DOTS - 1) * GAP
HEIGHT = TOP + DIAMETER
# Drawn at 2x and left to Sway to scale: framework's panel runs at 2.
SCALE = 2
PERIOD = 1.2  # seconds for the wave to run across the dots once
# The globals bound, at the versions used.
WANT = {WlCompositor: 4, WlShm: 1, WlSeat: 1, ZwpInputMethodManagerV2: 1}

color = np.frombuffer(bytes.fromhex(sys.argv[1]), np.uint8) / 255

display = Display()
display.connect()
found = {}


def on_global(registry, name, interface, version):
    for cls, want in WANT.items():
        if interface == cls.name and cls not in found:
            found[cls] = registry.bind(name, cls, min(version, want))


registry = display.get_registry()
registry.dispatcher["global"] = on_global
display.roundtrip()


def die(message):
    """Exit past Python's teardown, which frees the proxies after the
    connection and crashes."""
    print(f"voice-caret: {message}", file=sys.stderr)
    os._exit(1)


if missing := [c.name for c in WANT if c not in found]:
    die(f"the compositor lacks {', '.join(missing)}")


class Buffer:
    """One shm buffer, free again once Sway releases it."""

    def __init__(self, w, h):
        stride = w * 4
        size = stride * h
        fd = os.memfd_create("voice-caret")
        os.ftruncate(fd, size)
        self.pixels = np.ndarray((h, w, 4), np.uint8, mmap.mmap(fd, size))
        pool = found[WlShm].create_pool(fd, size)
        self.buffer = pool.create_buffer(0, w, h, stride, WlShm.format.argb8888)
        pool.destroy()
        os.close(fd)
        self.busy = False
        self.buffer.dispatcher["release"] = self.release

    def release(self, _):
        self.busy = False


w, h = WIDTH * SCALE, HEIGHT * SCALE
# Sway holds one while the other is drawn.
buffers = [Buffer(w, h) for _ in range(2)]
ys, xs = np.mgrid[0:h, 0:w].astype(np.float32) + 0.5
centres = [
    ((i * (DIAMETER + GAP) + DIAMETER / 2) * SCALE, (TOP + DIAMETER / 2) * SCALE)
    for i in range(DOTS)
]


def draw(pixels, t):
    """Dots that swell and brighten in turn, left to right."""
    alpha = np.zeros((h, w), dtype=np.float32)
    for i, (cx, cy) in enumerate(centres):
        phase = 0.5 + 0.5 * math.sin(2 * math.pi * (t / PERIOD - i / DOTS))
        radius = (0.55 + 0.45 * phase) * DIAMETER / 2 * SCALE
        d = np.hypot(xs - cx, ys - cy)
        dot = np.clip(radius - d + 0.5, 0, 1) * (0.35 + 0.65 * phase)
        alpha = np.maximum(alpha, dot)
    # Premultiplied little-endian ARGB: B, G, R, A in memory.
    pixels[..., 3] = alpha * 255
    pixels[..., 2::-1] = alpha[..., None] * color * 255


class Caret:
    """The input method of one segment, and its popup."""

    warned = False  # that another input method holds the seat

    def __init__(self):
        self.method = found[ZwpInputMethodManagerV2].get_input_method(found[WlSeat])
        self.surface = found[WlCompositor].create_surface()
        self.surface.set_buffer_scale(SCALE)
        self.popup = self.method.get_input_popup_surface(self.surface)
        self.active = self.pending = False
        self.refused = False  # another input method holds the seat
        self.frame = None  # the frame callback waited on while shown
        d = self.method.dispatcher
        d["activate"] = lambda _: setattr(self, "pending", True)
        d["deactivate"] = lambda _: setattr(self, "pending", False)
        d["done"] = self.done
        d["unavailable"] = self.unavailable

    def done(self, _):
        """Sway's state is applied: show the dots while a text field is active."""
        if self.pending == self.active:
            return
        self.active = self.pending
        if self.active:
            self.draw()
        else:
            self.stop_frames()
            self.surface.attach(None, 0, 0)
            self.surface.commit()

    def unavailable(self, _):
        # Sway made no popup for it either, and destroying one it lacks is
        # a protocol error.
        self.refused = True
        if not Caret.warned:
            print("voice-caret: another input method runs: no caret", file=sys.stderr)
            Caret.warned = True

    def draw(self, *_):
        """Draw the next frame, and ask Sway when to draw the one after."""
        self.frame = None
        if not self.active:
            return
        free = next((b for b in buffers if not b.busy), None)
        if free is not None:
            draw(free.pixels, time.monotonic())
            free.busy = True
            self.surface.attach(free.buffer, 0, 0)
            self.surface.damage_buffer(0, 0, w, h)
        self.frame = self.surface.frame()
        self.frame.dispatcher["done"] = self.draw
        self.surface.commit()

    def stop_frames(self):
        if self.frame is not None:
            self.frame.destroy()
            self.frame = None

    def destroy(self):
        self.stop_frames()
        if not self.refused:
            self.popup.destroy()
        self.surface.destroy()
        self.method.destroy()


caret = None
fd = display.get_fd()
stdin = sys.stdin.fileno()
os.set_blocking(stdin, False)
pending = b""
try:
    while True:
        display.dispatch(block=False)
        display.flush()
        ready, _, _ = select.select([fd, stdin], [], [])
        if fd in ready:
            display.read()
        if stdin in ready:
            data = os.read(stdin, 4096)
            if not data:
                break
            *lines, pending = (pending + data).split(b"\n")
            if not lines:
                continue
            recording = lines[-1].strip() == b"recording"
            if recording and caret is None:
                caret = Caret()
            elif not recording and caret is not None:
                caret.destroy()
                caret = None
except Exception as e:  # Sway went away, or a protocol error
    die(e)
display.flush()
os._exit(0)
