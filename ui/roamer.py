#!/usr/bin/env python3
"""piTrunker roaming supervisor.

Works out where the scanner is, builds an OP25 control channel list from the
nearest sites (Kansas and Nebraska), and restarts OP25 (op25@run) when the
list needs to change.

Position, best first:
  gps mode    : a fresh GPS fix; without one, the last known position.
  manual mode : the location entered in Settings, then the location of each
                site the scanner locks onto (so it follows you as you drive).

When nothing decodes, it widens the search in rings (radius, 2x, 4x, rest of
the state) and tries each enabled system, nearest first.
"""
import copy
import json
import os
import re
import subprocess
import threading
import time
import urllib.request

import common as C
import systems as SYS

OP25_URL = "http://127.0.0.1:8080/"
SERVICE = "op25@run"
OP25_LOG = "/home/pi/scanner/op25-run.log"
TIMEOUT_RE = re.compile(rb"control channel timeout, freq\(([0-9.]+)\)")
TICK = 1.0
LOCK_STALE_SECS = 6         # no control channel message this long = not locked
RECENTER_MI = 15            # re-center the list once the position moves this far
MIN_RESTART_GAP = 60        # seconds between restarts while locked
MAX_CCS = 30                # control channels per list
SECS_PER_CC = 3.3           # OP25 tries each control channel for about 3.1 s
GPS_SAVE_EVERY = 60         # persist a GPS position at most this often
FAST_LOST_SECS = 20         # a site we had stops decoding this long: try others first
DEMOTE_SECS = 600           # ...and keep it at the end of the list this long
RETRY_BETTER_SECS = 1200    # locked on a lower-priority system: look for a better one this often
QUIET_SECS = 10             # ...but only after this long without a call
STALL_SECS = 12             # unlocked on one frequency this long = OP25 is stuck, not hunting


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


class GpsReader(threading.Thread):
    """Reads one GPS device in the background; reopens it if it goes away."""

    def __init__(self, path):
        super().__init__(daemon=True)
        self.path = path
        self.state = C.NmeaState()
        self.error = None
        self.baud = None
        self.stop = False

    def run(self):
        while not self.stop:
            fd = None
            try:
                for baud in (self.baud,) if self.baud else (9600, 4800, 38400, 115200):
                    fd = C.open_serial(self.path, baud)
                    probe = C.NmeaState()
                    C.read_nmea(fd, probe, 2.5)
                    if probe.sentences:
                        self.baud = baud
                        break
                    os.close(fd)
                    fd = None
                if fd is None:
                    self.error = "no NMEA data"
                    time.sleep(3)
                    continue
                self.error = None
                buf = b""
                while not self.stop:
                    buf = C.read_nmea(fd, self.state, 1.0, buf)
                    if not os.path.exists(self.path):
                        raise OSError("device unplugged")
            except OSError as e:
                self.error = e.strerror or str(e)
                self.state.fix = False
                time.sleep(3)
            finally:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

    def status(self):
        d = self.state.as_dict()
        d.update(device=self.path, error=self.error, baud=self.baud)
        return d


