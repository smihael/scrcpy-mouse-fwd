#!/usr/bin/python3
"""Use a Linux mouse across the left or right edge of a Wayland desktop.

Run as the desktop user. Example with the official scrcpy 5.2 Linux archive:
    ./tablet_edge.py
    ./tablet_edge.py --mode keyboard
    ./tablet_edge.py --mode clipboard -s SERIAL
    ./tablet_edge.py --test-edge

Mouse mode requests only the pointer. Keyboard mode adds key forwarding.
Clipboard mode adds text sync using wl-clipboard. Linux text is read on entry
to Android, so wl-paste never polls while you use the laptop. Android text
changes are sent back in bidirectional mode unless capture is paused.

Linux dependencies: Python 3.9+, PyGObject (Gio/GLib), libei.so.1,
xdg-desktop-portal with InputCapture, adb and the scrcpy 5.2 server.
Debian/Ubuntu: sudo apt install python3-gi libei1 adb xdg-desktop-portal-kde
Arch: sudo pacman -S python-gobject libei android-tools xdg-desktop-portal-kde

Close the regular scrcpy window first. Wake and unlock the tablet. Authorize
the desktop portal. Cross the edge to enter.
Press Enter in the foreground terminal to disable or resume capture. Selected inputs are forwarded
while captured. Hold the wheel button for 0.5 s or use the mouse's Back thumb
button to return. A tap still middle-clicks.
Plasma's default Meta+Shift+Esc emergency shortcut disables capture.
Ctrl+C in the terminal stops the program. No root or input-group membership.

'auto' briefly moves the Android pointer across the screen on startup. It reads
only the Sprite row of SurfaceFlinger's hardware layer table over ADB to
calibrate the return edge. This is optional and vendor-dependent. No pixels
are read. If unavailable, the program estimates the return from mouse motion.
For a reliable manual return with no position probes, use --return-mode button.
The tablet retains its own pointer height. Linux restores the entry height.
Restart after rotating the tablet or changing your monitor layout.

The protocol targets scrcpy 5.2 specifically. See
https://github.com/Genymobile/scrcpy/blob/v5.2/doc/develop.md
https://flatpak.github.io/xdg-desktop-portal/docs/doc-org.freedesktop.portal.InputCapture.html
https://libinput.pages.freedesktop.org/libei/api/group__libei.html
"""
import argparse
import contextlib
import ctypes as C
import hashlib
import math
import os
from pathlib import Path
import re
import secrets
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

try:
    from gi.repository import Gio, GLib
except ImportError:
    sys.exit("Missing PyGObject. Use /usr/bin/python3 with python3-gi (Debian/Ubuntu) "
             "or python-gobject (Arch).")

VERSION = "5.2"
# From the official release's install_release.sh. Also allow an explicitly
# selected trusted build, since distributions may build their own server.
SERVER_SHA256 = "24c077cb675b72adfa759e9d46a561585201a999fba172e196de85c71aae7e56"
V = GLib.Variant
BUS = "org.freedesktop.portal.Desktop"
OBJECT = "/org/freedesktop/portal/desktop"
IFACE = "org.freedesktop.portal.InputCapture"
SESSION = "org.freedesktop.portal.Session"
KEYBOARD = 1                    # XDG InputCapture capability
POINTER = 2                     # XDG InputCapture capability
HID_ID = 2
HOLD_SECONDS = 0.5
# scrcpy 5.2 limits control messages to 256 KiB. The control-message header
# uses 14 bytes; device clipboard messages use 5 bytes.
CLIPBOARD_OUT_MAX = (1 << 18) - 14
CLIPBOARD_IN_MAX = (1 << 18) - 5
clock = time.monotonic


def log(*args):
    print(*args, flush=True)


def token():
    return "tablet_" + secrets.token_hex(10)


def zone_barriers(zones, edge):
    """Only the complete outermost vertical edges. Ends are inclusive."""
    zones = sorted(set(map(tuple, zones)), key=lambda z: (z[3], z[2]))
    if not zones or any(w < 2 or h < 2 for w, h, x, y in zones):
        raise RuntimeError("The desktop portal reported no usable screens.")
    offset = (lambda z: z[2]) if edge == "left" else (lambda z: z[2]+z[0])
    boundary = (min if edge == "left" else max)(map(offset, zones))
    return {i+1: (boundary, y, boundary, y+h-1)
            for i, (w, h, x, y) in enumerate(zones)
            if offset((w, h, x, y)) == boundary}


