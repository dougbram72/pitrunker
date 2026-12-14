#!/usr/bin/env python3
"""Decide whether the touchscreen kiosk should run (ExecCondition of scanner-kiosk).

Settings "display":
  auto  run if a screen is connected (DSI touchscreen or HDMI monitor)
  on    always run
  off   never run, and turn the touchscreen backlight off

Exit 0 = start the kiosk; exit 1 = skip it (systemd does not count that as a
failure). Runs as root ("+" prefix in the unit) so it can switch the backlight.
"""
import glob
import sys

import common as C


def connected_displays():
    out = []
    for path in glob.glob("/sys/class/drm/card*-*/status"):
        name = path.split("/")[-2].split("-", 1)[1]      # card1-DSI-1 -> DSI-1
        if name.startswith("Writeback"):
            continue
        try:
            with open(path) as f:
                if f.read().strip() == "connected":
                    out.append(name)
        except OSError:
            pass
    return out


def set_backlight(on):
    for path in glob.glob("/sys/class/backlight/*/bl_power"):
        try:
            with open(path, "w") as f:
                f.write("0" if on else "4")      # FB_BLANK_UNBLANK / FB_BLANK_POWERDOWN
        except OSError:
            pass


def should_run(mode):
    if mode == "on":
        return True
    if mode == "off":
        return False
    return bool(connected_displays())


if __name__ == "__main__":
    mode = C.load_settings().get("display")
    mode = mode if mode in C.DISPLAY_MODES else "auto"
    run = should_run(mode)
    if "--set-backlight" in sys.argv:
        set_backlight(run)
    print("display=%s connected=%s -> %s" % (mode, ",".join(connected_displays()) or "none",
                                           "start" if run else "skip"), flush=True)
    sys.exit(0 if run else 1)
