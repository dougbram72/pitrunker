#!/bin/bash
# make-image.sh - build a flashable SD-card image of this (running) piTrunker Pi.
#
# Run ON THE PI:   sudo bash make-image.sh [output.img]
#
# Copies the live system file-by-file (rsync) into a right-sized image, so the
# image is only as big as the data (not the whole card) and is safe to make
# while the Pi is running. The copy is then "generalized" so every card flashed
# from it acts like a fresh Raspberry Pi OS install on first boot:
#   - root partition + filesystem grow to fill the new card
#   - new disk ID, machine-id and SSH host keys
#   - cloud-init re-reads user-data / network-config on the boot partition,
#     so Wi-Fi, hostname and user can be changed per card before first boot
# The output is xz-compressed (.img.xz) - flash it with Raspberry Pi Imager
# ("Use custom") or balenaEtcher.
set -euo pipefail

OUT=${1:-/var/tmp/pitrunker.img}
SRC_DISK=/dev/mmcblk0
MNT=/mnt/pitrunker-image
SCANNER_UNITS="scanner-roamer scanner-audiotap scanner-ui op25@run"

[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
for t in rsync sfdisk losetup mkfs.vfat mkfs.ext4 xz; do
  command -v $t >/dev/null || { echo "missing $t" >&2; exit 1; }
done

LOOP=
cleanup() {
  set +e
  umount "$MNT/boot/firmware" 2>/dev/null
  umount "$MNT" 2>/dev/null
  [ -n "$LOOP" ] && losetup -d "$LOOP"
  echo "restarting scanner services"
  systemctl start $SCANNER_UNITS 2>/dev/null
}
trap cleanup EXIT

EXCLUDES=(
  --exclude=/dev/* --exclude=/proc/* --exclude=/sys/* --exclude=/run/*
  --exclude=/tmp/* --exclude=/var/tmp/* --exclude=/mnt/* --exclude=/media/*
  --exclude=/lost+found --exclude=/var/swap
  --exclude=/var/cache/apt/archives/*.deb --exclude=/var/cache/apt/*.bin
  --exclude=/boot/firmware/*
  --exclude="$OUT" --exclude="$OUT.xz"
)

echo "== stopping scanner services (so its files are consistent)"
systemctl stop $SCANNER_UNITS || true
apt-get clean

echo "== sizing image"
USED_KB=$(du -sxk "${EXCLUDES[@]}" / 2>/dev/null | cut -f1)
# partition table layout of the source card
P1_START=$(sfdisk -d $SRC_DISK | awk -F'[=,]' '/p1 :/{gsub(/ /,"",$2);print $2}')
P1_SIZE=$(sfdisk -d $SRC_DISK | awk -F'[=,]' '/p1 :/{gsub(/ /,"",$4);print $4}')
P2_START=$(sfdisk -d $SRC_DISK | awk -F'[=,]' '/p2 :/{gsub(/ /,"",$2);print $2}')
DISK_ID=$(sfdisk -d $SRC_DISK | awk '/label-id/{print $2}')
# root fs = used + 20% + 1 GiB headroom (it grows to fill the card on first boot)
ROOT_KB=$(( USED_KB * 12 / 10 + 1024 * 1024 ))
ROOT_SECTORS=$(( ROOT_KB * 2 ))
TOTAL_SECTORS=$(( P2_START + ROOT_SECTORS ))
echo "   data ${USED_KB} KiB -> image $(( TOTAL_SECTORS / 2048 )) MiB"

FREE_KB=$(df -k --output=avail "$(dirname "$OUT")" | tail -1)
[ "$FREE_KB" -gt $(( TOTAL_SECTORS / 2 + USED_KB / 2 )) ] || { echo "not enough free space for $OUT" >&2; exit 1; }

echo "== creating $OUT"
rm -f "$OUT" "$OUT.xz"
truncate -s $(( TOTAL_SECTORS * 512 )) "$OUT"
sfdisk --quiet "$OUT" <<EOF
label: dos
label-id: $DISK_ID
unit: sectors
start=$P1_START, size=$P1_SIZE, type=c
start=$P2_START, type=83
EOF
LOOP=$(losetup -Pf --show "$OUT")
mkfs.vfat -F 32 -n bootfs "${LOOP}p1" >/dev/null
mkfs.ext4 -q -L rootfs "${LOOP}p2"

mkdir -p "$MNT"
mount "${LOOP}p2" "$MNT"
mkdir -p "$MNT/boot/firmware"
mount "${LOOP}p1" "$MNT/boot/firmware"

echo "== copying root filesystem"
rsync -aHAXx --numeric-ids --info=progress2 "${EXCLUDES[@]}" / "$MNT/"
echo "== copying boot partition"
rsync -rt --modify-window=2 /boot/firmware/ "$MNT/boot/firmware/"

echo "== generalizing"
R=$MNT
# first-boot partition grow + new disk ID (Raspberry Pi OS initramfs hooks)
grep -q ' resize' "$R/boot/firmware/cmdline.txt" || sed -i '1 s/$/ resize/' "$R/boot/firmware/cmdline.txt"
# filesystem grow on first boot
ln -sf /usr/lib/systemd/system/rpi-resize.service "$R/etc/systemd/system/sysinit.target.wants/rpi-resize.service"
# mark as first boot: new machine-id, regenerate_ssh_host_keys.service runs
echo uninitialized > "$R/etc/machine-id"
[ -f "$R/var/lib/dbus/machine-id" ] && [ ! -L "$R/var/lib/dbus/machine-id" ] && rm -f "$R/var/lib/dbus/machine-id"
rm -f "$R"/etc/ssh/ssh_host_*
rm -f "$R/var/lib/systemd/random-seed"
# cloud-init runs again from /boot/firmware/{user-data,network-config}
rm -rf "$R"/var/lib/cloud/*
# logs, runtime state, shell history
find "$R/var/log" -type f \( -name '*.gz' -o -name '*.[0-9]' -o -name '*.old' \) -delete
find "$R/var/log" -type f -exec truncate -s 0 {} +
rm -rf "$R"/var/log/journal/*
rm -f "$R"/home/pi/scanner/*.log "$R"/home/pi/scanner/roam_state.json "$R"/home/pi/scanner/roam_status.json \
      "$R"/home/pi/scanner/survey.json "$R"/home/pi/scanner/survey_req.json
rm -f "$R"/home/pi/.bash_history "$R"/root/.bash_history "$R"/home/pi/op25_install.log

sync
umount "$MNT/boot/firmware"
umount "$MNT"
e2fsck -fy "${LOOP}p2" >/dev/null || true
losetup -d "$LOOP"; LOOP=
rmdir "$MNT"

echo "== compressing (several minutes)"
xz -T0 -6 -v "$OUT"
ls -lh "$OUT.xz"
sha256sum "$OUT.xz" | tee "$OUT.xz.sha256"
echo "done: $OUT.xz"
