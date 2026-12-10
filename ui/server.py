#!/usr/bin/env python3
"""piTrunker touchscreen UI backend.

Polls the OP25 HTTP terminal (port 8080), keeps a call history, and exposes a
small JSON API plus the static touchscreen page on port 8000.
Standard library only.
"""
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
import queue
import socket
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import common as C
import systems as SYS

OP25_URL = "http://127.0.0.1:8080/"
SCANNER_DIR = C.SCANNER_DIR
UI_DIR = os.path.dirname(os.path.abspath(__file__))
PORT = 8000
POLL_SECS = 0.5
ZIP_URL = "https://api.zippopotam.us/us/%s"   # used only when the user looks up a ZIP

lock = threading.Lock()
state = {
    "op25_up": False,
    "system": None,       # trunk info
    "call": None,         # active call or None
    "hold_tgid": 0,
    "decode_rate": 0.0,   # control channel messages per second
    "freq_error": 0,
    "updated": 0,
}
history = deque(maxlen=50)
_last_tsbk = (None, None)  # (count, time)


def op25_post(cmds, timeout=2):
    body = json.dumps(cmds).encode()
    req = urllib.request.Request(OP25_URL, data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"[]")


def current_system():
    try:
        with open(os.path.join(SCANNER_DIR, "current")) as f:
            s = f.read().strip()
            return s if s in SYS.list_systems() else None
    except OSError:
        return None


# Volume uses amixer -M (perceptual mapping): the raw PCM percentage on the
# bcm2835 headphone control is linear in dB (50% raw is about -51 dB), and its
# relative steps ("5%+") wrap around, so we always set an absolute mapped level.
def get_volume():
    try:
        out = subprocess.run(["amixer", "-M", "-c", "0", "sget", "PCM"],
                             capture_output=True, text=True, timeout=3).stdout
        m = re.search(r"\[(\d+)%\]", out)
        return int(m.group(1)) if m else None
    except Exception:
        return None


def set_volume(delta):
    cur = get_volume()
    if cur is None:
        raise RuntimeError("cannot read volume")
    new = max(0, min(100, cur + delta))
    subprocess.run(["amixer", "-q", "-M", "-c", "0", "sset", "PCM", "%d%%" % new],
                   timeout=3)


def poll_once():
    global _last_tsbk
    try:
        msgs = op25_post([{"command": "update", "arg1": 0, "arg2": 0}])
    except Exception:
        with lock:
            state["op25_up"] = False
            state["call"] = None
            state["updated"] = time.time()
        return

    trunk = chan = None
    for m in msgs:
        if m.get("json_type") == "trunk_update":
            trunk = next((v for v in m.values()
                          if isinstance(v, dict) and "top_line" in v), None)
        elif m.get("json_type") == "channel_update":
            chan = next((v for k, v in m.items()
                         if k.isdigit() and isinstance(v, dict)), None)

    now = time.time()
    with lock:
        state["op25_up"] = True
        state["updated"] = now
        if trunk:
            tsbks = None
            m = re.search(r"tsbks (\d+)", trunk.get("top_line", ""))
            if m:
                tsbks = int(m.group(1))
            prev_count, prev_time = _last_tsbk
            if tsbks is not None and prev_count is not None and now > prev_time:
                rate = max(0, tsbks - prev_count) / (now - prev_time)
                state["decode_rate"] = round(0.7 * state["decode_rate"] + 0.3 * rate, 1)
            _last_tsbk = (tsbks, now)
            state["system"] = {
                "name": trunk.get("system"),
                "wacn": trunk.get("wacn"),
                "sysid": trunk.get("sysid"),
                "nac": trunk.get("nac"),
                "rfss": trunk.get("rfid"),
                "site": trunk.get("stid"),
                "cc": trunk.get("rxchan"),
                "locked": bool(trunk.get("rxchan")) and now - (trunk.get("last_tsbk") or 0) < 5,
            }
        if chan:
            state["hold_tgid"] = chan.get("hold_tgid") or 0
            state["freq_error"] = chan.get("error") or 0
            tgid = chan.get("tgid")
            if tgid:
                call = {
                    "tgid": tgid,
                    "tag": chan.get("tag") or "",
                    "src": chan.get("srcaddr") or 0,
                    "srctag": chan.get("srctag") or "",
                    "freq": chan.get("freq"),
                    "encrypted": bool(chan.get("encrypted")),
                    "emergency": bool(chan.get("emergency")),
                }
                last = history[0] if history else None
                if last and last["tgid"] == tgid and now - last["end"] < 3:
                    last["end"] = now
                    if call["src"]:
                        last["src"] = call["src"]
                    last["tag"] = call["tag"] or last["tag"]
                else:
                    history.appendleft(dict(call, start=now, end=now))
                state["call"] = call
            else:
                state["call"] = None


