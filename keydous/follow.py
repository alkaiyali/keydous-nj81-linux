"""Music and screen follow streams for the Keydous NJ81 (Linux, stdlib only).

Music follow:
  - captures the PipeWire monitor (system audio) via ``pw-record``
  - runs a pure-Python radix-2 FFT over 512-sample windows
  - derives the 32 band levels the firmware expects for LED modes 20/22
  - streams ``SET_AUDIO (0x0D)`` reports at ~30 fps

Screen follow:
  - captures the X11 root window via a minimal stdlib X client
    (XGetImage, no external tools)
  - averages the desktop into one RGBA color
  - streams ``SET_WINDOS (0x0E)`` reports at ~16 fps (LED mode 21)

Nothing is installed or modified on the host; audio is only read from the
monitor node and the screen is only sampled.
"""

import json
import math
import os
import re
import socket
import struct
import subprocess
import threading

from . import checksum


class FollowError(Exception):
    pass


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _run_text(cmd, timeout=10):
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout).stdout
    except Exception:
        return None


def _monitor_node():
    """Find the PipeWire monitor for the default sink's system audio.

    Prefers ``pw-dump`` (it carries real node names and default metadata),
    falls back to ``wpctl status`` + ``wpctl inspect`` for the default sink's
    node.name. Returns an id or ``<node.name>.monitor`` target for
    ``pw-record --target``.
    """
    out = _run_text(["pw-dump"])
    if out:
        try:
            objects = json.loads(out)
            if isinstance(objects, list):
                sinks = {}       # node id -> node.name (Audio/Sink)
                monitors = {}    # monitor node.name -> node id
                default_name = None
                for node in objects:
                    if not isinstance(node, dict):
                        continue
                    info = node.get("info")
                    props = (info.get("props") if isinstance(info, dict)
                             else None) or {}
                    cls = props.get("media.class")
                    name = str(props.get("node.name", ""))
                    nid = node.get("id")
                    if cls == "Audio/Sink" and name:
                        sinks[nid] = name
                    elif cls == "Audio/Source" and name.endswith(".monitor"):
                        monitors[name] = nid
                for obj in objects:
                    if not isinstance(obj, dict):
                        continue
                    if obj.get("type") != "PipeWire:Interface:Metadata":
                        continue
                    mprops = obj.get("props") or {}
                    if (isinstance(mprops, dict)
                            and mprops.get("metadata.name") != "default"):
                        continue
                    for entry in obj.get("metadata") or []:
                        if (not isinstance(entry, dict)
                                or entry.get("key") != "default.audio.sink"):
                            continue
                        val = entry.get("value")
                        if isinstance(val, str):
                            try:
                                val = json.loads(val)
                            except ValueError:
                                val = {"name": val}
                        if isinstance(val, dict):
                            default_name = (val.get("name")
                                            or val.get("node.name"))
                if default_name:
                    target = f"{default_name}.monitor"
                    return monitors.get(target, target)
                if len(sinks) == 1:
                    sink_name = next(iter(sinks.values()))
                    return monitors.get(f"{sink_name}.monitor",
                                        f"{sink_name}.monitor")
                for name, nid in monitors.items():
                    if any(name == f"{s}.monitor" for s in sinks.values()):
                        return nid
                if sinks:
                    sink_name = next(iter(sinks.values()))
                    return monitors.get(f"{sink_name}.monitor",
                                        f"{sink_name}.monitor")
                if monitors:
                    return next(iter(monitors.values()))
        except Exception:
            pass

    out = _run_text(["wpctl", "status"])
    if not out:
        return None
    sink_name = None
    sink_id = None
    sources = []
    section = None
    for line in out.splitlines():
        # wpctl draws sections with box-drawing prefixes (e.g. "├─ Sinks:") and
        # appends "[vol: 0.40]" to node descriptions.
        clean = re.sub(r"^[│├└─\s]+", "", line.strip())
        if clean.startswith("Sinks:"):
            section = "sinks"
            continue
        if clean.startswith("Sources:"):
            section = "sources"
            continue
        if clean.startswith(("Streams:", "Filters:", "Sink endpoints:",
                             "Source endpoints:", "Devices:")):
            section = None
            continue
        m = re.match(r"(\*?\s*)(\d+)\.\s+(.*)", clean)
        if not m:
            continue
        name = re.sub(r"\s*\[[^\]]*\]\s*$", "", m.group(3)).strip()
        if section == "sinks" and m.group(1).strip() == "*":
            sink_name = name
            sink_id = int(m.group(2))
        elif section == "sources":
            sources.append((int(m.group(2)), name))
    if sink_name:
        for sid, name in sources:
            if name == f"{sink_name}.monitor":
                return sid
    if sink_id is not None:
        inspect = _run_text(["wpctl", "inspect", str(sink_id)]) or ""
        m = re.search(r'node\.name\s*=\s*"([^"]+)"', inspect)
        if m:
            return f"{m.group(1)}.monitor"
    if sink_name:
        # Older PipeWire builds may accept the description as a target name.
        return f"{sink_name}.monitor"
    for sid, name in sources:
        if name.endswith(".monitor"):
            return sid
    return None


