"""Shared helpers for the piTrunker UI server and roaming supervisor.

Standard library only: settings files, the site database, distances,
USB GPS discovery and NMEA parsing.
"""
import glob
import json
import math
import os
import select
import termios
import time

import systems as SYS

SCANNER_DIR = "/home/pi/scanner"
SETTINGS_PATH = os.path.join(SCANNER_DIR, "settings.json")
STATE_PATH = os.path.join(SCANNER_DIR, "roam_state.json")     # persists across reboots
STATUS_PATH = os.path.join(SCANNER_DIR, "roam_status.json")   # live status for the UI
BASE_CONFIG = os.path.join(SCANNER_DIR, "base.json")       # OP25 device/audio/terminal settings
CURRENT_PATH = os.path.join(SCANNER_DIR, "current")
RUN_CONFIG = os.path.join(SCANNER_DIR, "run.json")
SURVEY_PATH = os.path.join(SCANNER_DIR, "survey.json")          # last signal check (roamer)
SURVEY_REQ_PATH = os.path.join(SCANNER_DIR, "survey_req.json")  # the UI asks for a signal check

RADIUS_CHOICES = (40, 60, 100)
DEFAULT_SETTINGS = {
    "location_mode": "manual",   # "manual" (entered location, then follow sites) or "gps"
    "manual": None,              # {"lat", "lon", "label", "set_time"}
    "gps_device": None,          # stable path, e.g. /dev/serial/by-id/usb-u-blox...
    "systems": None,             # enabled system keys (RadioReference SIDs); None = all
    "radius_mi": 60,
    "priority": {},              # system key -> "high" | "low" (missing = normal)
    "hotspot": "auto",           # "auto" (only when no network), "on" (always), "off"
    "hotspot_password": None,    # None = HOTSPOT_DEFAULT_PASSWORD
    "display": "auto",           # "auto" (run the screen UI if a display is connected), "on", "off"
    "pin": None,                 # site key ("4390:2-7") to stay on instead of roaming; None = roam
}
PRIORITIES = ("high", "normal", "low")
HOTSPOT_MODES = ("auto", "on", "off")
DISPLAY_MODES = ("auto", "on", "off")
HOTSPOT_DEFAULT_PASSWORD = "pitrunker"
HOTSPOT_ADDR = "10.42.0.1"
NET_STATUS_PATH = "/run/pitrunker/net.json"   # written by netfallback.py (root)


def priority_rank(settings, key):
    """0 = high, 1 = normal, 2 = low."""
    p = ((settings or {}).get("priority") or {}).get(key, "normal")
    return PRIORITIES.index(p) if p in PRIORITIES else 1


# ---------- JSON files ----------

def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path, obj):
    """Atomic write, so readers never see a half-written file."""
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=1)
    os.replace(tmp, path)


def load_settings():
    s = dict(DEFAULT_SETTINGS)
    s.update(read_json(SETTINGS_PATH, {}) or {})
    return s


def save_settings(s):
    write_json(SETTINGS_PATH, s)


# ---------- systems, sites and distance ----------

def enabled_systems(settings=None):
    """Keys of installed systems that are switched on in Settings."""
    installed = SYS.list_systems()
    want = (settings or load_settings()).get("systems")
    keys = [k for k in installed if want is None or k in want]
    return keys or list(installed)


def all_sites(systems=None):
    out = []
    for key, info in SYS.list_systems().items():
        if systems is None or key in systems:
            out.extend(info["sites"])
    return out


def miles(lat1, lon1, lat2, lon2):
    r = 3958.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def site_key(s):
    return "%s:%d-%d" % (s["system"], s["rfss"], s["site"])


def nearest_sites(lat, lon, systems=None, limit=None):
    """Sites with locations and control channels, nearest first, as (miles, site)."""
    out = []
    for s in all_sites(systems):
        if s.get("lat") is not None and s.get("cc"):
            out.append((miles(lat, lon, s["lat"], s["lon"]), s))
    out.sort(key=lambda x: x[0])
    return out[:limit] if limit else out


def find_site(key):
    """The site with this site_key, or None."""
    sysname, _, rest = str(key or "").partition(":")
    info = SYS.list_systems().get(sysname)
    if not info:
        return None
    return next((s for s in info["sites"] if site_key(s) == key), None)


def pinned_site(settings):
    """The site Settings pins the scanner to, if it is still installed and usable."""
    s = find_site((settings or {}).get("pin"))
    return s if s and s.get("cc") else None


def nearby_sites(settings, lat, lon, min_count=6):
    """Sites of the enabled systems within the search radius, nearest first, as
    (miles, site); always at least the nearest few, so the list is never empty."""
    r = float(settings.get("radius_mi") or 60)
    near = nearest_sites(lat, lon, enabled_systems(settings))
    inside = [x for x in near if x[0] <= r]
    return inside if len(inside) >= min_count else near[:min_count]


