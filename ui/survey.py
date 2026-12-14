"""Signal check: how strong each nearby control channel is.

OP25 has the only SDR and does not report signal level, so the roamer stops
OP25 for a few seconds and sweeps the control channel frequencies with
rtl_power. A P25 control channel transmits all the time, so its level above
the noise floor is a fair measure of how well the site is received.
Standard library only.
"""
import statistics
import subprocess
import time

BIN_HZ = 5000          # rtl_power rounds this to a power-of-two FFT (about 4.7 kHz)
CC_HALF_WIDTH = 6250   # a P25 channel is 12.5 kHz wide
GROUP_GAP = 2.0e6      # frequencies further apart than this get their own sweep
MIN_SPAN = 1.2e6       # sweep at least this wide so the noise floor is mostly empty bins
INTEGRATE_SECS = 2


def sdr_options(base):
    """rtl_power gain / ppm / device index from OP25's base.json device entry."""
    dev = ((base or {}).get("devices") or [{}])[0]
    opts = {"gain": None, "ppm": 0, "index": 0}
    for part in str(dev.get("gains") or "").split(","):
        name, _, val = part.partition(":")
        if name.strip().upper() == "LNA" and not dev.get("gain_mode"):
            try:
                opts["gain"] = float(val)
            except ValueError:
                pass
    try:
        opts["ppm"] = int(round(float(dev.get("ppm") or 0)))
    except (TypeError, ValueError):
        pass
    args = str(dev.get("args") or "rtl")
    if args.startswith("rtl=") and args[4:].isdigit():
        opts["index"] = int(args[4:])
    return opts


def groups(freqs_hz):
    """Split sorted frequencies into bands that one sweep can cover."""
    out = []
    for f in sorted(freqs_hz):
        if out and f - out[-1][-1] <= GROUP_GAP:
            out[-1].append(f)
        else:
            out.append([f])
    return out


def sweep(lo, hi, opts):
    """One rtl_power pass; returns [(hz, dB)]."""
    if hi - lo < MIN_SPAN:
        mid = (lo + hi) / 2
        lo, hi = mid - MIN_SPAN / 2, mid + MIN_SPAN / 2
    cmd = ["rtl_power", "-f", "%d:%d:%d" % (lo, hi, BIN_HZ), "-c", "0.25",
           "-i", str(INTEGRATE_SECS), "-1", "-d", str(opts["index"]), "-p", str(opts["ppm"])]
    if opts["gain"] is not None:
        cmd += ["-g", "%g" % opts["gain"]]
    for attempt in range(3):            # the dongle can take a moment to be released
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        bins = []
        for line in r.stdout.splitlines():
            p = [x.strip() for x in line.split(",")]
            if len(p) < 7:
                continue
            try:
                start, step = float(p[2]), float(p[4])
                bins.extend((start + i * step, float(v)) for i, v in enumerate(p[6:]))
            except ValueError:
                continue
        if bins:
            return bins
        time.sleep(1.5)
    err = (r.stderr or "").strip().splitlines()
    raise RuntimeError("rtl_power: " + (err[-1] if err else "no data"))


def measure(freqs_mhz, opts):
    """Level above the noise floor, in dB, for each control channel.
    Returns ({"851.57500": 19.0, ...}, [noise floor per band])."""
    levels, floors = {}, []
    for grp in groups(int(round(f * 1e6)) for f in freqs_mhz):
        bins = sweep(grp[0] - 50000, grp[-1] + 50000, opts)
        floor = statistics.median(v for _, v in bins)
        floors.append({"lo": grp[0] / 1e6, "hi": grp[-1] / 1e6, "floor_db": round(floor, 1)})
        for f in grp:
            near = [v for h, v in bins if abs(h - f) <= CC_HALF_WIDTH]
            if near:
                levels["%.5f" % (f / 1e6)] = round(max(near) - floor, 1)
    return levels, floors