def _fft(re_, im):
    """In-place radix-2 Cooley-Tukey FFT. ``len(re_)`` must be a power of 2."""
    n = len(re_)
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            re_[i], re_[j] = re_[j], re_[i]
            im[i], im[j] = im[j], im[i]
    length = 2
    while length <= n:
        angle = -2 * math.pi / length
        wlen_r, wlen_i = math.cos(angle), math.sin(angle)
        half = length >> 1
        for i in range(0, n, length):
            wr, wi = 1.0, 0.0
            for k in range(half):
                j = i + k
                u_r, u_i = re_[j], im[j]
                v_r = re_[j + half] * wr - im[j + half] * wi
                v_i = re_[j + half] * wi + im[j + half] * wr
                re_[j] = u_r + v_r
                im[j] = u_i + v_i
                re_[j + half] = u_r - v_r
                im[j + half] = u_i - v_i
                wr, wi = (wr * wlen_r - wi * wlen_i,
                          wr * wlen_i + wi * wlen_r)
        length <<= 1


_WINDOW = 512


def _music_bands(frame):
    """32 band levels (0..6) for one 512-sample float32 frame.

    Mirrors the vendor pipeline: Hann-windowed FFT, byte-scaled magnitude,
    normalize 100 bins against the 20..40 quiet range, clamp to the
    keyboard count (6), emit bins 27..59. A small RMS noise gate keeps
    near-silent hiss from lighting the keyboard.
    """
    n = _WINDOW
    rms = math.sqrt(sum(float(x) * float(x) for x in frame) / n)
    if not math.isfinite(rms) or rms < 1e-4:
        return bytes(32)
    for i in range(n):
        frame[i] *= 0.5 - 0.5 * math.cos(2 * math.pi * i / (n - 1))
    re_ = list(frame)
    im = [0.0] * n
    _fft(re_, im)
    mags = [math.hypot(re_[b], im[b]) for b in range(100)]
    peak = max(mags)
    if peak <= 0:
        return bytes(32)
    levels = [int(255 * m / peak) for m in mags]
    quiet = min(levels[20:40])
    normalized = [v - quiet for v in levels]
    peak2 = max(normalized)
    if peak2 <= 0:
        return bytes(32)
    scale = 6.0 / peak2
    out = bytearray(32)
    for i, v in enumerate(normalized[27:59]):
        x = int(v * scale)
        out[i] = 0 if x < 0 else 6 if x > 6 else x
    return bytes(out)


# --------------------------------------------------------------------------
# screen sampling via libX11 (ctypes - no new dependencies)
# --------------------------------------------------------------------------

