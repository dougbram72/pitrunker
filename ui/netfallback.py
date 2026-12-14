#!/usr/bin/env python3
"""Wi-Fi hotspot fallback for piTrunker (runs as root, see scanner-net.service).

When the Pi has no network (no known Wi-Fi in range, no Ethernet), wlan0 is
turned into an access point "piTrunker-XXXX" so a phone or PC can join it and
open the scanner at http://10.42.0.1. While the hotspot is up and nobody is
connected to it, the known Wi-Fi networks are retried every few minutes.

Settings (settings.json, changed from the UI):
  hotspot           "auto" | "on" (always) | "off" (never)
  hotspot_password  8-63 characters; None = the default

Uses NetworkManager (nmcli); "shared" IPv4 mode gives DHCP + DNS via dnsmasq.
Status for the UI goes to /run/pitrunker/net.json.
"""
import ipaddress
import json
import os
import subprocess
import time

import common as C

CON = "pitrunker-hotspot"      # NetworkManager profile name
IFACE = "wlan0"
LOOP_SECS = 5
BOOT_GRACE = 60     # seconds offline after boot before the hotspot starts
LOST_GRACE = 30     # ... after a network is lost later on
RETRY_EVERY = 300   # while the hotspot has no clients, retry known networks this often
SUBNET = ipaddress.ip_network(C.HOTSPOT_ADDR + "/24", strict=False)


def log(*a):
    print(*a, flush=True)


def nmcli(*args, timeout=20, check=False):
    r = subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError((r.stderr or r.stdout).strip() or "nmcli failed")
    return r


def split_terse(line):
    """Split one line of `nmcli -t` output: ':' separates fields, '\\:' is a literal colon."""
    out, cur, esc = [], "", False
    for ch in line:
        if esc:
            cur += ch
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == ":":
            out.append(cur)
            cur = ""
        else:
            cur += ch
    out.append(cur)
    return out


def devices():
    """[{device, type, state, connection}] for real network devices."""
    r = nmcli("-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device")
    out = []
    for line in r.stdout.splitlines():
        f = split_terse(line)
        if len(f) == 4 and f[1] in ("wifi", "ethernet"):
            out.append(dict(zip(("device", "type", "state", "connection"), f)))
    return out


def client_profiles():
    """Saved Wi-Fi client networks: [(profile name, ssid)], hotspot excluded."""
    r = nmcli("-t", "-f", "NAME,TYPE", "connection", "show")
    out = []
    for line in r.stdout.splitlines():
        name, typ = (split_terse(line) + ["", ""])[:2]
        if name == CON or not typ.endswith("wireless"):
            continue
        g = nmcli("-t", "-g", "802-11-wireless.mode,802-11-wireless.ssid", "connection", "show", name)
        vals = g.stdout.strip().split("\n")
        mode = vals[0] if vals else ""
        ssid = vals[1] if len(vals) > 1 else ""
        if mode in ("", "infrastructure") and ssid:
            out.append((name, ssid))
    return out


def hotspot_ssid():
    try:
        with open("/sys/class/net/%s/address" % IFACE) as f:
            mac = f.read().strip().replace(":", "")
        return "piTrunker-" + mac[-4:].upper()
    except OSError:
        return "piTrunker"


def ensure_profile(ssid, psk):
    """Create the hotspot profile, or bring its name and password up to date.
    Returns True if an existing profile was changed."""
    names = [split_terse(l)[0] for l in nmcli("-t", "-f", "NAME", "connection", "show").stdout.splitlines()]
    settings = [
        "802-11-wireless.ssid", ssid,
        "802-11-wireless.mode", "ap",
        "802-11-wireless.band", "bg",
        "802-11-wireless.channel", "6",
        "ipv4.method", "shared",
        "ipv4.addresses", C.HOTSPOT_ADDR + "/24",
        "ipv6.method", "disabled",
        "802-11-wireless-security.key-mgmt", "wpa-psk",
        "802-11-wireless-security.proto", "rsn",
        "802-11-wireless-security.pairwise", "ccmp",
        "802-11-wireless-security.group", "ccmp",
        "802-11-wireless-security.pmf", "disable",   # some phones fail to join brcmfmac APs with PMF
        "802-11-wireless-security.psk", psk,
        "connection.autoconnect", "no",
    ]
    if CON not in names:
        nmcli("connection", "add", "type", "wifi", "ifname", IFACE, "con-name", CON, *settings, check=True)
        log("created hotspot profile", ssid)
        return False
    cur = nmcli("-s", "-t", "-g", "802-11-wireless.ssid,802-11-wireless-security.psk",
                "connection", "show", CON).stdout.strip().split("\n")
    if cur[:2] == [ssid, psk]:
        return False
    nmcli("connection", "modify", CON, *settings, check=True)
    log("updated hotspot profile", ssid)
    return True