def poller():
    last_system = current_system()
    while True:
        try:
            sysname = current_system()
            if sysname != last_system:      # roamer switched systems: old history is meaningless
                with lock:
                    history.clear()
                last_system = sysname
            poll_once()
        except Exception as e:  # keep polling no matter what
            print("poll error:", e, flush=True)
        time.sleep(POLL_SECS)


def lockout_persist(tgid):
    """Append tgid to the current system's blacklist file so it survives restarts."""
    sysname = current_system()
    if not sysname or not tgid:
        return
    path = os.path.join(SYS.system_dir(sysname), "blacklist.txt")
    try:
        with open(path) as f:
            existing = {line.strip() for line in f}
    except OSError:
        existing = set()
    if str(tgid) not in existing:
        with open(path, "a") as f:
            f.write("%d\n" % tgid)


def gps_devices():
    """Connected USB serial devices, each probed for NMEA (in parallel).
    The device the roamer is reading is reported from its status instead of
    being opened twice."""
    devices = C.list_serial_devices()
    roam = C.read_json(C.STATUS_PATH, {}) or {}
    in_use = (roam.get("gps") or {}).get("device")

    def probe(d):
        if in_use and os.path.realpath(in_use) == d["dev"]:
            g = roam["gps"]
            d.update(nmea=g.get("nmea"), fix=g.get("fix"), sats=g.get("sats"),
                     error=g.get("error"), in_use=True)
        else:
            d.update(C.probe_gps(d["path"], seconds_per_baud=1.5))
        return d

    if not devices:
        return []
    with ThreadPoolExecutor(max_workers=len(devices)) as ex:
        return list(ex.map(probe, devices))


def zip_lookup(zipcode):
    if not re.fullmatch(r"\d{5}", zipcode or ""):
        raise ValueError("Enter a 5-digit ZIP code")
    try:
        with urllib.request.urlopen(ZIP_URL % zipcode, timeout=6) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise ValueError("ZIP %s not found" % zipcode)
        raise ConnectionError("Lookup failed (HTTP %d)" % e.code)
    except (urllib.error.URLError, OSError):
        raise ConnectionError("No internet connection")
    p = data["places"][0]
    lat, lon = float(p["latitude"]), float(p["longitude"])
    return {"lat": lat, "lon": lon,
            "label": "%s, %s %s" % (p["place name"], p["state abbreviation"], zipcode)}


# ---------- audio streaming to web browsers ----------

AUDIO_COPY_PORT = 23466      # audiotap.py sends a copy of OP25's audio here
MAX_LISTENERS = 4
listeners = set()
listeners_lock = threading.Lock()


