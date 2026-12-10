"""Trunked-system registry and RadioReference CSV importer.

The standard import format is RadioReference's trunked-system CSV download:
  *trs_sites_<SID>.csv  RFSS,Site Dec,Site Hex,Site NAC,Description,County Name,Lat,Lon,Range,Frequencies...
  *trs_tg_<SID>.csv     Decimal,Hex,Alpha Tag,Mode,Description,Tag,Category
Any filename prefix is allowed (e.g. KC_MARRS_trs_sites_6916.csv); files are
paired by the SID number.

Each imported system lives in ~/scanner/systems/<SID>/:
  system.json       name, short name, SID, demod, learned WACN / System ID
  sites.json        sites with location, NAC, control and voice channels
  tags.tsv          generated: RadioReference alpha tags + tags_custom.tsv overrides
  tags_custom.tsv   your own talkgroup names (kept on update)
  blacklist.txt     locked-out talkgroups (kept on update)
  src/              the CSVs it was imported from
"""
import csv
import glob
import io
import json
import os
import re
import shutil
import subprocess
import time

SCANNER_DIR = "/home/pi/scanner"
SYSTEMS_DIR = os.path.join(SCANNER_DIR, "systems")
IMPORT_DIR = os.path.join(SCANNER_DIR, "import")
USB_MOUNT = "/mnt/pitrunker-usb"

SITES_HEADER = ["RFSS", "Site Dec", "Site Hex", "Site NAC", "Description", "County Name",
                "Lat", "Lon", "Range", "Frequencies"]
TG_HEADER = ["Decimal", "Hex", "Alpha Tag", "Mode", "Description", "Tag", "Category"]
NAME_RE = re.compile(r"^(?P<prefix>.*?)[_\- ]?trs_(?P<kind>sites|tg)_(?P<sid>\d+)\.csv$", re.I)


class ImportError_(Exception):
    pass


# ---------- parsing ----------

def _rows(text):
    return list(csv.reader(io.StringIO(text)))


def _read(path):
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        return f.read()


def parse_sites(text):
    rows = _rows(text)
    if not rows or [h.strip() for h in rows[0][:10]] != SITES_HEADER:
        raise ImportError_("not a RadioReference sites file (header doesn't match)")
    sites = []
    for r in rows[1:]:
        if len(r) < 10 or not r[0].strip():
            continue
        try:
            freqs = [f.strip() for f in r[9:] if f.strip()]
            sites.append({
                "rfss": int(r[0]),
                "site": int(r[1]),
                "nac": ("0x" + r[3].strip().lower()) if r[3].strip() else None,
                "name": r[4].strip(),
                "county": r[5].strip(),
                "lat": float(r[6]) if r[6].strip() else None,
                "lon": float(r[7]) if r[7].strip() else None,
                "range_mi": float(r[8]) if r[8].strip() else None,
                # "c" = control channel, "a" = alternate control channel
                "cc": [float(f.rstrip("ca")) for f in freqs if f[-1] in "ca"],
                "voice": [float(f) for f in freqs if f[-1].isdigit()],
            })
        except ValueError as e:
            raise ImportError_("bad site row %r: %s" % (r[:5], e))
    if not sites:
        raise ImportError_("sites file has no sites")
    return sites


def parse_tgs(text):
    rows = _rows(text)
    if not rows or [h.strip() for h in rows[0][:7]] != TG_HEADER:
        raise ImportError_("not a RadioReference talkgroup file (header doesn't match)")
    tgs = {}
    for r in rows[1:]:
        if len(r) < 7 or not r[0].strip().isdigit():
            continue
        tgs[int(r[0])] = {"tag": r[2].strip() or r[4].strip(), "mode": r[3].strip(),
                          "desc": r[4].strip(), "service": r[5].strip(), "category": r[6].strip()}
    if not tgs:
        raise ImportError_("talkgroup file has no talkgroups")
    return tgs


def guess_name(prefix, sid):
    p = re.sub(r"[_\-]+", " ", prefix or "").strip()
    return p if p else "System %s" % sid


def short_name(name):
    n = name.strip()
    if len(n) <= 8:
        return n.upper()
    words = [w for w in re.split(r"\s+", n) if w]
    caps = [w for w in words if w.isupper() and len(w) > 2]
    if caps:
        return caps[0][:8]
    return "".join(w[0] for w in words).upper()[:5]


# ---------- registry ----------

def system_dir(key):
    return os.path.join(SYSTEMS_DIR, key)