def hotspot_up():
    log("starting hotspot")
    r = nmcli("--wait", "30", "connection", "up", CON, timeout=40)
    if r.returncode:
        raise RuntimeError((r.stderr or r.stdout).strip())


def hotspot_down():
    log("stopping hotspot")
    nmcli("--wait", "15", "connection", "down", CON, timeout=25)


def hotspot_clients():
    """Phones/PCs on the hotspot: neighbours in its subnet that are not failed."""
    try:
        r = subprocess.run(["ip", "-j", "neigh", "show", "dev", IFACE],
                           capture_output=True, text=True, timeout=5)
        n = 0
        for e in json.loads(r.stdout or "[]"):
            st = set(e.get("state") or [])
            if st & {"FAILED", "INCOMPLETE"}:
                continue
            try:
                if ipaddress.ip_address(e.get("dst", "")) in SUBNET:
                    n += 1
            except ValueError:
                pass
        return n
    except Exception:
        return 0


def try_known_networks(profiles):
    """Hotspot off, then join a saved network that is in range. Returns its SSID or None."""
    hotspot_down()
    time.sleep(2)
    nmcli("device", "wifi", "rescan", "ifname", IFACE)
    time.sleep(4)
    r = nmcli("-t", "-f", "SSID", "device", "wifi", "list", "ifname", IFACE)
    visible = {split_terse(l)[0] for l in r.stdout.splitlines()}
    for name, ssid in profiles:
        if ssid in visible:
            log("trying", ssid)
            if nmcli("--wait", "30", "connection", "up", name, timeout=40).returncode == 0:
                return ssid
    return None


def uptime():
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except OSError:
        return 0


def write_status(st):
    os.makedirs(os.path.dirname(C.NET_STATUS_PATH), exist_ok=True)
    tmp = C.NET_STATUS_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, C.NET_STATUS_PATH)


def main():
    ssid = hotspot_ssid()
    offline_since = None
    hs_since = None        # when the hotspot came up (or last retried known networks)
    last_cfg = None
    while True:
        s = C.load_settings()
        mode = s.get("hotspot") if s.get("hotspot") in C.HOTSPOT_MODES else "auto"
        psk = s.get("hotspot_password") or C.HOTSPOT_DEFAULT_PASSWORD
        st = {"time": time.time(), "mode": mode, "ssid": ssid, "password": psk,
              "address": C.HOTSPOT_ADDR, "active": False, "clients": 0,
              "online": False, "state": "", "error": None}
        try:
            if (ssid, psk) != last_cfg:
                if ensure_profile(ssid, psk) and any(
                        d["connection"] == CON for d in devices()):
                    hotspot_up()          # re-apply the new name / password
                last_cfg = (ssid, psk)

            devs = devices()
            wl = next((d for d in devs if d["device"] == IFACE), None)
            active = bool(wl and wl["connection"] == CON and wl["state"].startswith("connect"))
            online = [d for d in devs if d["state"] == "connected" and d["connection"] != CON]
            clients = hotspot_clients() if active else 0
            now = time.time()

            if wl is None:
                st["state"] = "No Wi-Fi adapter"
            elif mode == "off":
                if active:
                    hotspot_down()
                    active = False
            elif mode == "on":
                if not active:
                    hotspot_up()
                    active, hs_since = True, now
            else:                                         # auto
                if active:
                    hs_since = hs_since or now
                    if not clients and now - hs_since >= RETRY_EVERY:
                        profiles = client_profiles()
                        if online:                        # Ethernet came up: Wi-Fi can rejoin too
                            hotspot_down()
                            active = False
                        elif profiles:
                            joined = try_known_networks(profiles)
                            if joined:
                                log("joined", joined)
                                active = False
                            else:
                                hotspot_up()
                        hs_since = now
                elif online:
                    offline_since = None
                else:
                    offline_since = offline_since or now
                    grace = BOOT_GRACE if uptime() < 180 else LOST_GRACE
                    if now - offline_since >= grace:
                        hotspot_up()
                        active, hs_since, offline_since = True, now, None
            if not active:
                hs_since = None

            devs = devices()
            st["active"] = any(d["connection"] == CON and d["state"].startswith("connect") for d in devs)
            st["online"] = any(d["state"] == "connected" and d["connection"] != CON for d in devs)
            st["clients"] = hotspot_clients() if st["active"] else 0
            if not st["state"]:
                if st["active"]:
                    st["state"] = "Hotspot on"
                elif st["online"]:
                    st["state"] = "Connected"
                elif mode == "auto" and offline_since:
                    st["state"] = "No network; hotspot starts in %d s" % max(
                        0, (BOOT_GRACE if uptime() < 180 else LOST_GRACE) - (time.time() - offline_since))
                else:
                    st["state"] = "No network"
        except Exception as e:
            log("error:", e)
            st["error"] = str(e)[:200]
        try:
            write_status(st)
        except OSError as e:
            log("status write failed:", e)
        time.sleep(LOOP_SECS)


if __name__ == "__main__":
    main()