def audio_hub():
    """Receive OP25 audio from the tap and hand each frame to every web listener."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", AUDIO_COPY_PORT))
    while True:
        data = sock.recv(4096)
        if len(data) <= 2:          # start/end-of-call flags
            continue
        with listeners_lock:
            for q in listeners:
                try:
                    q.put_nowait(data)
                except queue.Full:  # slow client: drop audio rather than lag
                    pass


def stream_audio(handler):
    """Endless 8 kHz 16-bit little-endian mono PCM. Silence is sent while idle
    so dead connections are noticed."""
    q = queue.Queue(maxsize=50)     # ~1 s
    with listeners_lock:
        if len(listeners) >= MAX_LISTENERS:
            return handler.send_json({"error": "too many listeners"}, 503)
        listeners.add(q)
    try:
        handler.send_response(200)
        handler.send_header("Content-Type", "application/octet-stream")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Audio-Format", "s16le;rate=8000;channels=1")
        handler.end_headers()
        silence = bytes(320)
        while True:
            try:
                data = q.get(timeout=5)
            except queue.Empty:
                data = silence
            handler.wfile.write(data)
            handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass
    finally:
        with listeners_lock:
            listeners.discard(q)


def system_names():
    return {k: v["name"] for k, v in SYS.list_systems().items()}


def systems_overview():
    s = C.load_settings()
    enabled = C.enabled_systems(s)
    installed = [dict(SYS.summary(v), enabled=k in enabled,
                      priority=(s.get("priority") or {}).get(k, "normal"))
                 for k, v in sorted(SYS.list_systems().items(), key=lambda kv: kv[1]["name"])]
    return {"installed": installed, "candidates": SYS.find_candidates()}


def touch_systems(add=None, remove=None):
    """Record a change to the installed systems in settings, so the roamer re-plans."""
    s = C.load_settings()
    if remove:
        (s.get("priority") or {}).pop(remove, None)
    if s.get("systems") is not None:
        keys = [k for k in s["systems"] if k != remove]
        if add and add not in keys:
            keys.append(add)
        s["systems"] = keys or None
    s["systems_rev"] = time.time()
    C.save_settings(s)


def clean_settings(new):
    """Validate a partial settings update and merge it into the saved settings."""
    s = C.load_settings()
    if "location_mode" in new:
        if new["location_mode"] not in ("manual", "gps"):
            raise ValueError("bad location_mode")
        s["location_mode"] = new["location_mode"]
    if "gps_device" in new:
        dev = new["gps_device"]
        if dev is not None and not (isinstance(dev, str) and dev.startswith("/dev/")):
            raise ValueError("bad gps_device")
        s["gps_device"] = dev
    if "systems" in new:
        systems = [k for k in SYS.list_systems() if k in (new["systems"] or [])]
        if not systems:
            raise ValueError("Keep at least one system on")
        s["systems"] = systems
    if "priority" in new:
        installed = SYS.list_systems()
        pr = dict(s.get("priority") or {})
        for k, v in (new["priority"] or {}).items():
            if k not in installed or v not in C.PRIORITIES:
                raise ValueError("bad priority")
            if v == "normal":
                pr.pop(k, None)
            else:
                pr[k] = v
        s["priority"] = pr
    if "radius_mi" in new:
        if int(new["radius_mi"]) not in C.RADIUS_CHOICES:
            raise ValueError("bad radius")
        s["radius_mi"] = int(new["radius_mi"])
    if "manual" in new:
        m = new["manual"]
        lat, lon = float(m["lat"]), float(m["lon"])
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError("Latitude/longitude out of range")
        s["manual"] = {"lat": lat, "lon": lon,
                       "label": str(m.get("label") or "%.4f, %.4f" % (lat, lon))[:60],
                       "set_time": time.time()}
        s["location_mode"] = "manual"
    return s


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            with open(os.path.join(UI_DIR, "index.html"), "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/status":
            with lock:
                out = dict(state)
                out["history"] = list(history)[:10]
            out["current"] = current_system()
            out["systems"] = system_names()
            out["volume"] = get_volume()
            out["listeners"] = len(listeners)
            out["now"] = time.time()
            roam = C.read_json(C.STATUS_PATH)
            out["roam"] = roam if roam and time.time() - roam.get("time", 0) < 10 else None
            self.send_json(out)
        elif self.path == "/api/settings":
            self.send_json({"settings": C.load_settings(), "radius_choices": C.RADIUS_CHOICES,
                            "systems": system_names()})
        elif self.path == "/api/audio":
            stream_audio(self)
        elif self.path == "/api/systems":
            self.send_json(systems_overview())
        elif self.path == "/api/gps/devices":
            self.send_json({"devices": gps_devices()})
        elif self.path.startswith("/api/zip?"):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                r = zip_lookup((q.get("zip") or [""])[0])
                r["near"] = C.describe_point(r["lat"], r["lon"])
                self.send_json(r)
            except ValueError as e:
                self.send_json({"error": str(e)}, 400)
            except ConnectionError as e:
                self.send_json({"error": str(e)}, 503)
        elif self.path.startswith("/api/describe?"):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                lat, lon = float(q["lat"][0]), float(q["lon"][0])
            except (KeyError, ValueError):
                return self.send_json({"error": "bad lat/lon"}, 400)
            self.send_json({"near": C.describe_point(lat, lon)})
        else:
            self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self.send_json({"error": "bad json"}, 400)

        if self.path == "/api/cmd":
            cmd = data.get("cmd")
            tgid = int(data.get("tgid") or 0)
            if cmd not in ("hold", "skip", "lockout"):
                return self.send_json({"error": "bad cmd"}, 400)
            if cmd == "lockout" and not tgid:
                with lock:
                    tgid = (state["call"] or {}).get("tgid") or 0
                if not tgid:
                    return self.send_json({"error": "no active call"}, 409)
            try:
                op25_post([{"command": cmd, "arg1": tgid, "arg2": 0}])
            except Exception as e:
                return self.send_json({"error": "op25: %s" % e}, 502)
            if cmd == "lockout":
                lockout_persist(tgid)
            return self.send_json({"ok": True, "tgid": tgid})

        if self.path.startswith("/api/systems/"):
            return self.systems_post(self.path.rsplit("/", 1)[1], data)

        if self.path == "/api/settings":
            try:
                s = clean_settings(data)
            except (ValueError, TypeError, KeyError) as e:
                return self.send_json({"error": str(e)}, 400)
            C.save_settings(s)
            return self.send_json({"ok": True, "settings": s})

        if self.path == "/api/volume":
            try:
                set_volume(int(data.get("delta", 0)))
            except Exception as e:
                return self.send_json({"error": str(e)}, 500)
            return self.send_json({"ok": True, "volume": get_volume()})

        self.send_json({"error": "not found"}, 404)


def _systems_post(self, action, data):
    try:
        if action == "import":
            info = SYS.import_candidate(data["sid"], data.get("name"))
            touch_systems(add=info["key"])
            return self.send_json({"ok": True, "system": SYS.summary(info)})
        if action == "upload":
            saved = [SYS.save_upload(f["name"], f["text"]) for f in data.get("files", [])]
            if not saved:
                raise SYS.ImportError_("no files")
            done = []
            for sid in sorted({x["sid"] for x in saved}):
                cand = next((c for c in SYS.find_candidates() if c["sid"] == sid), None)
                if cand and not cand.get("error"):
                    info = SYS.import_candidate(sid, data.get("name") or None)
                    touch_systems(add=info["key"])
                    done.append(info["name"])
            return self.send_json({"ok": True, "saved": saved, "imported": done})
        if action == "usb":
            copied, drives = SYS.copy_from_usb()
            return self.send_json({"ok": True, "copied": copied, "drives": drives})
        if action == "remove":
            SYS.remove_system(str(data["key"]))
            touch_systems(remove=str(data["key"]))
            return self.send_json({"ok": True})
        if action == "rename":
            name = str(data.get("name") or "").strip()[:40]
            if not name:
                raise SYS.ImportError_("name is empty")
            info = SYS.update_system(str(data["key"]), name=name, short=SYS.short_name(name))
            touch_systems()
            return self.send_json({"ok": True, "system": SYS.summary(info)})
    except SYS.ImportError_ as e:
        return self.send_json({"error": str(e)}, 400)
    except (KeyError, ValueError, TypeError) as e:
        return self.send_json({"error": "bad request: %s" % e}, 400)
    return self.send_json({"error": "unknown action"}, 404)


Handler.systems_post = _systems_post


if __name__ == "__main__":
    threading.Thread(target=poller, daemon=True).start()
    threading.Thread(target=audio_hub, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