class Portal:
    def __init__(self):
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.session = None
        self.subscriptions = []
        self.barriers = {}

    def call(self, name, params, interface=IFACE, path=OBJECT, timeout=5000):
        return self.bus.call_sync(BUS, path, interface, name, params, None,
                                  Gio.DBusCallFlags.NONE, timeout, None).unpack()

    def request(self, name, signature, *args):
        # Subscribe before the call so even an immediate response isn't lost.
        options = next(x for x in args if isinstance(x, dict))
        options["handle_token"] = V("s", token())
        loop = GLib.MainLoop()
        result = []
        handle = None

        def received(conn, sender, path, iface, sig, params, *rest):
            if path == handle:
                result.append(params.unpack())
                loop.quit()

        def expired():
            loop.quit()
            return False

        sub = self.bus.signal_subscribe(BUS, "org.freedesktop.portal.Request",
                                        "Response", None, None, 0, received)
        try:
            handle, = self.call(name, V(signature, args))
            timer = GLib.timeout_add_seconds(120, expired)
            try:
                loop.run()
            finally:
                if result:
                    GLib.source_remove(timer)
        finally:
            self.bus.signal_unsubscribe(sub)
        if not result:
            raise RuntimeError("Timed out waiting for the desktop permission dialog.")
        status, data = result[0]
        if status:
            raise RuntimeError(f"Desktop {name} was cancelled or denied (result {status}).")
        return data

    def start(self, keyboard):
        requested = POINTER | KEYBOARD if keyboard else POINTER
        try:
            version, = self.call("Get", V("(ss)", (IFACE, "version")),
                                 "org.freedesktop.DBus.Properties")
        except GLib.Error as ex:
            raise RuntimeError("No InputCapture portal. Check the Wayland session "
                               "and its desktop backend. " + ex.message) from ex
        log("Approve input capture in the desktop dialog. Portal version", version)
        opts = {"session_handle_token": V("s", token())}
        if version >= 2:
            data, = self.call("CreateSession2", V("(a{sv})", (opts,)))
            self.session = data["session_handle"]
            data = self.request("Start", "(osa{sv})", self.session, "",
                                {"capabilities": V("u", requested)})
        else:
            opts["capabilities"] = V("u", requested)
            data = self.request("CreateSession", "(sa{sv})", "", opts)
            self.session = data["session_handle"]
        self.capabilities = data.get("capabilities", 0)
        if not self.capabilities & POINTER:
            raise RuntimeError("Desktop did not grant pointer capture.")
        if keyboard and not self.capabilities & KEYBOARD:
            log("Desktop did not grant keyboard capture; continuing with mouse only.")
        reply, fds = self.bus.call_with_unix_fd_list_sync(
            BUS, OBJECT, IFACE, "ConnectToEIS", V("(oa{sv})", (self.session, {})),
            None, Gio.DBusCallFlags.NONE, 5000, None, None)
        return fds.get(reply.unpack()[0])

    def configure(self, edge):
        data = self.request("GetZones", "(oa{sv})", self.session, {})
        self.barriers = zone_barriers(data["zones"], edge)
        spec = [{"barrier_id": V("u", ident), "position": V("(iiii)", pos)}
                for ident, pos in self.barriers.items()]
        result = self.request("SetPointerBarriers", "(oa{sv}aa{sv}u)",
                              self.session, {}, spec, data["zone_set"])
        failed = result.get("failed_barriers", [])
        if failed:
            raise RuntimeError(f"Desktop rejected edge(s) {failed}. Desktop zones: {data['zones']}")
        log("Desktop:", edge, "edge", list(self.barriers.values()))

    def listen(self, callback):
        for iface, name, obj in [(IFACE, None, OBJECT), (SESSION, "Closed", self.session)]:
            self.subscriptions.append(self.bus.signal_subscribe(
                BUS, iface, name, obj, None, 0, callback))

    def enable(self):
        self.call("Enable", V("(oa{sv})", (self.session, {})))

    def disable(self):
        self.call("Disable", V("(oa{sv})", (self.session, {})))

    def release(self, ident, xy):
        self.call("Release", V("(oa{sv})", (self.session, {
            "activation_id": V("u", ident), "cursor_position": V("(dd)", xy)
        })), timeout=1800)

    def close(self):
        for sub in self.subscriptions:
            self.bus.signal_unsubscribe(sub)
        if self.session:
            with contextlib.suppress(GLib.Error):
                self.call("Close", None, SESSION, self.session, 1000)
            self.session = None


