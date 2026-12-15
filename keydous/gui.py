#!/usr/bin/env python3
"""Local web UI for the Keydous NJ81.

The page is deliberately served by the driver instead of relying on a
framework or a separate desktop runtime.  The browser handles layout and
image preview; this module owns all device writes and validation.
"""

import argparse
import base64
import binascii
import json
import os
import socket
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from . import follow, keyconfig, protocol
from .follow import FollowError, FollowSession
from .rawusb import RawUsbKeyboard, UsbBusError

DATA_DIR = os.path.dirname(os.path.abspath(__file__))
PAGE_FILE = os.path.join(DATA_DIR, "gui.html")
DEFAULT_PORT = 8765


def _load_json(name):
    with open(os.path.join(DATA_DIR, name), encoding="utf-8") as fh:
        return json.load(fh)


LAYOUT = _load_json("nj81_layout.json")
HID_NAMES = _load_json("hid_key_names.json")
DEFAULT_MATRIX = _load_json("nj81_matrix.json")

# Map a physical-layout HID value to the firmware matrix slot.
POSITION_BY_HID = {}
_SPECIAL = {167837696: [10, 1, 0, 0]}
for pos in range(protocol.Matrix.MATRIX_SIZE):
    entry = DEFAULT_MATRIX[pos * 4:pos * 4 + 4]
    if entry[0] == 0 and entry[2]:
        POSITION_BY_HID[entry[2]] = pos
    for hid, cfg in _SPECIAL.items():
        if entry == cfg:
            POSITION_BY_HID[hid] = pos


# The high nibble is the mode option.  The low nibble is supplied by the
# protocol layer: 7 for exact RGB, 4 for music modes, and 0 for triggers.
LIGHT_OPTIONS = {
    "wave": [
        {"value": 0, "label": "Right"},
        {"value": 16, "label": "Left"},
        {"value": 32, "label": "Down"},
        {"value": 48, "label": "Up"},
    ],
    "snake": [{"value": 0, "label": "Z"},
               {"value": 16, "label": "Return"}],
    "kaleidoscope": [{"value": 0, "label": "Out"},
                      {"value": 16, "label": "In"}],
    "line_wave": [{"value": 0, "label": "Right"},
                   {"value": 16, "label": "Left"}],
    "user_picture": [{"value": 0, "label": "Picture 1"},
                      {"value": 16, "label": "Picture 2"},
                      {"value": 32, "label": "Picture 3"},
                      {"value": 48, "label": "Picture 4"},
                      {"value": 64, "label": "Picture 5"}],
    "circle_wave": [{"value": 0, "label": "Anti-clockwise"},
                    {"value": 16, "label": "Clockwise"}],
    "fireworks": [{"value": 0, "label": "Right"},
                   {"value": 16, "label": "Left"}],
    "music_follow3": [{"value": 4, "label": "Upright"},
                       {"value": 20, "label": "Separate"},
                       {"value": 36, "label": "Intersect"}],
    "music_follow2": [{"value": 4, "label": "Upright"},
                       {"value": 20, "label": "Separate"},
                       {"value": 36, "label": "Intersect"}],
}


def _open_dev():
    """Return a raw USB NJ-family device, preferring direct keyboard PIDs.

    Order matters: wired personalities first (0x4010/0x4007), then dongles
    (0x4011/0x4015/...). All PIDs are from devices.py, which mirrors the
    vendor SupportVender table (re-verified 2026-08).
    """
    from .devices import all_usb_pids

    errors = []
    for pid in (0x4010, 0x4007) + tuple(p for p in all_usb_pids()
                                        if p not in (0x4010, 0x4007)):
        try:
            return RawUsbKeyboard(pid=pid)
        except UsbBusError as exc:
            errors.append(str(exc))
    raise UsbBusError("no supported Keydous USB keyboard found")


# One device handle for the whole GUI session, serialized with a lock so
# the follow streams (music/screen) can share it safely.
_DEV_LOCK = threading.Lock()
_SHARED = {"dev": None}
_SHUTTING_DOWN = False
FOLLOW_KINDS = {"music_follow2": "music", "music_follow3": "music",
                "screen_color": "screen"}


def _drop_device_locked():
    dev = _SHARED["dev"]
    _SHARED["dev"] = None
    if dev is not None:
        try:
            dev.close()
        except Exception:
            pass


@contextmanager
def _device():
    with _DEV_LOCK:
        if _SHUTTING_DOWN:
            raise UsbBusError("driver is shutting down")
        if _SHARED["dev"] is None:
            dev = _open_dev()
            dev.open()
            _SHARED["dev"] = dev
        try:
            yield _SHARED["dev"]
        except (UsbBusError, OSError):
            # Drop the dead handle so the next request re-enumerates /dev.
            _drop_device_locked()
            raise