def describe_point(lat, lon):
    """Short human label: 'near Troy (KS 2-7), 3 mi'."""
    near = nearest_sites(lat, lon, limit=1)
    if not near:
        return "%.3f, %.3f" % (lat, lon)
    d, s = near[0]
    short = SYS.list_systems().get(s["system"], {}).get("short", s["system"])
    return "near %s (%s %d-%d), %.0f mi" % (s["name"], short, s["rfss"], s["site"], d)


# ---------- USB GPS ----------

def list_serial_devices():
    """USB serial devices, preferring stable /dev/serial/by-id names."""
    devices, seen = [], set()
    for link in sorted(glob.glob("/dev/serial/by-id/*")):
        real = os.path.realpath(link)
        seen.add(real)
        name = os.path.basename(link)
        if name.startswith("usb-"):
            name = name[4:]
        for suffix in ("-if00-port0", "-if00", "-port0"):
            if name.endswith(suffix):
                name = name[: -len(suffix)]
        name = name.replace("_", " ").strip()
        devices.append({"path": link, "dev": real, "name": name})
    for dev in sorted(glob.glob("/dev/ttyACM*") + glob.glob("/dev/ttyUSB*")):
        if dev not in seen:
            devices.append({"path": dev, "dev": dev, "name": os.path.basename(dev)})
    return devices


BAUDS = {4800: termios.B4800, 9600: termios.B9600, 38400: termios.B38400,
         115200: termios.B115200}


def open_serial(path, baud):
    fd = os.open(path, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
    attrs = termios.tcgetattr(fd)
    attrs[0] = 0                                   # iflag: raw
    attrs[1] = 0                                   # oflag
    attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
    attrs[3] = 0                                   # lflag: no echo, non-canonical
    attrs[4] = attrs[5] = BAUDS[baud]
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    termios.tcflush(fd, termios.TCIFLUSH)
    return fd


def _nmea_ok(line):
    if not line.startswith("$") or "*" not in line:
        return False
    body, _, cs = line[1:].partition("*")
    calc = 0
    for ch in body:
        calc ^= ord(ch)
    try:
        return calc == int(cs[:2], 16)
    except ValueError:
        return False


def _coord(value, hemi, deg_len):
    if not value:
        return None
    v = float(value[:deg_len]) + float(value[deg_len:]) / 60.0
    return -v if hemi in ("S", "W") else v


class NmeaState:
    """Accumulates fix information from NMEA sentences."""

    def __init__(self):
        self.sentences = 0
        self.fix = False
        self.lat = self.lon = None
        self.sats = None
        self.fix_time = None

    def feed(self, line):
        line = line.strip()
        if not _nmea_ok(line):
            return
        self.sentences += 1
        f = line[1:line.index("*")].split(",")
        kind = f[0][2:]
        try:
            if kind == "RMC" and len(f) > 6:
                if f[2] == "A":
                    self.lat, self.lon = _coord(f[3], f[4], 2), _coord(f[5], f[6], 3)
                    self.fix, self.fix_time = True, time.time()
                else:
                    self.fix = False
            elif kind == "GGA" and len(f) > 7:
                self.sats = int(f[7]) if f[7] else self.sats
                if f[6] and f[6] != "0" and f[2]:
                    self.lat, self.lon = _coord(f[2], f[3], 2), _coord(f[4], f[5], 3)
                    self.fix, self.fix_time = True, time.time()
        except (ValueError, IndexError):
            pass

    def as_dict(self):
        fresh = self.fix and self.fix_time and time.time() - self.fix_time < 10
        return {"nmea": self.sentences > 0, "fix": bool(fresh), "lat": self.lat,
                "lon": self.lon, "sats": self.sats}


def read_nmea(fd, state, seconds, buf=b""):
    """Read from fd for up to `seconds`, feeding complete lines to state. Returns leftover bytes."""
    end = time.time() + seconds
    while time.time() < end:
        r, _, _ = select.select([fd], [], [], max(0.0, min(0.5, end - time.time())))
        if not r:
            continue
        try:
            chunk = os.read(fd, 1024)
        except BlockingIOError:
            continue
        if not chunk:
            time.sleep(0.1)
            continue
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            state.feed(line.decode("ascii", "replace"))
        buf = buf[-512:]
    return buf


def probe_gps(path, seconds_per_baud=2.0):
    """Check a device for NMEA output, trying common baud rates."""
    for baud in (9600, 4800, 38400, 115200):
        st = NmeaState()
        try:
            fd = open_serial(path, baud)
        except OSError as e:
            return {"nmea": False, "fix": False, "error": e.strerror or str(e)}
        try:
            read_nmea(fd, st, seconds_per_baud)
        finally:
            os.close(fd)
        if st.sentences:
            d = st.as_dict()
            d["baud"] = baud
            return d
    return {"nmea": False, "fix": False}