def _json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=1)
    os.replace(tmp, path)


_cache = {"sig": None, "data": {}}


def list_systems():
    """{key: system.json + "sites": [...]}, cached until a file changes."""
    paths = sorted(glob.glob(os.path.join(SYSTEMS_DIR, "*", "system.json")))
    sig = []
    for p in paths:
        s = os.path.join(os.path.dirname(p), "sites.json")
        try:
            sig.append((p, os.path.getmtime(p), os.path.getmtime(s)))
        except OSError:
            pass
    sig = tuple(sig)
    if sig != _cache["sig"]:
        data = {}
        for p, _, _ in sig:
            info = _json(p)
            sites = _json(os.path.join(os.path.dirname(p), "sites.json"), [])
            if not info:
                continue
            key = info["key"]
            for s in sites:
                s["system"] = key
            info["sites"] = sites
            data[key] = info
        _cache.update(sig=sig, data=data)
    return _cache["data"]


def update_system(key, **fields):
    p = os.path.join(system_dir(key), "system.json")
    info = _json(p)
    if info is None:
        raise KeyError(key)
    info.update(fields)
    _write_json(p, info)
    return info


def summary(info):
    """System info without the site list, for the UI."""
    sites = info.get("sites", [])
    return {k: v for k, v in info.items() if k != "sites"} | {
        "n_sites": len(sites), "n_sites_cc": sum(1 for s in sites if s.get("cc"))}


def write_tags(key):
    """tags.tsv = RadioReference names, overridden by tags_custom.tsv."""
    d = system_dir(key)
    tags = {int(k): v["tag"] for k, v in (_json(os.path.join(d, "talkgroups.json"), {}) or {}).items()}
    custom = os.path.join(d, "tags_custom.tsv")
    if os.path.exists(custom):
        with open(custom, encoding="utf-8") as f:
            for line in f:
                parts = line.rstrip("\r\n").split("\t")
                if len(parts) >= 2 and parts[0].strip().isdigit():
                    tags[int(parts[0])] = parts[1]
    with open(os.path.join(d, "tags.tsv"), "w", encoding="utf-8", newline="\n") as f:
        for tgid in sorted(tags):
            f.write("%d\t%s\n" % (tgid, tags[tgid].replace("\t", " ")))
    return len(tags)


def import_system(sites_text, tg_text, sid, name=None, src_names=None):
    """Create or update a system from RadioReference CSV text. Returns its info."""
    sid = str(int(sid))
    sites = parse_sites(sites_text)
    tgs = parse_tgs(tg_text)
    d = system_dir(sid)
    os.makedirs(os.path.join(d, "src"), exist_ok=True)
    p = os.path.join(d, "system.json")
    info = _json(p) or {"key": sid, "sid": int(sid), "demod": "cqpsk", "wacn": None,
                        "sysid": None, "created": time.time()}
    if name:
        info["name"] = name.strip()[:40]
    info.setdefault("name", "System %s" % sid)
    info["short"] = info.get("short") or short_name(info["name"])
    info["updated"] = time.time()
    info["n_tgs"] = len(tgs)
    _write_json(os.path.join(d, "sites.json"), sites)
    _write_json(os.path.join(d, "talkgroups.json"), {str(k): v for k, v in tgs.items()})
    for fn in ("blacklist.txt", "tags_custom.tsv"):
        fp = os.path.join(d, fn)
        if not os.path.exists(fp):
            open(fp, "a").close()
    sn, tn = src_names or ("trs_sites_%s.csv" % sid, "trs_tg_%s.csv" % sid)
    with open(os.path.join(d, "src", os.path.basename(sn)), "w", encoding="utf-8") as f:
        f.write(sites_text)
    with open(os.path.join(d, "src", os.path.basename(tn)), "w", encoding="utf-8") as f:
        f.write(tg_text)
    _write_json(p, info)
    write_tags(sid)
    return dict(info, sites=sites)


def remove_system(key):
    d = system_dir(key)
    if not os.path.isfile(os.path.join(d, "system.json")):
        raise KeyError(key)
    shutil.rmtree(d)


# ---------- finding files to import ----------