def _follow_send(payload):
    with _DEV_LOCK:
        if _SHUTTING_DOWN:
            raise UsbBusError("driver is shutting down")
        dev = _SHARED["dev"]
        if dev is None:
            dev = _open_dev()
            dev.open()
            _SHARED["dev"] = dev
        try:
            dev.send_feature(payload)
        except (UsbBusError, OSError):
            _drop_device_locked()
            raise


_FOLLOW = FollowSession(_follow_send)


def _stop_follow_for_mode(name):
    """Stop a running follow stream when the LED mode no longer matches it."""
    if name in FOLLOW_KINDS:
        if _FOLLOW.running and _FOLLOW.kind != FOLLOW_KINDS[name]:
            _FOLLOW.stop()
    elif _FOLLOW.running:
        _FOLLOW.stop()


def _close_device():
    with _DEV_LOCK:
        _drop_device_locked()


def _light_view(light):
    mode = int(light["mode"])
    name = next((n for n, value in protocol.LED_MODES.items() if value == mode),
                "unknown")
    param = int(light["param"])
    options = LIGHT_OPTIONS.get(name, [])
    option = None
    for item in options:
        if item["value"] == param:
            option = item
            break
        # Color-capable modes store the option in the high nibble and use
        # 7 as the exact-RGB selector in the low nibble.
        if item["value"] == (param & 0xF0):
            option = item
            break
    return dict(light, name=name, option=option,
                dazzle=bool(light.get("dazzle")))


# Preset colors matching the vendor COMMONCOLOR palette.
LIGHT_PRESETS = [
    {"label": "Red", "hex": "#ff0000"},
    {"label": "Green", "hex": "#00ff00"},
    {"label": "Blue", "hex": "#0000ff"},
    {"label": "Orange", "hex": "#ff8000"},
    {"label": "Magenta", "hex": "#ff00ff"},
    {"label": "Yellow", "hex": "#ffff00"},
    {"label": "White", "hex": "#ffffff"},
]


# None = not probed in this process, True = last screen upload succeeded,
# False = upload/unavailable. Probed only explicitly before upload (the
# vendor probe changes screen-controller state).
_screen_cache = {"at": 0.0, "present": None}


def _status():
    with _device() as dev:
        kb = protocol.Keyboard(dev)
        batt = _battery_summary(kb)
        pct, battery_status = batt["percent"], batt["status"]
        # The wired interface reports 0% while charging on USB (the real
        # level comes from the wireless link); hide the misleading 0%.
        if pct == 0 and battery_status == "charging":
            battery_status = "charging on USB (level unknown while wired)"
        return {
            "connected": True,
            "firmware": kb.firmware_version(),
            "battery": pct,
            "battery_status": battery_status,
            "battery_lp": batt.get("battery_lp"),
            "dongle": batt.get("dongle"),
            "profile": kb.profile(),
            "report_rate": kb.report_rate(),
            "options": kb.keyboard_option(),
            "light": _light_view(kb.get_light()),
            # Do not probe the screen during periodic status refreshes. The
            # vendor probe changes screen-controller state and is only safe
            # immediately before an upload.
            "screen": _screen_cache["present"],
            "follow": _FOLLOW.status(),
        }


def _matrix(body):
    fn = bool(body.get("fn"))
    profile = None
    if "profile" in body:
        profile = int(body["profile"])
        if not 0 <= profile <= 5:
            raise ValueError("profile must be 0..5")
    with _device() as dev:
        kb = protocol.Keyboard(dev)
        if profile is None:
            profile = kb.profile()
        matrix = protocol.Matrix(dev)
        raw = matrix.read_fn(profile) if fn else matrix.read(profile)
        # The base layer is fully writable. In the Fn view, report the
        # positions that hold native shortcuts so the UI can warn before
        # they are overwritten (no lock).
        reserved = ([pos for pos, cfg in enumerate(raw)
                     if keyconfig.is_native_special(cfg)]
                    if fn else [])
    return {
        "profile": profile,
        "fn": fn,
        "reserved": reserved,
        "entries": [
            {"position": pos, "cfg": cfg,
             "name": keyconfig.decode(cfg, HID_NAMES)}
            for pos, cfg in enumerate(raw)
        ],
    }


def _validate_cfg(body):
    cfg = [int(value) for value in body["cfg"]]
    if len(cfg) != 4 or any(value < 0 or value > 255 for value in cfg):
        raise ValueError("cfg must contain four bytes")
    return cfg


