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
- Use it from a phone or PC browser too (`http://pitrunker.local` or the Pi's IP): the page
  adapts to phone screens; LISTEN plays the audio there. It can be added to a phone's home
  screen or installed as a desktop app window (steps for each browser under Settings →
  WI-FI · SCREEN). Over plain HTTP, Android opens the icon in a Chrome tab rather than its own
  window. Icons are drawn by `tools/make-icons.py` into `ui/icons/`.
- Wi-Fi hotspot fallback: when no known Wi-Fi or Ethernet is found for 30-60 s, the Pi
  starts a hotspot `piTrunker-XXXX` (password `pitrunker` until changed) and the scanner
  is at `http://10.42.0.1`. Known Wi-Fi is retried every 5 minutes while nobody is on the
  hotspot. Settings → WI-FI · SCREEN: AUTO / ALWAYS ON / OFF, and the password.
- Runs with or without a screen: Screen AUTO starts the touchscreen UI only when a display
  is connected, so the same card works headless; OFF also turns the backlight off.

## Layout

| Path | What |
|---|---|
| `ui/server.py` | UI backend on port 8000: status, commands, settings, systems, audio stream |
| `ui/roamer.py` | Roaming supervisor: builds `run.json` and restarts `op25@run` |
| `ui/systems.py` | System registry and RadioReference CSV importer |
| `ui/common.py` | Settings, site database, distances, GPS / NMEA |
| `ui/audiotap.py` | Passes OP25 audio to the speaker and copies it to the web stream |
| `ui/index.html` | Touchscreen (800x480) and phone / browser UI |
| `ui/netfallback.py` | Wi-Fi hotspot fallback (root, NetworkManager) |
| `ui/display_check.py` | Decides whether the kiosk runs (screen AUTO / ON / OFF) |
| `ui/*.service`, `config/op25@.service` | systemd units |
| `config/base.example.json` | OP25 device / audio / terminal settings template |

## Install (on the Pi)

1. Build OP25 in `~/op25`.
2. Copy `ui/` to `/home/pi/scanner/ui/` and `config/base.example.json` to
   `/home/pi/scanner/base.json`; adjust the SDR gain, ppm and offset.
3. Install the units: `sudo cp ui/*.service config/op25@.service /etc/systemd/system/`
   then `sudo systemctl daemon-reload` and
   `sudo systemctl enable --now scanner-audiotap scanner-ui scanner-roamer scanner-kiosk scanner-net`.
4. Add systems from Settings → MANAGE… with RadioReference CSVs.

The `pi` user needs passwordless sudo for `systemctl restart op25@run` / `scanner-kiosk`,
`systemctl reboot` / `poweroff` and `mount`,
and membership in `dialout` for GPS.

## Cloning to more SD cards

`tools/make-image.sh` turns a working Pi into a flashable image. On the Pi:

    sudo bash make-image.sh            # writes /var/tmp/pitrunker.img.xz

It copies the running system into an image sized to the data, not the card,
and prepares it so each flashed card acts like a new install on first boot:
the partition grows to fill the card, and the card gets a new disk ID,
machine-id and SSH host keys. Scanner services stop while it copies.

Flash the `.img.xz` with Raspberry Pi Imager (Use custom, and skip OS
customisation) or balenaEtcher. The card must be at least as large as the
uncompressed image. Before the first boot you can edit `network-config`
(Wi-Fi) or `user-data` (hostname) on the boot partition, and cloud-init will
apply the changes. The first boot takes a little longer than usual.

The image contains the Wi-Fi password, the `pi` login and its SSH key, so
keep it private.

## Audio path

OP25 → UDP 23460 → `audiotap.py` → UDP 23456 (OP25 sockaudio → headphone jack)
and UDP 23466 → `server.py` `/api/audio` (8 kHz 16-bit mono PCM to browsers).