class Roamer:
    def __init__(self):
        self.settings = C.load_settings()
        self.settings_mtime = self._mtime(C.SETTINGS_PATH)
        self.state = C.read_json(C.STATE_PATH, {}) or {}
        self.gps = None
        self.plan = None
        self.stage = 0
        self.last_restart = 0
        self.lost_since = None
        self.locked_site = None
        self.op25 = {"up": False, "locked": False}
        self.last_reason = ""
        self.last_gps_save = 0
        self.demoted = {}           # site key -> time until which it goes last in lists
        self.last_locked_key = None
        self.hunt_seen = (None, 0)  # (last frequency OP25 logged a timeout on, when)
        self.log_pos = None
        self.stage_started = 0      # widening timer; not reset by stall restarts
        self.foreign = None         # (cc freq, time) when another P25 system answered
        self.last_busy = 0

    # ---------- inputs ----------

    @staticmethod
    def _mtime(path):
        try:
            return os.path.getmtime(path)
        except OSError:
            return None

    def reload_settings(self):
        """Returns True if settings changed in a way that needs a new plan."""
        m = self._mtime(C.SETTINGS_PATH)
        if m == self.settings_mtime:
            return False
        self.settings_mtime = m
        old, self.settings = self.settings, C.load_settings()
        manual = self.settings.get("manual")
        if manual and manual.get("set_time", 0) > (self.state.get("position") or {}).get("time", 0):
            self.state.pop("last_site", None)   # so the next site locked moves the position again
            self.set_position(manual["lat"], manual["lon"], "manual", manual.get("label", ""))
        keys = ("location_mode", "gps_device", "systems", "radius_mi", "manual", "systems_rev", "priority")
        return any(old.get(k) != self.settings.get(k) for k in keys)

    def update_gps(self):
        want = self.settings.get("gps_device") if self.settings.get("location_mode") == "gps" else None
        if self.gps and self.gps.path != want:
            self.gps.stop = True
            self.gps = None
        if want and not self.gps:
            self.gps = GpsReader(want)
            self.gps.start()

    def gps_fix(self):
        if self.gps:
            st = self.gps.status()
            if st["fix"] and st["lat"] is not None:
                return st
        return None

    def set_position(self, lat, lon, source, label):
        self.state["position"] = {"lat": lat, "lon": lon, "source": source,
                                  "label": label, "time": time.time()}
        C.write_json(C.STATE_PATH, self.state)

    def position(self):
        fix = self.gps_fix()
        if fix:
            if time.time() - self.last_gps_save > GPS_SAVE_EVERY:
                self.set_position(fix["lat"], fix["lon"], "gps", "GPS")
                self.last_gps_save = time.time()
            return {"lat": fix["lat"], "lon": fix["lon"], "source": "gps", "label": "GPS fix"}
        return self.state.get("position")

    def poll_op25(self):
        try:
            req = urllib.request.Request(
                OP25_URL, data=json.dumps([{"command": "update", "arg1": 0, "arg2": 0}]).encode(),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=2) as r:
                msgs = json.loads(r.read() or b"[]")
        except Exception:
            self.op25 = {"up": False, "locked": False}
            return
        trunk = chan = None
        for m in msgs:
            if m.get("json_type") == "trunk_update":
                trunk = next((v for v in m.values() if isinstance(v, dict) and "top_line" in v), None)
            elif m.get("json_type") == "channel_update":
                chan = next((v for k, v in m.items() if k.isdigit() and isinstance(v, dict)), None)
        # During a call OP25 is on a voice channel and control messages stop,
        # so an active call counts as locked.
        busy = bool(chan and chan.get("tgid"))
        locked = bool(trunk and trunk.get("rxchan") and (
            busy or time.time() - (trunk.get("last_tsbk") or 0) < LOCK_STALE_SECS))
        self.op25 = {"up": True, "locked": locked, "busy": busy,
                     "wacn": trunk.get("wacn") if trunk else None,
                     "nac": trunk.get("nac") if trunk else None,
                     "sysid": trunk.get("sysid") if trunk else None,
                     "rfss": trunk.get("rfid") if trunk else None,
                     "site": trunk.get("stid") if trunk else None,
                     "cc": trunk.get("rxchan") if trunk else None}

    def read_op25_log(self):
        """Follow OP25's log for hunting progress: while hunting it logs one
        'control channel timeout' line per frequency, about every 3 s."""
        try:
            size = os.path.getsize(OP25_LOG)
        except OSError:
            return
        if self.log_pos is None or size < self.log_pos:
            self.log_pos = size
            return
        if size == self.log_pos:
            return
        with open(OP25_LOG, "rb") as f:
            f.seek(self.log_pos)
            data = f.read(min(size - self.log_pos, 1 << 20))
        self.log_pos += len(data)
        hits = TIMEOUT_RE.findall(data)
        if hits:
            self.hunt_seen = (float(hits[-1]), time.time())

    def find_site(self):
        """The site OP25 is locked on, within the system the current plan is for.
        Learns the system's WACN / System ID (RadioReference CSVs don't carry them)
        the first time it locks on a listed site whose NAC matches."""
        o = self.op25
        if not o["locked"] or not self.plan:
            return None
        key = self.plan["system"]
        info = SYS.list_systems().get(key)
        if not info:
            return None
        known = info.get("sysid")
        if known and o["sysid"] is not None and int(known, 16) != o["sysid"]:
            self.foreign = (o.get("cc"), time.time())   # another system on a listed frequency
            return None
        site = next((s for s in info["sites"]
                     if s["rfss"] == o["rfss"] and s["site"] == o["site"]), None)
        if site and not known and o["sysid"] and o.get("wacn") is not None:
            if not site.get("nac") or int(site["nac"], 16) == o.get("nac"):
                SYS.update_system(key, wacn="0x%x" % o["wacn"], sysid="0x%x" % o["sysid"])
                log("learned %s: WACN %X, System ID %X" % (info["name"], o["wacn"], o["sysid"]))
        return site or {"system": key, "rfss": o["rfss"], "site": o["site"],
                        "name": "Site %s-%s" % (o["rfss"], o["site"]), "lat": None, "lon": None}

    # ---------- planning ----------

    def stages(self, pos):
        """Search order: rings of distance x enabled systems. Within a ring, higher
        priority systems first, then the system with the nearest site."""
        systems = C.enabled_systems(self.settings)
        r = float(self.settings.get("radius_mi") or 60)
        rings = [(0, r), (r, 2 * r), (2 * r, 4 * r), (4 * r, 1e9)]
        order = []
        for lo, hi in rings:
            ranked = []
            for k in systems:
                near = [(d, s) for d, s in C.nearest_sites(pos["lat"], pos["lon"], (k,)) if lo <= d < hi]
                if near:
                    ranked.append((C.priority_rank(self.settings, k), near[0][0], k, near))
            for _, _, k, near in sorted(ranked, key=lambda x: x[:2]):
                order.append({"system": k, "ring": (lo, hi), "sites": near})
        return order

    def better_system_skipped(self, pos):
        """True if an earlier search stage was for a higher-priority system than
        the one we ended up locked on."""
        mine = C.priority_rank(self.settings, self.plan["system"])
        return any(C.priority_rank(self.settings, st["system"]) < mine
                   for st in self.stages(pos)[:self.stage])

    def make_plan(self, pos, stage):
        order = self.stages(pos)
        if not order:
            return None
        st = order[stage % len(order)]
        now = time.time()
        self.demoted = {k: t for k, t in self.demoted.items() if t > now}
        ranked = sorted(st["sites"], key=lambda x: (C.site_key(x[1]) in self.demoted, x[0]))
        ccs, used_sites, cc_sites = [], [], {}
        for d, s in ranked:
            added = False
            for f in s["cc"]:
                if f not in ccs and len(ccs) < MAX_CCS:
                    ccs.append(f)
                    cc_sites[int(round(f * 1e6))] = C.site_key(s)
                    added = True
            if added:
                used_sites.append((d, s))
            if len(ccs) >= MAX_CCS:
                break
        return {
            "system": st["system"], "ring": st["ring"], "stage": stage % len(order),
            "stages": len(order), "ccs": ccs, "cc_sites": cc_sites,
            "center": {"lat": pos["lat"], "lon": pos["lon"], "source": pos.get("source")},
            "sites": [{"name": s["name"], "key": C.site_key(s), "mi": round(d, 1),
                       "demoted": C.site_key(s) in self.demoted} for d, s in used_sites],
            "hunt_secs": 15 + SECS_PER_CC * len(ccs),
        }

    def apply_plan(self, plan, reason):
        base = C.read_json(C.BASE_CONFIG)
        info = SYS.list_systems().get(plan["system"])
        if not base or not info:
            log("missing base.json or system", plan["system"])
            return
        d = SYS.system_dir(plan["system"])
        name = info.get("short") or info["name"]
        cfg = copy.deepcopy(base)
        cfg["channels"][0].update(name=name, trunking_sysname=name,
                                  destination="udp://127.0.0.1:23460",   # via audiotap.py
                                  demod_type=info.get("demod") or "cqpsk")
        cfg["trunking"]["chans"] = [{
            "nac": "0",                       # sites differ; accept any
            "wacn": info.get("wacn") or "0",
            "sysid": info.get("sysid") or "0",
            "sysname": name,
            "control_channel_list": ",".join("%.5f" % f for f in plan["ccs"]),
            "whitelist": "",
            "blacklist": os.path.join(d, "blacklist.txt"),
            "tgid_tags_file": os.path.join(d, "tags.tsv"),
            "rid_tags_file": "",
            "tdma_cc": False,
            "crypt_behavior": 2,
        }]
        C.write_json(C.RUN_CONFIG, cfg)
        with open(C.CURRENT_PATH, "w") as f:
            f.write(plan["system"] + "\n")
        self.plan = plan
        self.last_restart = time.time()
        self.lost_since = time.time()
        self.hunt_seen = (None, time.time())
        self.last_reason = reason
        log("plan: %s ring %d-%s mi, %d CCs, %d sites (%s) -- %s" % (
            plan["system"], plan["ring"][0], "all" if plan["ring"][1] > 1e8 else int(plan["ring"][1]),
            len(plan["ccs"]), len(plan["sites"]),
            ", ".join(s["name"] for s in plan["sites"][:4]), reason))
        subprocess.run(["sudo", "-n", "systemctl", "restart", SERVICE], timeout=30)

    def replan(self, pos, stage, reason, keep_timer=False):
        if not keep_timer or stage != self.stage:
            self.stage_started = time.time()
        self.stage = stage
        plan = self.make_plan(pos, stage)
        if plan:
            self.apply_plan(plan, reason)

    # ---------- main loop ----------

    def tick(self):
        now = time.time()
        changed = self.reload_settings()
        self.update_gps()
        self.poll_op25()
        self.read_op25_log()
        pos = self.position()

        if pos is None:
            # Nothing known yet: start from the first enabled system's first site.
            sites = [s for s in C.all_sites(C.enabled_systems(self.settings))
                     if s.get("lat") is not None and s.get("cc")]
            if not sites:
                return
            s = sites[0]
            self.set_position(s["lat"], s["lon"], "default", "no location set")
            pos = self.state["position"]

        if self.plan is None or changed:
            return self.replan(pos, 0, "settings changed" if changed else "startup")

        site = self.find_site()
        self.locked_site = site
        live_gps = self.gps_fix() is not None
        if self.foreign and now - self.foreign[1] < 3:
            # A different P25 system answered on one of this list's frequencies.
            cc = self.foreign[0]
            self.foreign = None
            key = self.plan.get("cc_sites", {}).get(int(cc or 0))
            if key:
                self.demoted[key] = now + DEMOTE_SECS
            return self.replan(pos, self.stage, "%.4f is another system" % ((cc or 0) / 1e6), keep_timer=True)
        if site:
            self.lost_since = None
            self.hunt_seen = (None, now)
            self.plan["had_lock"] = True
            self.last_locked_key = C.site_key(site)
            # Follow the site we are on unless GPS is giving a live position.
            if not live_gps and site.get("lat") is not None:
                last = self.state.get("last_site") or {}
                if last.get("key") != C.site_key(site):
                    self.state["last_site"] = {"key": C.site_key(site), "name": site["name"], "time": now}
                    self.set_position(site["lat"], site["lon"], "site", site["name"])
                    pos = self.state["position"]
            if self.op25.get("busy"):
                self.last_busy = now
            center = self.plan["center"]
            moved = C.miles(pos["lat"], pos["lon"], center["lat"], center["lon"])
            if moved > RECENTER_MI and now - self.last_restart > MIN_RESTART_GAP and not self.op25.get("busy"):
                return self.replan(pos, 0, "re-center, moved %.0f mi" % moved)
            if (self.stage > 0 and now - self.last_restart > RETRY_BETTER_SECS
                    and now - self.last_busy > QUIET_SECS and self.better_system_skipped(pos)):
                return self.replan(pos, 0, "retrying higher-priority system")
            return

        # Not locked.
        if self.lost_since is None:
            self.lost_since = now
        if live_gps:
            center = self.plan["center"]
            if C.miles(pos["lat"], pos["lon"], center["lat"], center["lon"]) > RECENTER_MI:
                return self.replan(pos, 0, "lost, GPS moved")
        if self.plan.get("had_lock") and now - self.lost_since > FAST_LOST_SECS:
            # OP25 can sit on a fading control channel without hunting (stray frames
            # keep resetting its retry count). Put that site last and restart around
            # the current position.
            if self.last_locked_key:
                self.demoted[self.last_locked_key] = now + DEMOTE_SECS
            return self.replan(pos, 0, "lost %s for %.0f s" % (self.last_locked_key, now - self.lost_since))
        # OP25 stuck on one weak frequency? It only moves on after 3 clean timeouts,
        # and stray frames keep resetting that count, so its timeout log goes quiet.
        freq, seen = self.hunt_seen
        if freq and now - seen > STALL_SECS and not self.op25.get("busy"):
            key = self.plan.get("cc_sites", {}).get(int(round(freq * 1e6)))
            if key:
                self.demoted[key] = now + DEMOTE_SECS
            return self.replan(pos, self.stage, "stuck on %.4f (%s)" % (freq, key), keep_timer=True)
        if now - self.stage_started > self.plan["hunt_secs"] * 1.5:
            nxt = (self.stage + 1) % max(1, self.plan["stages"])
            return self.replan(pos, nxt, "no lock in %.0f s, widening search" % (now - self.stage_started))

    def write_status(self):
        pos = self.position()
        site = self.locked_site
        plan = self.plan or {}
        names = {k: {"name": v["name"], "short": v.get("short") or v["name"]}
                 for k, v in SYS.list_systems().items()}
        status = {
            "systems": names,
            "time": time.time(),
            "mode": self.settings.get("location_mode"),
            "position": pos,
            "position_label": C.describe_point(pos["lat"], pos["lon"]) if pos else None,
            "gps": self.gps.status() if self.gps else None,
            "state": "locked" if site else ("hunting" if self.op25["up"] else "starting"),
            "site": ({"name": site["name"], "system": site["system"], "rfss": site["rfss"],
                      "site": site["site"], "county": site.get("county"),
                      "mi": round(C.miles(pos["lat"], pos["lon"], site["lat"], site["lon"]), 1)
                      if pos and site.get("lat") is not None else None} if site else None),
            "plan": {"system": plan.get("system"), "stage": plan.get("stage"),
                     "stages": plan.get("stages"), "ring": plan.get("ring"),
                     "n_ccs": len(plan.get("ccs", [])), "sites": plan.get("sites", [])[:8],
                     "hunt_secs": plan.get("hunt_secs")} if plan else None,
            "lost_secs": round(time.time() - self.lost_since) if self.lost_since and not site else 0,
            "last_reason": self.last_reason,
        }
        C.write_json(C.STATUS_PATH, status)

    def run(self):
        log("roamer starting")
        while True:
            try:
                self.tick()
                self.write_status()
            except Exception as e:
                log("error:", repr(e))
            time.sleep(TICK)


if __name__ == "__main__":
    Roamer().run()