def _set_key(body):
    position = int(body["position"])
    profile = int(body.get("profile", 0))
    if not 0 <= position < protocol.Matrix.MATRIX_SIZE:
        raise ValueError("invalid matrix position")
    if not 0 <= profile <= 5:
        raise ValueError("profile must be 0..5")
    fn = bool(body.get("fn"))
    warning = None
    if body.get("reset"):
        if fn:
            # The Fn factory defaults live in the firmware; there is no
            # vendor default-Fn matrix to restore from. Writing the base
            # layer default here would silently clobber the Fn shortcut.
            raise ValueError(
                "Fn-layer reset is disabled: the Fn factory defaults are "
                "stored in firmware (use the hardware factory reset)")
        cfg = DEFAULT_MATRIX[position * 4:position * 4 + 4]
    else:
        cfg = _validate_cfg(body)
    with _device() as dev:
        matrix = protocol.Matrix(dev)
        if fn:
            if keyconfig.is_native_special(matrix.read_fn(profile)[position]):
                warning = "overwrote a native Fn shortcut"
            matrix.set_fn_key(position, cfg, profile)
        else:
            matrix.set_key(position, cfg, profile)
    return {"ok": True, "warning": warning}


def _light_param(name, body):
    if body.get("param") is not None:
        param = int(body["param"])
        if not 0 <= param <= 255:
            raise ValueError("param must be 0..255")
        return param
    if body.get("option") is None or name not in LIGHT_OPTIONS:
        return protocol.YC500_PARAM[protocol.LED_MODES[name]]
    option = int(body["option"])
    if not any(item["value"] == option for item in LIGHT_OPTIONS[name]):
        raise ValueError("invalid effect option")
    if name == "user_picture" or name.startswith("music_follow"):
        return option
    return (protocol.YC500_PARAM[protocol.LED_MODES[name]] & 0x0F) | option


def _set_light(body):
    name = str(body["mode"])
    mode = protocol.LED_MODES.get(name)
    if mode is None:
        return {"ok": False, "error": f"unknown mode {name}"}
    speed = max(0, min(4, int(body.get("speed", 0))))
    value = max(0, min(4, int(body.get("value", 4))))
    rgb = int(body.get("rgb", 0xFFFFFF))
    if not 0 <= rgb <= 0xFFFFFF:
        raise ValueError("rgb must be a 24-bit color")
    param = _light_param(name, body)
    dazzle = bool(body.get("dazzle")) and mode in protocol.LED_DAZZLE_MODES
    # Leaving a follow mode (or switching music <-> screen) stops the old
    # stream before applying the new effect.
    _stop_follow_for_mode(name)
    with _device() as dev:
        kb = protocol.Keyboard(dev)
        kb.set_light(mode, speed=speed, value=value, param=param,
                     r=(rgb >> 16) & 0xFF, g=(rgb >> 8) & 0xFF,
                     b=rgb & 0xFF, dazzle=dazzle)
        light = _light_view(kb.get_light())
    return {"ok": True, "light": light}


def _userpic_read(body):
    """Read one per-key picture layer as 128 [r, g, b] triples."""
    layer = int(body.get("layer", 0))
    with _device() as dev:
        pixels = protocol.UserPicture(dev).read_pixels(layer)
    return {"ok": True, "layer": layer,
            "pixels": [[r, g, b] for r, g, b in pixels]}


def _set_picture(body):
    layer = int(body.get("layer", 0))
    if not 0 <= layer < protocol.UserPicture.LAYERS:
        raise ValueError("picture layer must be 0..4")
    raw_pixels = body.get("pixels")
    if not isinstance(raw_pixels, list) or not raw_pixels:
        raise ValueError("pixels must be a non-empty list")
    pixels = {}
    for item in raw_pixels:
        position = int(item["position"])
        if not 0 <= position < protocol.UserPicture.POSITIONS:
            raise ValueError("invalid picture position")
        pixels[position] = tuple(
            max(0, min(255, int(item[channel])))
            for channel in ("r", "g", "b"))
    _stop_follow_for_mode("user_picture")
    with _device() as dev:
        protocol.UserPicture(dev).set_pixels(
            layer, ((position, *rgb) for position, rgb in pixels.items()))
        # Activate the image only after all pixels have been written.
        protocol.Keyboard(dev).set_light(
            protocol.LED_MODES["user_picture"], speed=0, value=4,
            param=layer * 16, r=0, g=0, b=0)
    return {"ok": True, "layer": layer, "pixels": len(pixels)}


