# piTrunker

A portable P25 trunking scanner on a Raspberry Pi 4 with the official 7" touchscreen
and an RTL-SDR dongle, built on [boatbod OP25](https://github.com/boatbod/op25).

- Touchscreen UI (cage + Chromium kiosk): current call, recent calls, hold / skip /
  lockout, volume.
- Roams between sites and systems with no user input: picks control channels from
  the nearest sites to a GPS fix, an entered location, or the last site locked.
- Systems are added from RadioReference "sites" and "talkgroups" CSV downloads
  (USB drive, browser upload, or `~/scanner/import`). WACN / System ID are learned
  on first lock.
- Per-system priority for overlapping coverage.
- Location: USB GPS (NMEA, picked from a device list), or a ZIP code / lat-lon entered
  on screen. ZIP lookup uses the internet only when available and only sends the ZIP.
- Listen from any browser on the network (`http://<pi>:8000`, LISTEN button).

## Layout

| Path | What |
|---|---|
| `ui/server.py` | UI backend on port 8000: status, commands, settings, systems, audio stream |
| `ui/roamer.py` | Roaming supervisor: builds `run.json` and restarts `op25@run` |
| `ui/systems.py` | System registry and RadioReference CSV importer |
| `ui/common.py` | Settings, site database, distances, GPS / NMEA |
| `ui/audiotap.py` | Passes OP25 audio to the speaker and copies it to the web stream |
| `ui/index.html` | Touchscreen / browser UI (800x480) |
| `ui/*.service`, `config/op25@.service` | systemd units |
| `config/base.example.json` | OP25 device / audio / terminal settings template |

## Install (on the Pi)

1. Build OP25 in `~/op25`.
2. Copy `ui/` to `/home/pi/scanner/ui/` and `config/base.example.json` to
   `/home/pi/scanner/base.json`; adjust the SDR gain, ppm and offset.
3. Install the units: `sudo cp ui/*.service config/op25@.service /etc/systemd/system/`
   then `sudo systemctl daemon-reload` and
   `sudo systemctl enable --now scanner-audiotap scanner-ui scanner-roamer scanner-kiosk`.
4. Add systems from Settings → MANAGE… with RadioReference CSVs.

The `pi` user needs passwordless sudo for `systemctl restart op25@run` and `mount`,
and membership in `dialout` for GPS.

## Audio path

OP25 → UDP 23460 → `audiotap.py` → UDP 23456 (OP25 sockaudio → headphone jack)
and UDP 23466 → `server.py` `/api/audio` (8 kHz 16-bit mono PCM to browsers).