class Receiver:
    """libei receiver for pointer, scroll, buttons and (when granted) keyboard."""
    def __init__(self):
        try:
            lib = C.CDLL("libei.so.1")
        except OSError:
            raise RuntimeError("Install libei1 (Debian/Ubuntu) or libei (Arch/Fedora).")
        self.lib = lib
        self.ctx = None
        self.ready = False
        p, i, u, d = C.c_void_p, C.c_int, C.c_uint32, C.c_double
        def bind(name, result, *types):
            f = getattr(lib, "ei_" + name)
            f.argtypes = types
            f.restype = result
            setattr(self, name, f)
        bind("new_receiver", p, p)
        bind("configure_name", None, p, C.c_char_p)
        bind("setup_backend_fd", i, p, i)
        bind("get_fd", i, p)
        bind("dispatch", None, p)
        bind("get_event", p, p)
        bind("event_get_type", i, p)
        bind("event_get_seat", p, p)
        bind("seat_bind_capabilities", None, p)  # fixed part of variadic signature
        bind("event_emulating_get_sequence", u, p)
        for axis in "xy":
            bind("event_pointer_get_d"+axis, d, p)
            bind("event_scroll_get_d"+axis, d, p)
            bind("event_scroll_get_discrete_d"+axis, C.c_int32, p)
        bind("event_button_get_button", u, p)
        bind("event_button_get_is_press", C.c_bool, p)
        bind("event_keyboard_get_key", u, p)
        bind("event_keyboard_get_key_is_press", C.c_bool, p)
        bind("event_unref", p, p)
        bind("unref", p, p)

    def connect(self, fd, keyboard=True):
        self.keyboard = keyboard
        self.ctx = self.new_receiver(None)
        if not self.ctx:
            os.close(fd)
            raise RuntimeError("libei failed to allocate a receiver.")
        self.configure_name(self.ctx, b"Tablet Edge")
        rc = self.setup_backend_fd(self.ctx, fd)  # libei owns fd from here
        if rc < 0:
            raise OSError(-rc, os.strerror(-rc))
        self.fd = self.get_fd(self.ctx)
        deadline = clock() + 5
        while not self.ready:
            if clock() >= deadline:
                raise RuntimeError("No relative pointer offered by the desktop input server.")
            if select.select([self.fd], [], [], 0.2)[0]:
                self.drain(lambda *event: None)

    def drain(self, emit):
        self.dispatch(self.ctx)
        while True:
            ev = self.get_event(self.ctx)
            if not ev:
                break
            try:
                kind = self.event_get_type(ev)
                if kind == 2:
                    raise RuntimeError("Desktop input server disconnected.")
                elif kind == 3:
                    if self.keyboard:
                        # libei capability values are NOT the XDG portal bit values:
                        # POINTER=1, POINTER_ABSOLUTE=2, KEYBOARD=4,
                        # SCROLL=16, BUTTON=32. The previous version bound 2
                        # (absolute pointer) instead of 4 (keyboard), so the portal
                        # granted keyboard capture but libei never subscribed to it.
                        self.seat_bind_capabilities(self.event_get_seat(ev), 1, 4, 16, 32, None)
                    else:
                        self.seat_bind_capabilities(self.event_get_seat(ev), 1, 16, 32, None)
                elif kind in (4, 6):
                    raise RuntimeError("Desktop removed the capture seat or pointer.")
                elif kind == 8:
                    self.ready = True
                elif kind == 200:
                    emit("start", self.event_emulating_get_sequence(ev))
                elif kind in (201, 7):
                    emit("stop")
                elif kind == 300:
                    emit("motion", self.event_pointer_get_dx(ev), self.event_pointer_get_dy(ev))
                elif kind == 700 and self.keyboard:  # EI_EVENT_KEYBOARD_KEY
                    emit("key", self.event_keyboard_get_key(ev),
                         self.event_keyboard_get_key_is_press(ev))
                elif kind == 500:
                    emit("button", self.event_button_get_button(ev), self.event_button_get_is_press(ev))
                elif kind == 600:
                    emit("wheel", self.event_scroll_get_dx(ev)/15, -self.event_scroll_get_dy(ev)/15)
                elif kind == 603:
                    emit("wheel", self.event_scroll_get_discrete_dx(ev)/120,
                         -self.event_scroll_get_discrete_dy(ev)/120)
            finally:
                self.event_unref(ev)

    def close(self):
        if self.ctx:
            self.unref(self.ctx)
            self.ctx = None


# Standard HID mouse. Five buttons, relative x/y, wheel, horizontal pan.
DESCRIPTOR = bytes.fromhex("""
    05 01 09 02 a1 01 09 01 a1 00
    05 09 19 01 29 05 15 00 25 01 75 01 95 05 81 02
    75 03 95 01 81 01
    05 01 09 30 09 31 09 38 15 81 25 7f 75 08 95 03 81 06
    05 0c 0a 38 02 95 01 81 06 c0 c0
""")
DEVICE_NAME = b"Tablet Edge mouse"
CREATE = (struct.pack(">BHHHB", 12, HID_ID, 0, 0, len(DEVICE_NAME)) + DEVICE_NAME
          + struct.pack(">H", len(DESCRIPTOR)) + DESCRIPTOR)
DESTROY = struct.pack(">BH", 14, HID_ID)
REPORT = struct.Struct(">BHHBbbbb")