def _set_screen(body):
    """Upload a column-major RGB565 image to a 160x80 screen layer.

    After the upload the screen enters custom-image view through LED mode
    13 (user_picture) with ``param = layer * 16``."""
    raw = body.get("image")
    box = body.get("box")
    layer = int(body.get("layer", 0))
    if not 0 <= layer < 5:
        raise ValueError("screen layer must be 0..4")
    if not isinstance(raw, str) or not raw:
        raise ValueError("image must be base64 RGB565 data")
    if not isinstance(box, (list, tuple)) or len(box) != 4:
        raise ValueError("box must be [left, top, right, bottom]")
    box = tuple(int(value) for value in box)
    try:
        pixels = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("image must be valid base64") from exc
    if not pixels:
        raise ValueError("image must be base64 RGB565 data")
    delay = int(body.get("delay", 0))
    if not 0 <= delay <= 255:
        raise ValueError("delay must be 0..255")
    _stop_follow_for_mode("user_picture")
    with _device() as dev:
        protocol.Screen(dev).upload_rgb565(
            pixels, frame=layer, total_frames=1,
            delay=delay, box=box)
        protocol.Keyboard(dev).set_light(
            protocol.LED_MODES["user_picture"], speed=0, value=4,
            param=layer * 16, r=0, g=0, b=0)
    _screen_cache.update(at=time.time(), present=True)
    return {"ok": True, "bytes": len(pixels), "box": list(box),
            "layer": layer}


def _set_rate(body):
    hz = int(body["hz"])
    if hz not in (125, 250, 500, 1000):
        raise ValueError("report rate must be 125, 250, 500, or 1000 Hz")
    with _device() as dev:
        protocol.Keyboard(dev).set_report_rate(hz)
    return {"ok": True, "report_rate": hz}


_BOOL_OPTIONS = ("win_key_lock", "system", "wasd_arrow_exchange", "led_off",
                 "s_led_off", "keyboard_mode", "keyboard_lock")
_BYTE_OPTIONS = ("fn_matrix", "power_save")