def find_candidates(dirs=(IMPORT_DIR,)):
    """Pairs of RadioReference CSVs found in the import folder(s), by SID."""
    found = {}
    for base in dirs:
        for path in glob.glob(os.path.join(base, "**", "*.csv"), recursive=True):
            m = NAME_RE.match(os.path.basename(path))
            if not m:
                continue
            c = found.setdefault(m.group("sid"), {"sid": m.group("sid")})
            c[m.group("kind")] = path
            if m.group("prefix") and (m.group("kind") == "sites" or "prefix" not in c):
                c["prefix"] = m.group("prefix")
    installed = list_systems()
    out = []
    for sid, c in sorted(found.items()):
        item = {"sid": sid, "name": guess_name(c.get("prefix"), sid),
                "sites_file": os.path.basename(c.get("sites", "")) or None,
                "tg_file": os.path.basename(c.get("tg", "")) or None,
                "installed": sid in installed}
        if sid in installed:
            item["name"] = installed[sid]["name"]
        try:
            if "sites" not in c or "tg" not in c:
                raise ImportError_("needs both trs_sites_%s.csv and trs_tg_%s.csv" % (sid, sid))
            item["n_sites"] = len(parse_sites(_read(c["sites"])))
            item["n_tgs"] = len(parse_tgs(_read(c["tg"])))
        except ImportError_ as e:
            item["error"] = str(e)
        out.append(item)
    return out


def import_candidate(sid, name=None, dirs=(IMPORT_DIR,)):
    sid = str(int(sid))
    paths = {}
    for base in dirs:
        for path in glob.glob(os.path.join(base, "**", "*.csv"), recursive=True):
            m = NAME_RE.match(os.path.basename(path))
            if m and m.group("sid") == sid:
                paths[m.group("kind")] = path
                if m.group("kind") == "sites" and not name and sid not in list_systems():
                    name = guess_name(m.group("prefix"), sid)
    if "sites" not in paths or "tg" not in paths:
        raise ImportError_("both files for SID %s are needed" % sid)
    info = import_system(_read(paths["sites"]), _read(paths["tg"]), sid, name,
                         (paths["sites"], paths["tg"]))
    # Imported: the system keeps its own copy in src/, so clear the import folder.
    for path in paths.values():
        if os.path.realpath(path).startswith(os.path.realpath(IMPORT_DIR) + os.sep):
            try:
                os.remove(path)
            except OSError:
                pass
    return info


def save_upload(filename, text):
    """Store one uploaded CSV in the import folder (only RadioReference names)."""
    base = os.path.basename(filename or "")
    m = NAME_RE.match(base)
    if not m:
        raise ImportError_("%s: name should end in trs_sites_<SID>.csv or trs_tg_<SID>.csv" % base)
    (parse_sites if m.group("kind") == "sites" else parse_tgs)(text)   # validate first
    os.makedirs(IMPORT_DIR, exist_ok=True)
    with open(os.path.join(IMPORT_DIR, base), "w", encoding="utf-8") as f:
        f.write(text)
    return {"sid": m.group("sid"), "kind": m.group("kind")}


def copy_from_usb():
    """Mount each USB partition read-only, copy RadioReference CSVs to the import
    folder, unmount. Returns (files copied, drives checked)."""
    try:
        out = subprocess.run(["lsblk", "-J", "-p", "-o", "NAME,TRAN,FSTYPE,MOUNTPOINT,TYPE"],
                             capture_output=True, text=True, timeout=10).stdout
        devs = json.loads(out)["blockdevices"]
    except Exception as e:
        raise ImportError_("can't list drives: %s" % e)
    parts = []
    for d in devs:
        if d.get("tran") != "usb":
            continue
        kids = d.get("children") or [d]
        parts += [k for k in kids if k.get("fstype")]
    if not parts:
        raise ImportError_("no USB drive found")
    copied = []
    os.makedirs(IMPORT_DIR, exist_ok=True)
    for p in parts:
        mnt, mounted_here = p.get("mountpoint"), False
        if not mnt:
            subprocess.run(["sudo", "-n", "mkdir", "-p", USB_MOUNT], timeout=10)
            r = subprocess.run(["sudo", "-n", "mount", "-o", "ro", p["name"], USB_MOUNT],
                               capture_output=True, text=True, timeout=20)
            if r.returncode:
                continue
            mnt, mounted_here = USB_MOUNT, True
        try:
            for root, _, files in os.walk(mnt):
                if root.count(os.sep) - mnt.count(os.sep) > 2:
                    continue
                for fn in files:
                    if NAME_RE.match(fn):
                        shutil.copyfile(os.path.join(root, fn), os.path.join(IMPORT_DIR, fn))
                        copied.append(fn)
        finally:
            if mounted_here:
                subprocess.run(["sudo", "-n", "umount", USB_MOUNT], timeout=20)
    return copied, len(parts)