def reports(buttons=0, x=0, y=0, wheel=0, pan=0):
    # Preserve diagonal direction and every count when exceeding int8 limits.
    values = (x, y, wheel, pan)
    steps = max(1, (max(map(abs, values))+126)//127)
    if steps > 512:
        raise ValueError("Implausibly large pointer motion.")
    if steps == 1:
        return REPORT.pack(13, HID_ID, 5, buttons, *values)
    out = bytearray()
    prev = [0]*4
    for j in range(1, steps+1):
        here = [round(v*j/steps) for v in values]
        out.extend(REPORT.pack(13, HID_ID, 5, buttons, *(a-b for a, b in zip(here, prev))))
        prev = here
    return bytes(out)


def server_path(arg):
    if arg:
        path = Path(arg).expanduser()
        if not path.is_file():
            raise RuntimeError(f"Server file missing: {path}")
        return path.resolve()
    folder = "scrcpy-linux-x86_64-v"+VERSION
    paths = [Path.home()/folder/"scrcpy-server",
             Path.home()/"Downloads"/folder/"scrcpy-server",
             Path.cwd()/"scrcpy-server",
             Path(__file__).resolve().parent/"scrcpy-server",
             Path("/usr/share/scrcpy/scrcpy-server"), Path("/usr/local/share/scrcpy/scrcpy-server")]
    other = None
    for path in paths:
        if path.is_file():
            if path.stat().st_size < 10000000 and hashlib.sha256(path.read_bytes()).hexdigest() == SERVER_SHA256:
                return path.resolve()
            other = other or path
    if other:
        raise RuntimeError(f"{other} differs from the official 5.2 standalone server. "
                           "If you trust this 5.2 build, specify its path with --server.")
    raise RuntimeError(f"Cannot find scrcpy {VERSION}'s scrcpy-server. "
                       "Use --server /path/to/scrcpy-server from the official archive.")


class Android:
    """Start a private, control-only instance of scrcpy-server via the selected ADB transport."""
    def __init__(self, args):
        self.server = server_path(args.server)
        self.sock = self.proc = self.port = None
        self.pushed = False
        self.rx_buffer = bytearray()
        self.autosync = args.clipboard == "bidirectional"
        scid = f"{secrets.randbits(31):08x}"
        self.scid = scid
        self.remote = f"/data/local/tmp/tablet-edge-{scid}.jar"
        adb = shutil.which("adb")
        if not adb:
            raise RuntimeError("Install Android platform-tools and put adb on PATH.")
        self.adb = [adb]
        devices = self.run("devices")
        ready = [v.split()[0] for v in devices.splitlines()
                 if len(v.split()) >= 2 and v.split()[1] == "device"]
        serial = args.serial or (ready[0] if len(ready) == 1 else None)
        if not serial or serial not in ready:
            raise RuntimeError("Connect and authorize one tablet or select one with -s SERIAL.\n"
                               + devices.strip())
        self.adb += ["-s", serial]
        log("ADB target:", serial, "  scrcpy server:", self.server)

    def run(self, *args, timeout=8):
        result = subprocess.run(self.adb + list(args), capture_output=True, text=True,
                                errors="replace", timeout=timeout, stdin=subprocess.DEVNULL)
        if result.returncode:
            raise RuntimeError((result.stderr or result.stdout).strip() or "ADB command failed.")
        return result.stdout.strip()

    def start(self):
        self.run("push", str(self.server), self.remote)
        self.pushed = True
        port = self.run("forward", "tcp:0", "localabstract:scrcpy_"+self.scid)
        if not port.isdecimal() or not 1 <= int(port) <= 65535:
            raise RuntimeError("ADB did not return the allocated local port. Update platform-tools.")
        self.port = int(port)
        self.proc = subprocess.Popen(self.adb + ["shell", f"CLASSPATH={self.remote}",
            "app_process", "/", "com.genymobile.scrcpy.Server", VERSION, "scid="+self.scid,
            "tunnel_forward=true", "video=false", "audio=false", "control=true",
            f"clipboard_autosync={str(self.autosync).lower()}", "send_device_meta=false", "send_dummy_byte=true",
            "power_on=false", "cleanup=true"], stdin=subprocess.DEVNULL)
        deadline = clock()+10
        while self.proc.poll() is None and clock() < deadline:
            s = socket.socket()
            s.settimeout(0.8)
            try:
                s.connect(("127.0.0.1", self.port))
                if s.recv(1) == b"\x00":
                    self.sock = s
                    break
            except OSError:
                pass
            s.close()
            time.sleep(0.08)
        if not self.sock:
            raise RuntimeError("scrcpy-server did not start. Check the server log and 5.2 version.")
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock.settimeout(0.35)
        self.sock.sendall(CREATE)
        time.sleep(0.45)  # Allow Android's input reader to recognize the new device.
        if self.proc.poll() is not None:
            raise RuntimeError("Android closed the control connection. Check UHID support.")

    def send(self, *args, **kwargs):
        self.sock.sendall(reports(*args, **kwargs))

    def send_key(self, keycode, pressed, repeat=0, meta=0):
        # scrcpy 5.2 TYPE_INJECT_KEYCODE: type, action, keycode, repeat, metastate.
        # Android KeyEvent actions: DOWN=0, UP=1. All integers are big-endian.
        self.sock.sendall(struct.pack(">BBIII", 0, 0 if pressed else 1,
                                      keycode, repeat, meta))

    def send_clipboard(self, text):
        # scrcpy 5.2 TYPE_SET_CLIPBOARD (9): type, sequence, paste, UTF-8 length, text.
        payload = text.encode("utf-8")
        if len(payload) > CLIPBOARD_OUT_MAX:
            raise ValueError("Clipboard text exceeds scrcpy 5.2's 256 KiB message limit.")
        # scrcpy 5.2 uses sequence 0 to mean that no acknowledgement is requested.
        message = struct.pack(">BQBI", 9, 0, 0, len(payload)) + payload
        self.sock.sendall(message)

    def read_device_messages(self):
        """Read complete scrcpy 5.2 device messages from the bidirectional socket."""
        chunk = self.sock.recv(65536)
        if not chunk:
            raise RuntimeError("Android disconnected. Reconnect ADB and restart.")
        self.rx_buffer.extend(chunk)
        messages = []
        while self.rx_buffer:
            kind = self.rx_buffer[0]
            if kind == 0:  # DEVICE_MSG_TYPE_CLIPBOARD: type + uint32 length + UTF-8
                if len(self.rx_buffer) < 5:
                    break
                size = struct.unpack_from(">I", self.rx_buffer, 1)[0]
                if size > CLIPBOARD_IN_MAX:
                    raise RuntimeError(f"Android clipboard message is too large ({size} bytes).")
                total = 5 + size
                if len(self.rx_buffer) < total:
                    break
                messages.append((kind, bytes(self.rx_buffer[5:total])))
            elif kind == 1:  # DEVICE_MSG_TYPE_ACK_CLIPBOARD: type + uint64 sequence
                total = 9
                if len(self.rx_buffer) < total:
                    break
                messages.append((kind, bytes(self.rx_buffer[1:total])))
            elif kind == 2:  # DEVICE_MSG_TYPE_UHID_OUTPUT: type + uint16 id + uint16 size + data
                if len(self.rx_buffer) < 5:
                    break
                size = struct.unpack_from(">H", self.rx_buffer, 3)[0]
                total = 5 + size
                if len(self.rx_buffer) < total:
                    break
                messages.append((kind, bytes(self.rx_buffer[5:total])))
            else:
                raise RuntimeError(f"Unknown scrcpy device message type: {kind}.")
            del self.rx_buffer[:total]
        return messages

    def sprite(self):
        # Filter on the tablet. Never transmit the desktop layer list or screen data.
        query = "dumpsys SurfaceFlinger --hwclayers | grep -A 1 -E '^[[:space:]]*Sprite([# (]|$)'"
        try:
            return parse_frame(self.run("shell", query, timeout=1.5))
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            return None

    def close(self):
        if self.sock:
            with contextlib.suppress(OSError):
                self.sock.sendall(reports() + DESTROY)
                self.sock.shutdown(socket.SHUT_WR)
            self.sock.close()
        if self.proc:
            try:
                self.proc.wait(timeout=1.2)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    self.proc.wait(timeout=1)
        if self.port:
            with contextlib.suppress(Exception):
                self.run("forward", "--remove", f"tcp:{self.port}", timeout=2)
        if self.pushed:
            with contextlib.suppress(Exception):
                self.run("shell", "rm", "-f", self.remote, timeout=2)

def parse_frame(text):
    """Return one unambiguous Android Sprite display frame, or None."""
    rows = text.splitlines()
    found = []
    for title, row in zip(rows, rows[1:]):
        if not re.match(r"^\s*Sprite(?:[# (]|$)", title):
            continue
        for field in row.split("|"):
            if re.fullmatch(r"\s*-?\d+(?:\s+-?\d+){3}\s*", field):
                l, t, r, b = map(int, field.split())
                if 0 < r-l <= 512 and 0 < b-t <= 512:
                    found.append((l, t, r, b))
                break
    return found[0] if len(found) == 1 else None


def calibration(far, near):
    """Infer physical direction from two cursor positions even on rotated panels."""
    if not far or not near:
        return None
    delta = [near[i]+near[i+2]-far[i]-far[i+2] for i in (0, 1)]
    axis = int(abs(delta[1]) > abs(delta[0]))
    if abs(delta[axis]) < 500 or abs(delta[1-axis]) > 140:
        return None
    # Compare the sprite edge facing the display interior. The exterior edge
    # is often clipped before the cursor hotspot has actually reached the edge.
    idx = axis if delta[axis] > 0 else axis+2
    return idx, near[idx], 1 if delta[axis] > 0 else -1


# Linux evdev KEY_* values: /usr/include/linux/input-event-codes.h
# Android KEYCODE_* values: https://developer.android.com/reference/android/view/KeyEvent
# Android applies the tablet's own keyboard layout to the resulting key events.
# Linux numbers letters by physical row. Android numbers A through Z from 29.
EVDEV_TO_ANDROID = {
    first + offset: 29 + ord(letter) - ord("A")
    for first, row in ((16, "QWERTYUIOP"), (30, "ASDFGHJKL"), (44, "ZXCVBNM"))
    for offset, letter in enumerate(row)
}
for _evdev, _android in zip(range(2, 11), range(8, 17)):
    EVDEV_TO_ANDROID[_evdev] = _android       # KEY_1 .. KEY_9
EVDEV_TO_ANDROID[11] = 7                     # KEY_0
EVDEV_TO_ANDROID.update({
    1: 111,       # Escape
    12: 69, 13: 70, 14: 67, 15: 61, 28: 66,
    26: 71, 27: 72, 39: 74, 40: 75, 41: 68, 43: 73,
    51: 55, 52: 56, 53: 76, 57: 62,
    42: 59, 54: 60, 29: 113, 97: 114,
    56: 57, 100: 58, 125: 117, 126: 118,
    58: 115, 127: 82,
    102: 122, 103: 19, 104: 92, 105: 21,
    106: 22, 107: 123, 108: 20, 109: 93, 110: 124, 111: 112,
    59: 131, 60: 132, 61: 133, 62: 134, 63: 135, 64: 136,
    65: 137, 66: 138, 67: 139, 68: 140, 87: 141, 88: 142,
})
# Android meta-state bits (including side-specific bits).
MODIFIER_META = {
    42: 0x00000041, 54: 0x00000081,
    56: 0x00000012, 100: 0x00000022,
    29: 0x00001000 | 0x00002000,
    97: 0x00001000 | 0x00004000,
    125: 0x00010000 | 0x00020000,
    126: 0x00010000 | 0x00040000,
}


def android_meta_state(pressed):
    state = 0
    for code in pressed:
        state |= MODIFIER_META.get(code, 0)
    return state


class EdgeMouse:
    def __init__(self, args, android, release):
        self.args = args
        self.device = android
        self.release = release
        self.toward = 1 if args.edge == "left" else -1
        self.cal = None
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.sample = None
        self.active = False
        self.reset()

    def reset(self):
        self.buttons = 0
        self.middle_at = None
        self.depth = self.push = 0.0
        self.dx = self.dy = self.pan = self.wheel = 0.0
        self.entered = self.last = clock()
        self.last_toward = self.next_probe = 0.0
        self.failed = 0
        self.generation = 0
        self.keys_down = set()

    def release_keys(self):
        if not self.device or not self.keys_down:
            self.keys_down.clear()
            return
        # Release modifiers last so ordinary keys are lifted with their current
        # modifier state, then leave Android with a completely clean key state.
        order = sorted(self.keys_down, key=lambda k: k in MODIFIER_META)
        for code in order:
            self.keys_down.discard(code)
            keycode = EVDEV_TO_ANDROID.get(code)
            if keycode is not None:
                self.device.send_key(keycode, False, meta=android_meta_state(self.keys_down))

    def prepare(self):
        if not self.device or self.args.return_mode != "auto":
            return
        log("Calibrating the tablet edges. The pointer will sweep across once.")
        positions = []
        for direction in (-self.toward, self.toward):
            self.device.send(x=direction*8192)
            time.sleep(0.12)
            frame = self.device.sprite()
            if frame is None:
                time.sleep(0.15)
                frame = self.device.sprite()
            positions.append(frame)
        self.cal = calibration(*positions)
        if self.cal:
            log("Return detection: Android cursor layer.")
        else:
            log("No usable Android cursor layer. Estimating return from motion.",
                "Use --return-mode button to disable automatic return.")

    def enter(self):
        self.reset()
        self.active = True
        if self.device and self.args.return_mode != "button":
            self.device.send(x=self.toward*8192)  # park at the edge facing Linux
        log("Android active." if self.device else "TEST: edge reached, returning within 4 seconds.")

    def leave(self):
        self.active = False
        if self.sample:
            self.sample.cancel()
            self.sample = None
        if self.device:
            self.release_keys()
            self.device.send()  # release every mouse button even on interrupted drags
        self.reset()

    def send(self, **fields):
        if self.device:
            self.device.send(self.buttons, **fields)

    def event(self, kind, a, b):
        if not self.active:
            return
        now = self.last = clock()
        if kind == "motion":
            self.dx += a*self.args.speed
            self.dy += b*self.args.speed
            x, y = math.trunc(self.dx), math.trunc(self.dy)
            self.dx -= x
            self.dy -= y
            if x or y:
                self.send(x=x, y=y)
            delta = self.toward*x
            self.depth = min(self.args.span, max(-100.0, self.depth-delta))
            if delta < 0 or self.buttons or self.middle_at:
                self.push = 0
                self.generation += 1
            elif delta > 0:
                if now-self.last_toward > 0.25:
                    self.push = 0
                self.push += delta
                self.last_toward = now
        elif kind == "key" and self.args.mode != "mouse":
            code, pressed = a, bool(b)
            keycode = EVDEV_TO_ANDROID.get(code)
            if keycode is None or not self.device:
                return
            repeat = 1 if pressed and code in self.keys_down else 0
            if pressed:
                self.keys_down.add(code)
            else:
                self.keys_down.discard(code)
            self.device.send_key(keycode, pressed, repeat=repeat,
                                 meta=android_meta_state(self.keys_down))
        elif kind == "wheel":
            self.pan += a
            self.wheel += b
            pan, wheel = math.trunc(self.pan), math.trunc(self.wheel)
            self.pan -= pan
            self.wheel -= wheel
            if pan or wheel:
                self.send(wheel=wheel, pan=pan)
        elif kind == "button":
            self.generation += 1
            self.push = 0
            if a in (275, 278):  # BTN_SIDE or BTN_BACK
                if b:
                    self.release("thumb button")
                return
            if a == 274:          # BTN_MIDDLE
                if b:
                    self.middle_at = now
                elif self.middle_at is not None:
                    if now-self.middle_at >= HOLD_SECONDS:
                        self.release("wheel button")
                        return
                    self.middle_at = None
                    self.buttons |= 4
                    self.send()
                    self.buttons &= ~4
                    self.send()
                return
            mask = {272: 1, 273: 2, 276: 16, 277: 16}.get(a, 0)
            if mask:
                self.buttons = (self.buttons | mask) if b else (self.buttons & ~mask)
                self.send()

    def tick(self):
        if not self.active:
            return
        now = clock()
        if self.middle_at is not None and now-self.middle_at >= HOLD_SECONDS:
            return self.release("wheel button")
        if not self.device and now-self.entered >= 4:
            return self.release("test complete")
        if now-self.last >= 60:
            return self.release("60 seconds idle")
        if self.args.return_mode == "button":
            return
        eligible = (not self.buttons and self.middle_at is None and self.push >= 24
                    and now-self.last_toward < 0.55 and now-self.entered > 0.14)
        if self.sample and self.sample.done():
            frame = self.sample.result()
            self.sample = None
            if frame:
                self.failed = 0
                idx, edge, sign = self.cal
                if (eligible and self.generation == self.probe_generation
                        and -45 <= sign*(edge-frame[idx]) <= 6):
                    return self.release("tablet edge")
            else:
                self.failed += 1
                if self.failed >= 4:
                    log("Cursor layer lost. Switching to estimated return.")
                    self.cal = None
        if not eligible:
            return
        if not self.cal:
            if self.depth <= -42:
                return self.release("estimated edge")
        elif self.sample is None and now >= self.next_probe:
            self.next_probe = now+0.085
            self.probe_generation = self.generation
            self.sample = self.worker.submit(self.device.sprite)

    def close(self):
        self.worker.shutdown(wait=False, cancel_futures=True)


class ClipboardBridge:
    """Plain-text clipboard synchronization over scrcpy and Wayland wl-clipboard."""
    def __init__(self, android, mode):
        self.android = android
        self.mode = mode
        self.wl_copy = shutil.which("wl-copy")
        self.wl_paste = shutil.which("wl-paste")
        if not self.wl_copy or not self.wl_paste:
            raise RuntimeError("Clipboard sync needs wl-clipboard. Install it (Debian/Ubuntu: sudo apt install wl-clipboard; Arch: sudo pacman -S wl-clipboard).")
        self.last_host = None
        log("Clipboard sync:", mode)

    def read_host(self):
        try:
            result = subprocess.run([self.wl_paste, "--no-newline", "--type", "text"],
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    timeout=1.0, check=False)
            if result.returncode == 0:
                return result.stdout[:1024 * 1024]
        except (OSError, subprocess.TimeoutExpired):
            pass
        return None

    def write_host(self, payload):
        if len(payload) > CLIPBOARD_IN_MAX:
            log("Ignoring Android clipboard larger than scrcpy 5.2's 256 KiB limit.")
            return
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError:
            log("Ignoring non-UTF-8 Android clipboard content.")
            return
        try:
            result = subprocess.run([self.wl_copy, "--type", "text/plain;charset=utf-8"],
                                    input=text.encode("utf-8"), stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, timeout=2.0, check=False)
            if result.returncode:
                detail = result.stderr.decode("utf-8", errors="replace").strip()
                log("Could not update Linux clipboard:", detail or result.returncode)
                return
            self.last_host = payload
            log("Clipboard: Android -> Linux", f"({len(payload)} bytes)")
        except (OSError, subprocess.TimeoutExpired) as exc:
            log("Could not update Linux clipboard:", exc)

    def device_to_host(self, payload):
        if self.mode != "bidirectional":
            return
        if payload != self.last_host:
            self.write_host(payload)

    def sync_on_entry(self):
        current = self.read_host()
        if current is None or current == self.last_host:
            return
        try:
            self.android.send_clipboard(current.decode("utf-8"))
            self.last_host = current
        except ValueError as exc:
            log("Could not send clipboard to Android:", exc)


class Run:
    def __init__(self, args, portal, receiver, android):
        self.args = args
        self.portal = portal
        self.receiver = receiver
        self.android = android
        self.loop = GLib.MainLoop()
        self.mouse = EdgeMouse(args, android, self.release)
        self.clipboard = (ClipboardBridge(android, args.clipboard)
                          if android and args.clipboard != "off" else None)
        self.activation = self.sequence = self.error = None
        self.queued = []
        self.watches = []
        self.wait_since = self.releasing = None
        self.paused = False

    def terminal_input(self, fd, condition, *unused):
        if condition & (GLib.IO_ERR | GLib.IO_HUP | GLib.IO_NVAL) or not os.read(fd, 4096):
            self.stop()
            return
        if self.paused:
            self.portal.enable()
            self.paused = False
            log("Edge capture enabled.")
        else:
            # Release alone leaves the portal armed for another crossing.
            self.portal.disable()
            self.paused = True
            self.activation = self.sequence = self.wait_since = self.releasing = None
            self.queued.clear()
            if self.mouse.active:
                self.mouse.leave()
            log("Capture disabled. Press Enter to resume.")

    def stop(self, reason=None):
        if reason:
            self.error = reason
        self.loop.quit()
        return False

    def guard(self, callback):
        def watched(*args):
            try:
                callback(*args)
                return True
            except Exception as exc:
                self.stop(str(exc) or type(exc).__name__)
                return True
        return watched

    def begin_if_ready(self):
        if (self.activation is None or self.activation != self.sequence
                or self.mouse.active):
            return
        self.wait_since = None
        self.mouse.enter()
        if self.clipboard:
            self.clipboard.sync_on_entry()
        events, self.queued = self.queued, []
        for event in events:
            self.mouse.event(*event)

    def portal_event(self, bus, sender, path, iface, name, params, *unused):
        if name == "Closed":
            return self.stop("Desktop capture session closed.")
        session, opts = params.unpack()
        if session != self.portal.session:
            return
        if self.paused and name in ("Activated", "Deactivated", "Disabled"):
            return
        if name == "Activated":
            self.releasing = None
            if self.mouse.active:
                self.mouse.leave()
            self.activation = opts["activation_id"]
            self.wait_since = clock()
            line = self.portal.barriers.get(opts.get("barrier_id"),
                                            next(iter(self.portal.barriers.values())))
            x, y1, _, y2 = line
            y = opts.get("cursor_position", (x, (y1+y2)/2))[1]
            self.position = (x + (18 if self.args.edge == "left" else -18),
                             min(y2, max(y1, y)))
            self.begin_if_ready()
        elif name == "Deactivated" and opts.get("activation_id") == self.activation:
            self.activation = self.wait_since = None
            if self.mouse.active:
                self.mouse.leave()
        elif name == "Disabled":
            log("Desktop disabled capture. Run the script again to re-enable it.")
            self.stop()
        elif name == "ZonesChanged":
            self.stop("Monitor layout changed. Restart to recalculate the edge.")

    def ei_event(self, kind, *data):
        # EIS and D-Bus can arrive in either order. Pair them by activation ID.
        if self.paused:
            return
        if kind == "start":
            self.releasing = None
            self.sequence = data[0]
            self.queued.clear()
            self.begin_if_ready()
        elif kind == "stop":
            self.releasing = None
            if self.mouse.active:
                self.mouse.leave()
            self.sequence = None
            self.queued.clear()
        elif self.mouse.active and self.sequence == self.activation:
            self.mouse.event(kind, *data)
        elif self.sequence is not None and len(self.queued) < 1024:
            self.queued.append((kind, *data))

    def release(self, cause):
        ident = self.activation
        if ident is None:
            return
        self.activation = self.sequence = self.wait_since = None
        self.queued.clear()
        self.mouse.leave()
        self.portal.release(ident, self.position)
        self.releasing = clock()
        log(f"Linux active ({cause}).")

    def eis_ready(self, fd, condition, *unused):
        if condition & (GLib.IO_ERR | GLib.IO_HUP | GLib.IO_NVAL):
            raise RuntimeError("Desktop input connection closed.")
        self.receiver.drain(self.ei_event)

    def socket_ready(self, *unused):
        for kind, payload in self.android.read_device_messages():
            if kind == 0 and self.clipboard and not self.paused:
                self.clipboard.device_to_host(payload)

    def tick(self):
        if self.android and self.android.proc.poll() is not None:
            raise RuntimeError("scrcpy-server stopped. Check the terminal output.")
        if self.wait_since and clock()-self.wait_since > 1.2:
            raise RuntimeError("No matching relative pointer stream. Releasing desktop capture.")
        if self.releasing and clock()-self.releasing > 1.8:
            raise RuntimeError("Desktop did not confirm release. Closing the capture session.")
        self.mouse.tick()

    def run(self):
        self.mouse.prepare()
        self.portal.listen(self.guard(self.portal_event))
        conditions = GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR | GLib.IO_NVAL
        def watch(fd, callback):
            self.watches.append(GLib.unix_fd_add_full(GLib.PRIORITY_DEFAULT,
                                                       fd, conditions, self.guard(callback)))
        watch(self.receiver.fd, self.eis_ready)
        if sys.stdin and sys.stdin.isatty() and os.tcgetpgrp(0) == os.getpgrp():
            watch(0, self.terminal_input)
            log("Press Enter in this terminal to pause or resume desktop capture.")
        if self.android:
            watch(self.android.sock.fileno(), self.socket_ready)
        self.watches.append(GLib.timeout_add(20, self.guard(self.tick)))
        self.portal.enable()
        log(f"Ready. Push through the {self.args.edge} edge.",
            f"Mode: {self.args.mode}.",
            "Return: hold the wheel button 0.5 s or press mouse Back.",
            "Quit: Ctrl+C in this terminal.")
        self.loop.run()
        if self.error:
            raise RuntimeError(self.error)

    def close(self):
        for watch in self.watches:
            GLib.source_remove(watch)
        self.mouse.close()


def parse_args(argv=None, default_mode="mouse"):
    p = argparse.ArgumentParser(description="Share a Wayland mouse with Android via scrcpy 5.2.")
    p.add_argument("--mode", choices=("mouse", "keyboard", "clipboard"), default=default_mode,
                   help="mouse only, mouse + keyboard, or both with text clipboard (default: %(default)s)")
    p.add_argument("--clipboard", choices=("bidirectional", "linux-to-android", "off"),
                   help="clipboard direction in clipboard mode (default: bidirectional)")
    p.add_argument("-s", "--serial", help="exact serial or IP:port listed by adb devices")
    p.add_argument("--edge", choices=("left", "right"), default="left",
                   help="outermost Linux edge facing the tablet (left)")
    p.add_argument("--full-edge", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--server", help="path to the official scrcpy 5.2 scrcpy-server file")
    p.add_argument("--speed", type=float, default=1.0, help="movement multiplier (1.0)")
    p.add_argument("--return-mode", choices=("auto", "estimate", "button"), default="auto",
                   help="cursor layer with fallback, motion estimate, or manual return only")
    p.add_argument("--span", type=int, default=1250,
                   help="tablet width in mouse counts for estimated return (1250)")
    p.add_argument("--test-edge", action="store_true",
                   help="Portal only, no ADB. Auto-release each capture after four seconds")
    a = p.parse_args(argv)
    if a.mode != "clipboard" and a.clipboard not in (None, "off"):
        p.error("Use --mode clipboard to enable clipboard sync.")
    if a.clipboard is None:
        a.clipboard = "bidirectional" if a.mode == "clipboard" else "off"
    if not 0.05 <= a.speed <= 5 or not 50 <= a.span <= 20000:
        p.error("Use --speed 0.05 to 5 and --span 50 to 20000.")
    return a


def main(argv=None, default_mode="mouse"):
    args = parse_args(argv, default_mode)
    if os.geteuid() == 0:
        raise RuntimeError("Run as your normal, logged-in desktop user without sudo.")
    GLib.set_prgname("tablet-edge")
    GLib.set_application_name("Tablet Edge")
    def interrupted(*unused):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupted)
    with contextlib.ExitStack() as stack:
        receiver = Receiver()
        android = None if args.test_edge else Android(args)
        if android:
            stack.callback(android.close)
        stack.callback(receiver.close)
        portal = Portal()
        stack.callback(portal.close)
        keyboard = args.mode != "mouse"
        fd = portal.start(keyboard)
        receiver.connect(fd, keyboard=keyboard and bool(portal.capabilities & KEYBOARD))
        portal.configure(args.edge)
        if android:
            android.start()
        run = Run(args, portal, receiver, android)
        stack.callback(run.close)
        run.run()


def cli(default_mode="mouse"):
    try:
        main(default_mode=default_mode)
    except KeyboardInterrupt:
        log("Stopped.")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, GLib.Error) as e:
        sys.exit("Tablet Edge: " + str(e))


if __name__ == "__main__":
    cli()