def _set_option(body):
    kw = {}
    for key, value in body.items():
        if key == "action":
            continue
        if key in _BOOL_OPTIONS:
            if isinstance(value, bool):
                kw[key] = int(value)
            else:
                try:
                    n = int(value)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"{key} must be 0 or 1") from exc
                if n not in (0, 1):
                    raise ValueError(f"{key} must be 0 or 1")
                kw[key] = n
        elif key in _BYTE_OPTIONS:
            try:
                n = int(value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{key} must be 0..255") from exc
            if not 0 <= n <= 255:
                raise ValueError(f"{key} must be 0..255")
            kw[key] = n
        else:
            raise ValueError(f"unknown option {key}")
    if not kw:
        raise ValueError("no option given")
    with _device() as dev:
        protocol.Keyboard(dev).set_keyboard_option(**kw)
    return {"ok": True}


def _reset():
    _FOLLOW.stop()
    with _device() as dev:
        protocol.Keyboard(dev).reset()
        # The vendor UI waits for the firmware to rewrite its defaults before
        # reloading state. Keep the device lock held during that wait so
        # polls/other requests cannot touch the keyboard mid-reset.
        time.sleep(5)
    _battery_cache.update(at=0.0, value=None)
    _screen_cache.update(at=0.0, present=None)
    return {"ok": True}


def _set_follow(body):
    action = str(body.get("action", ""))
    if action == "start":
        kind = str(body.get("kind", ""))
        if kind not in ("music", "screen"):
            raise FollowError(f"unknown follow kind {kind}")
        with _device() as dev:
            cur = protocol.Keyboard(dev).get_light()
        mode_name = next((n for n, value in protocol.LED_MODES.items()
                          if value == cur["mode"]), "")
        if FOLLOW_KINDS.get(mode_name) != kind:
            raise FollowError(
                f"keyboard LED mode is {mode_name or cur['mode']!r}, not a "
                f"{kind} follow mode; apply that effect first")
        _FOLLOW.start(kind)
    elif action == "stop":
        _FOLLOW.stop()
    elif action:
        raise ValueError("action must be start or stop")
    return _FOLLOW.status()


def _set_profile(body):
    profile = int(body.get("profile", 0))
    if not 0 <= profile <= 5:
        raise ValueError("profile must be 0..5")
    _FOLLOW.stop()
    with _device() as dev:
        protocol.Keyboard(dev).set_profile(profile)
    return {"ok": True, "profile": profile}


def _power(body):
    setting = body.get("action") == "set"
    debounce = sleep = battery_lp = None
    if setting:
        if "debounce" in body:
            debounce = int(body["debounce"])
            if not 0 <= debounce <= 255:
                raise ValueError("debounce must be 0..255 ms")
        sleep = {}
        for key in ("time_bt", "time_24", "deep_bt", "deep_24"):
            if key in body:
                value = int(body[key])
                if not 0 <= value <= 0xFFFF:
                    raise ValueError(f"{key} must be 0..65535 minutes")
                sleep[key] = value
        if "battery_lp" in body:
            battery_lp = int(body["battery_lp"])
            if not 0 <= battery_lp <= 100:
                raise ValueError("battery_lp must be 0..100")
    with _device() as dev:
        kb = protocol.Keyboard(dev)
        if setting:
            updates = {}
            if debounce is not None:
                updates["debounce"] = kb.set_debounce(debounce)
            if sleep:
                cur = kb.sleep_time()
                updates["sleep"] = kb.set_sleep_time(
                    time_bt=sleep.get("time_bt", cur[0]),
                    time_24=sleep.get("time_24", cur[1]),
                    deep_bt=sleep.get("deep_bt", cur[2]),
                    deep_24=sleep.get("deep_24", cur[3]))
            if battery_lp is not None:
                updates["battery_lp"] = kb.set_battery_lp(battery_lp)
            return {"ok": True, "updated": updates}
        return {
            "debounce": kb.debounce(),
            "sleep": list(kb.sleep_time()),
            "battery_lp": kb.battery_lp(),
        }


_battery_cache = {"at": 0.0, "value": None}


def _battery_summary(kb):
    """Wired battery plus, when present, the 2.4G dongle's own read."""
    now = time.time()
    if now - _battery_cache["at"] < 30 and _battery_cache["value"]:
        return _battery_cache["value"]
    pct, status = kb.battery()
    battery_lp = None
    try:
        battery_lp = kb.battery_lp()
    except Exception:
        pass
    dongle = None
    try:
        d = RawUsbKeyboard(pid=0x4011)
        d.open()
        try:
            r = d.command(protocol.Cmd.GET_BATTERY)
            dongle = (r[1], {1: "charging", 2: "full"}.get(r[2], "not charging"))
        finally:
            d.close()
    except Exception:
        dongle = None
    value = {
        "percent": pct,
        "status": status,
        "battery_lp": battery_lp,
        "dongle": dongle,
    }
    _battery_cache.update(at=now, value=value)
    return value


def _backup(body):
    with _device() as dev:
        kb = protocol.Keyboard(dev)
        matrix = protocol.Matrix(dev)
        light = _light_view(kb.get_light())
        try:
            battery_lp = kb.battery_lp()
        except Exception:
            battery_lp = None
        data = {
            "device": "Keydous NJ81",
            "firmware": kb.firmware_version(),
            "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "profile": kb.profile(),
            "profiles": [],
            "light": light,
            "options": kb.keyboard_option(),
            "report_rate": kb.report_rate(),
            "debounce": kb.debounce(),
            "sleep": list(kb.sleep_time()),
            "battery_lp": battery_lp,
            "pictures": {},
        }
        for p in range(6):
            data["profiles"].append({
                "profile": p,
                "base": matrix.read(p),
                "fn": matrix.read_fn(p),
                "options": kb.keyboard_option(p),
                "report_rate": kb.report_rate(p),
            })
        pic = protocol.UserPicture(dev)
        for layer in range(protocol.UserPicture.LAYERS):
            data["pictures"][layer] = pic.read_pixels(layer)
    return data


def _norm_cfg(cfg):
    """Validate one 4-byte key config from a backup file."""
    if not isinstance(cfg, (list, tuple)) or len(cfg) != 4:
        return None
    try:
        values = [int(v) for v in cfg]
    except (TypeError, ValueError):
        return None
    if any(v < 0 or v > 255 for v in values):
        return None
    return values


def _int_value(value, lo, hi, label):
    if isinstance(value, bool):
        raise ValueError(f"{label} must be an integer")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be an integer") from exc
    if not lo <= number <= hi:
        raise ValueError(f"{label} must be {lo}..{hi}")
    return number


def _validate_options(opts, where="options"):
    if not isinstance(opts, dict):
        raise ValueError(f"{where} must be an object")
    kw = {}
    for key in _BOOL_OPTIONS:
        if key not in opts:
            continue
        value = opts[key]
        if isinstance(value, bool):
            kw[key] = int(value)
        else:
            kw[key] = _int_value(value, 0, 1, f"{where}.{key}")
    for key in _BYTE_OPTIONS:
        if key in opts:
            kw[key] = _int_value(opts[key], 0, 255, f"{where}.{key}")
    return kw


def _validate_rate(value, label):
    rate = _int_value(value, 0, 10 ** 9, label)
    if rate not in (125, 250, 500, 1000):
        raise ValueError(f"{label} must be 125, 250, 500, or 1000 Hz")
    return rate


def _restore(body):
    data = body.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("profiles"), list):
        raise ValueError("backup data missing")
    # Validate and normalize EVERY section before touching the keyboard so a
    # malformed backup can never leave it half-restored.
    profiles = []
    for prof in data["profiles"]:
        if not isinstance(prof, dict):
            raise ValueError("invalid profile entry in backup")
        if "profile" not in prof:
            raise ValueError("profile number missing in backup")
        p = _int_value(prof["profile"], 0, 5, "profile")
        base_cfg = None
        fn_cfg = None
        if "base" in prof:
            base = prof["base"]
            if (not isinstance(base, list)
                    or len(base) != protocol.Matrix.MATRIX_SIZE):
                raise ValueError(
                    f"base matrix for profile {p} must have 128 entries")
            base_cfg = [_norm_cfg(cfg) for cfg in base]
            if any(cfg is None for cfg in base_cfg):
                raise ValueError(f"invalid base config in profile {p}")
        if "fn" in prof:
            fn = prof["fn"]
            if (not isinstance(fn, list)
                    or len(fn) != protocol.Matrix.MATRIX_SIZE):
                raise ValueError(
                    f"Fn matrix for profile {p} must have 128 entries")
            fn_cfg = [_norm_cfg(cfg) for cfg in fn]
            if any(cfg is None for cfg in fn_cfg):
                raise ValueError(f"invalid Fn config in profile {p}")
        opts = None
        if prof.get("options") is not None:
            opts = _validate_options(prof["options"],
                                     f"profile {p} options")
        rate = None
        if prof.get("report_rate") is not None:
            rate = _validate_rate(prof["report_rate"],
                                  f"profile {p} report_rate")
        profiles.append((p, base_cfg, fn_cfg, opts, rate))

    light_plan = None
    if data.get("light") is not None:
        light = data["light"]
        if not isinstance(light, dict):
            raise ValueError("light must be an object")
        name = light.get("name")
        if name in protocol.LED_MODES:
            rgb = _int_value(light.get("rgb", 0xFFFFFF), 0, 0xFFFFFF,
                             "light.rgb")
            speed = _int_value(light.get("speed", 0), 0, 4, "light.speed")
            value = _int_value(light.get("value", 4), 0, 4, "light.value")
            param = None
            if light.get("param") is not None:
                param = _int_value(light["param"], 0, 255, "light.param")
            elif isinstance(light.get("option"), dict):
                option = light["option"].get("value")
                if option is not None:
                    option = _int_value(option, 0, 255, "light.option")
                    param = _light_param(name, {"option": option})
            light_plan = (name, speed, value, param, rgb,
                          bool(light.get("dazzle")))

    debounce = None
    if "debounce" in data and data["debounce"] is not None:
        debounce = _int_value(data["debounce"], 0, 255, "debounce")
    sleep = None
    if "sleep" in data and data["sleep"] is not None:
        sl = data["sleep"]
        if not isinstance(sl, list) or len(sl) != 4:
            raise ValueError("sleep must contain four values")
        sleep = tuple(_int_value(x, 0, 0xFFFF, f"sleep[{i}]")
                      for i, x in enumerate(sl))
    battery_lp = None
    if data.get("battery_lp") is not None:
        battery_lp = _int_value(data["battery_lp"], 0, 100, "battery_lp")
    pictures = []
    if data.get("pictures") is not None:
        pics = data["pictures"]
        if not isinstance(pics, dict):
            raise ValueError("pictures must be an object")
        for layer_key, pixels in pics.items():
            layer_i = _int_value(layer_key, 0,
                                 protocol.UserPicture.LAYERS - 1,
                                 "picture layer")
            if not isinstance(pixels, list):
                raise ValueError(f"picture layer {layer_i} must be a list")
            if len(pixels) > protocol.UserPicture.POSITIONS:
                raise ValueError(f"picture layer {layer_i} has too many pixels")
            for pos, rgb in enumerate(pixels):
                if not isinstance(rgb, (list, tuple)) or len(rgb) != 3:
                    raise ValueError(
                        f"picture layer {layer_i}[{pos}] must be [r,g,b]")
                vals = tuple(_int_value(v, 0, 255,
                                        f"picture {layer_i}[{pos}]")
                             for v in rgb)
                pictures.append((layer_i, pos, *vals))
    global_opts = None
    if data.get("options") is not None:
        global_opts = _validate_options(data["options"])
    report_rate = None
    if data.get("report_rate") is not None:
        report_rate = _validate_rate(data["report_rate"], "report_rate")
    active_profile = None
    if data.get("profile") is not None:
        active_profile = _int_value(data["profile"], 0, 5, "profile")

    _FOLLOW.stop()
    with _device() as dev:
        matrix = protocol.Matrix(dev)
        kb = protocol.Keyboard(dev)
        if active_profile is not None:
            kb.set_profile(active_profile)
        for p, base_cfg, fn_cfg, opts, rate in profiles:
            if base_cfg is not None:
                current = matrix.read(p)
                for pos, cfg in enumerate(base_cfg):
                    if current[pos] != cfg:
                        matrix.set_key(pos, cfg, p)
            if fn_cfg is not None:
                current = matrix.read_fn(p)
                for pos, cfg in enumerate(fn_cfg):
                    if current[pos] != cfg:
                        matrix.set_fn_key(pos, cfg, p)
            if opts:
                kb.set_keyboard_option(profile=p, **opts)
            if rate is not None:
                kb.set_report_rate(rate, profile=p)
        if light_plan is not None:
            name, speed, value, param, rgb, dazzle = light_plan
            kb.set_light(
                protocol.LED_MODES[name], speed=speed, value=value,
                param=param, r=(rgb >> 16) & 0xFF, g=(rgb >> 8) & 0xFF,
                b=rgb & 0xFF, dazzle=dazzle)
        if debounce is not None:
            kb.set_debounce(debounce)
        if sleep is not None:
            kb.set_sleep_time(*sleep)
        if battery_lp is not None:
            kb.set_battery_lp(battery_lp)
        if pictures:
            pic = protocol.UserPicture(dev)
            for layer_i, pos, r, g, b in pictures:
                pic.set_pixel(layer_i, pos, r, g, b)
        if global_opts:
            kb.set_keyboard_option(**global_opts)
        if report_rate is not None:
            kb.set_report_rate(report_rate)
    return {"ok": True}