class X11Screen:
    """Average color of the X11 root window via libX11 (ctypes)."""

    _image_fields = [
        ("width", "i"), ("height", "i"), ("xoffset", "i"), ("format", "i"),
        ("data", "P"), ("byte_order", "i"), ("bitmap_unit", "i"),
        ("bitmap_bit_order", "i"), ("bitmap_pad", "i"), ("depth", "i"),
        ("bytes_per_line", "i"), ("bits_per_pixel", "i"),
        ("red_mask", "L"), ("green_mask", "L"), ("blue_mask", "L"),
    ]

    def __init__(self, display=None):
        import ctypes

        self._ctypes = ctypes
        self._x11 = ctypes.CDLL("libX11.so.6")
        x = self._x11
        try:
            x.XInitThreads.argtypes = []
            x.XInitThreads.restype = ctypes.c_int
            x.XInitThreads()
        except Exception:
            pass
        # Xlib's default protocol error handler calls exit(1); install a
        # non-fatal handler so a transient BadMatch cannot kill the app.
        try:
            self._XErrorHandler = ctypes.CFUNCTYPE(
                ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
            x.XSetErrorHandler.argtypes = [self._XErrorHandler]
            x.XSetErrorHandler.restype = ctypes.c_void_p
            self._error_handler = self._XErrorHandler(lambda _d, _e: 0)
            x.XSetErrorHandler(self._error_handler)
        except Exception:
            pass
        x.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x.XOpenDisplay.restype = ctypes.c_void_p
        x.XCloseDisplay.argtypes = [ctypes.c_void_p]
        x.XDefaultScreen.argtypes = [ctypes.c_void_p]
        x.XDefaultScreen.restype = ctypes.c_int
        x.XDisplayWidth.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x.XDisplayWidth.restype = ctypes.c_int
        x.XDisplayHeight.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x.XDisplayHeight.restype = ctypes.c_int
        x.XDefaultDepth.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x.XDefaultDepth.restype = ctypes.c_int
        x.XRootWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x.XRootWindow.restype = ctypes.c_ulong
        x.XGetImage.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int,
                                ctypes.c_int, ctypes.c_uint, ctypes.c_uint,
                                ctypes.c_ulong, ctypes.c_int]
        x.XGetImage.restype = ctypes.c_void_p
        x.XDestroyImage.argtypes = [ctypes.c_void_p]
        x.XDestroyImage.restype = ctypes.c_int

        display = display or os.environ.get("DISPLAY", ":0")
        self._display = x.XOpenDisplay(display.encode())
        if not self._display:
            raise FollowError(f"cannot open X display {display}")
        self._screen = x.XDefaultScreen(self._display)
        self.width = x.XDisplayWidth(self._display, self._screen)
        self.height = x.XDisplayHeight(self._display, self._screen)
        self.depth = x.XDefaultDepth(self._display, self._screen)
        self._root = x.XRootWindow(self._display, self._screen)

    def _geometry(self):
        if not self._display:
            raise FollowError("X display is closed")
        x = self._x11
        self.width = x.XDisplayWidth(self._display, self._screen)
        self.height = x.XDisplayHeight(self._display, self._screen)
        self.depth = x.XDefaultDepth(self._display, self._screen)
        if self.width <= 0 or self.height <= 0:
            raise FollowError("X root window has no geometry")
        return self.width, self.height

    def close(self):
        if getattr(self, "_display", None):
            self._x11.XCloseDisplay(self._display)
            self._display = None

    def _grab_average(self, x0, y0, w, h, step_x=1, step_y=1):
        import ctypes

        if w <= 0 or h <= 0:
            raise FollowError("empty screen region")
        img = self._x11.XGetImage(self._display, self._root, x0, y0, w, h,
                                  0xFFFFFFFF, 2)
        if not img:
            raise FollowError("XGetImage failed")
        try:
            kinds = {"i": ctypes.c_int, "P": ctypes.c_void_p,
                     "L": ctypes.c_ulong}
            fields = [(name, kinds[kind])
                      for name, kind in self._image_fields]
            image = ctypes.cast(img, ctypes.POINTER(
                type("XImage", (ctypes.Structure,),
                     {"_fields_": fields}))).contents
            bpp = image.bits_per_pixel
            if bpp not in (16, 24, 32):
                raise FollowError(f"unsupported bits per pixel {bpp}")
            nbytes = bpp // 8
            masks = (int(image.red_mask), int(image.green_mask),
                     int(image.blue_mask))
            if not all(masks):
                raise FollowError("unsupported X11 pixel masks")
            shifts = []
            for mask in masks:
                shift = (mask & -mask).bit_length() - 1
                shifts.append((shift, mask >> shift))
            little = image.byte_order == 0      # LSBFirst == 0
            stride = image.bytes_per_line or (w * nbytes)
            sx = max(1, int(step_x))
            sy = max(1, int(step_y))
            tr = tg = tb = count = 0
            data_addr = int(image.data)
            for yy in range(0, h, sy):
                rowbase = data_addr + yy * stride
                for xx in range(0, w, sx):
                    raw = ctypes.string_at(rowbase + xx * nbytes, nbytes)
                    px = int.from_bytes(raw, "little" if little else "big")
                    vals = []
                    for mask, (shift, maxv) in zip(masks, shifts):
                        v = (px & mask) >> shift
                        vals.append((v * 255 + maxv // 2) // maxv)
                    tr += vals[0]
                    tg += vals[1]
                    tb += vals[2]
                    count += 1
            if not count:
                raise FollowError("no pixels sampled")
            return (tr // count, tg // count, tb // count, 255)
        finally:
            self._x11.XDestroyImage(img)

    def average(self, cx=None, cy=None, w=16, h=16):
        """Average RGBA color of the desktop, or of a small region."""
        width, height = self._geometry()
        if cx is None or cy is None:
            # Whole-desktop average (coarse grid keeps the Python loop cheap
            # while staying representative of the full root window).
            step_x = max(1, width // 80)
            step_y = max(1, height // 45)
            return self._grab_average(0, 0, width, height, step_x, step_y)
        w = max(1, min(int(w), width))
        h = max(1, min(int(h), height))
        x = max(0, min(int(cx) - w // 2, width - w))
        y = max(0, min(int(cy) - h // 2, height - h))
        return self._grab_average(x, y, w, h)


# --------------------------------------------------------------------------
# follow session
# --------------------------------------------------------------------------

class FollowSession:
    """Background streams; ``send`` is a callable that writes a 64-byte
    feature payload (the GUI supplies a lock-protected device writer)."""

    def __init__(self, send):
        self._send = send
        self._thread = None
        self._stop = None
        self._proc = None
        self._proc_lock = threading.Lock()
        self.kind = None
        self.error = None
        self.last_bands = [0] * 32
        self._lock = threading.Lock()

    @property
    def running(self):
        thread = self._thread
        return thread is not None and thread.is_alive()

    def status(self):
        with self._lock:
            thread = self._thread
            return {"running": thread is not None and thread.is_alive(),
                    "kind": self.kind, "error": self.error,
                    "bands": list(self.last_bands)}

    def start(self, kind):
        if kind not in ("music", "screen"):
            raise FollowError(f"unknown follow kind {kind}")
        self.stop()
        stop = threading.Event()
        target = self._music_loop if kind == "music" else self._screen_loop
        thread = threading.Thread(target=self._run, args=(target, stop),
                                  daemon=True, name=f"keydous-follow-{kind}")
        with self._lock:
            self._stop = stop
            self.kind = kind
            self.error = None
            self._thread = thread
        thread.start()
        return True

    def _run(self, target, stop):
        try:
            target(stop)
        except Exception as exc:
            self._record_error(exc, stop)

    def _record_error(self, exc, stop):
        if stop.is_set():
            return
        with self._lock:
            self.error = str(exc)

    @staticmethod
    def _terminate(proc):
        try:
            if proc.poll() is None:
                proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=1)
            except Exception:
                pass
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except Exception:
            pass

    def stop(self):
        with self._lock:
            stop = self._stop
            thread = self._thread
            self._stop = None
            self._thread = None
            self.kind = None
            self.error = None
        if stop is not None:
            stop.set()
        with self._proc_lock:
            proc = self._proc
        if proc is not None:
            self._terminate(proc)
        if (thread is not None and thread.is_alive()
                and thread is not threading.current_thread()):
            thread.join(timeout=2.0)

    def _send_payload(self, cmd, data, offset):
        buf = bytearray(64)
        buf[0] = cmd
        buf[offset:offset + len(data)] = data
        self._send(checksum.apply(buf, checksum.BIT7))

    def _music_loop(self, stop):
        proc = None
        try:
            node = _monitor_node()
            if stop.is_set():
                return
            if node is None:
                raise FollowError("no PipeWire monitor source found")
            proc = subprocess.Popen(
                ["pw-record", "--target", str(node), "--format", "f32",
                 "--rate", "44100", "--channels", "1", "--latency", "20ms",
                 "-"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            with self._proc_lock:
                self._proc = proc
            if stop.is_set():
                return
            frame_size = _WINDOW * 4
            buffer = b""
            window_idx = 0
            while not stop.is_set():
                chunk = proc.stdout.read(8192)
                if not chunk:
                    if stop.is_set():
                        break
                    raise FollowError("pw-record stopped unexpectedly")
                buffer += chunk
                while len(buffer) >= frame_size and not stop.is_set():
                    frame = struct.unpack(f"<{_WINDOW}f",
                                          buffer[:frame_size])
                    buffer = buffer[frame_size:]
                    window_idx += 1
                    # ~30 fps: emit one packet per three 512-sample windows
                    if window_idx % 3 != 0:
                        continue
                    bands = _music_bands(list(frame))
                    with self._lock:
                        self.last_bands = list(bands)
                    self._send_payload(0x0D, bands, 8)
                if not stop.is_set():
                    stop.wait(0.005)
        except Exception as exc:
            self._record_error(exc, stop)
        finally:
            if proc is not None:
                self._terminate(proc)
            with self._proc_lock:
                if self._proc is proc:
                    self._proc = None

    def _screen_loop(self, stop):
        cam = None
        try:
            cam = X11Screen()
            while not stop.is_set():
                rgba = cam.average()
                self._send_payload(0x0E, bytes(rgba), 1)
                stop.wait(0.06)  # ~16 fps
        except Exception as exc:
            self._record_error(exc, stop)
        finally:
            if cam is not None:
                cam.close()