def _set_bt_battery(body):
    """Read battery over Bluetooth for a paired Keydous device."""
    address = str(body.get("address", "")).strip()
    if not address:
        raise ValueError("bluetooth address required")
    from .ble import BLEKeyboard
    kb = BLEKeyboard(address)
    try:
        r = kb.command(protocol.Cmd.GET_BATTERY)
    finally:
        kb.close()
    return {"percent": r[1],
            "status": {1: "charging", 2: "full"}.get(r[2], "not charging")}


HANDLERS = {
    "status": lambda body: _status(),
    "matrix": _matrix,
    "key": _set_key,
    "light": _set_light,
    "picture": _set_picture,
    "userpic": _userpic_read,
    "screen": _set_screen,
    "rate": _set_rate,
    "option": _set_option,
    "follow": _set_follow,
    "profile": _set_profile,
    "power": _power,
    "backup": _backup,
    "restore": _restore,
    "btbattery": _set_bt_battery,
    "reset": lambda body: _reset(),
}


# Read-only endpoints that may be reached with GET. Every device write
# must be a same-origin JSON POST (see Handler._request_allowed).
READ_HANDLERS = frozenset({"status", "matrix", "userpic", "power", "backup"})
_ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1"}
_LAN_BIND = False
_BIND_HOSTNAME = ""
MAX_POST_BYTES = 8 * 1024 * 1024


def _is_ip_literal(hostname):
    if not hostname:
        return False
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            socket.inet_pton(family, hostname)
            return True
        except OSError:
            pass
    return False


class _ThreadingHTTPServerV6(ThreadingHTTPServer):
    address_family = socket.AF_INET6


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def _send(self, code, body, content_type="application/json"):
        if isinstance(body, (dict, list)):
            data = json.dumps(body).encode("utf-8")
        elif isinstance(body, str):
            data = body.encode("utf-8")
        else:
            data = bytes(body)
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    @staticmethod
    def _hostname_allowed(hostname):
        if hostname in _ALLOWED_HOSTS:
            return True
        if not _LAN_BIND:
            return False
        return _is_ip_literal(hostname) or (
            bool(_BIND_HOSTNAME) and hostname == _BIND_HOSTNAME)

    def _request_allowed(self):
        """Reject cross-site browser requests (CSRF) and DNS rebinding."""
        try:
            host = (self.headers.get("Host") or "").strip()
            hostname = ""
            host_netloc = ""
            if host:
                host_parts = urlsplit("//" + host)
                hostname = (host_parts.hostname or "").lower()
                host_netloc = host_parts.netloc.lower()
                if not self._hostname_allowed(hostname):
                    return False
            # Reject cross-site browser fetches even for read-only GETs.
            fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if fetch_site and fetch_site not in ("same-origin", "none"):
                return False
            origin = self.headers.get("Origin")
            if origin is not None:
                if origin == "null" or not host:
                    return False
                origin_parts = urlsplit(origin)
                origin_host = (origin_parts.hostname or "").lower()
                if (origin_parts.scheme != "http"
                        or origin_parts.netloc.lower() != host_netloc
                        or not self._hostname_allowed(origin_host)):
                    return False
            return True
        except (ValueError, TypeError):
            return False

    def do_GET(self):
        if not self._request_allowed():
            self._send(403, {"ok": False, "error": "forbidden"})
            return
        parsed = urlsplit(self.path)
        if parsed.path in ("/", "/index.html"):
            self._send(200, _PAGE, "text/html; charset=utf-8")
            return
        if not parsed.path.startswith("/api/"):
            self._send(404, {"ok": False, "error": "not found"})
            return
        name = parsed.path[len("/api/"):]
        if name not in READ_HANDLERS:
            self._send(405, {"ok": False, "error": "method not allowed"})
            return
        params = parse_qs(parsed.query)
        body = {
            "fn": params.get("fn", ["0"])[0] in ("1", "true", "on"),
        }
        try:
            for key in ("profile", "layer"):
                if key in params:
                    body[key] = int(params[key][0])
        except ValueError:
            self._send(400, {"ok": False, "error": "invalid query parameter"})
            return
        self._dispatch(name, body)

    def do_POST(self):
        if not self._request_allowed():
            self._send(403, {"ok": False, "error": "forbidden"})
            return
        parsed = urlsplit(self.path)
        if not parsed.path.startswith("/api/"):
            self._send(404, {"ok": False, "error": "not found"})
            return
        name = parsed.path[len("/api/"):]
        ctype = (self.headers.get("Content-Type") or "").split(
            ";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._send(415, {"ok": False,
                             "error": "Content-Type must be application/json"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length < 0:
            self._send(400, {"ok": False, "error": "invalid Content-Length"})
            return
        if length > MAX_POST_BYTES:
            self._send(413, {"ok": False, "error": "request body too large"})
            return
        try:
            raw = self.rfile.read(length) if length else b"{}"
            body = json.loads(raw or b"{}")
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            self._send(400, {"ok": False, "error": f"invalid JSON: {exc}"})
            return
        if not isinstance(body, dict):
            self._send(400, {"ok": False, "error": "JSON body must be an object"})
            return
        self._dispatch(name, body)

    def _dispatch(self, name, body):
        handler = HANDLERS.get(name)
        if handler is None:
            self._send(404, {"ok": False, "error": "unknown API"})
            return
        try:
            self._send(200, handler(body))
        except Exception as exc:
            self._send(500, {"ok": False, "error": str(exc)})


def _build_page():
    with open(PAGE_FILE, encoding="utf-8") as fh:
        page = fh.read()
    replacements = {
        "__LAYOUT__": LAYOUT,
        "__HIDNAMES__": HID_NAMES,
        "__POSMAP__": POSITION_BY_HID,
        "__MEDIA__": keyconfig.FUNCTIONS,
        "__MOUSE__": keyconfig.MOUSE,
        "__COMBOS__": keyconfig.COMBOS,
        "__SPECIAL__": keyconfig.SPECIAL,
        "__FN_SPECIALS__": keyconfig.FN_SPECIALS,
        "__LIGHT_MODES__": list(protocol.LED_MODES),
        "__LIGHT_OPTIONS__": LIGHT_OPTIONS,
        "__LIGHT_DAZZLE__": [
            name for name, mode in protocol.LED_MODES.items()
            if mode in protocol.LED_DAZZLE_MODES
        ],
        "__LIGHT_PRESETS__": LIGHT_PRESETS,
    }
    for marker, value in replacements.items():
        page = page.replace(marker, json.dumps(value, ensure_ascii=True))
    return page


_PAGE = ""


def create_server(host="127.0.0.1", port=DEFAULT_PORT):
    """Build (but do not run) the HTTP server and build the page once.

    Returns a ThreadingHTTPServer the caller must ``serve_forever()`` or
    run in a thread. Kept separate so the GTK app window can embed the same
    backend instead of spawning a browser.
    """
    global _PAGE, _ALLOWED_HOSTS, _LAN_BIND, _BIND_HOSTNAME, _SHUTTING_DOWN
    _PAGE = _build_page()
    if not host:
        host = "127.0.0.1"
    _SHUTTING_DOWN = False
    _ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1"}
    _LAN_BIND = host in ("0.0.0.0", "::")
    _BIND_HOSTNAME = "" if _LAN_BIND else host.lower()
    if not _LAN_BIND:
        _ALLOWED_HOSTS.add(host.lower())
    server_cls = (_ThreadingHTTPServerV6 if ":" in host
                  else ThreadingHTTPServer)
    return server_cls((host, port), Handler)


def shutdown_server(server):
    """Stop the HTTP server and release the device/follow threads."""
    global _SHUTTING_DOWN
    _SHUTTING_DOWN = True
    if server is not None:
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass
    _FOLLOW.stop()
    _close_device()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="keydous-gui",
                                     description="Keydous NJ81 web GUI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args(argv)

    server = create_server(args.host, args.port)
    print(f"Keydous NJ81 GUI: http://{args.host}:{args.port}")
    print("press Ctrl-C to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        shutdown_server(server)


if __name__ == "__main__":
    main()
