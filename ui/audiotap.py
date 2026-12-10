#!/usr/bin/env python3
"""Audio tap between OP25 and its sound player.

OP25 sends decoded audio (8 kHz 16-bit mono PCM, 320-byte frames, plus 2-byte
start/end flags) to TAP_PORT and TAP_PORT+1. Every packet is passed on unchanged
to OP25's player on PLAY_PORT (+1), so the headphone jack works as before, and a
copy goes to the UI server on COPY_PORT for streaming to web browsers.

Kept as its own small service so the speaker never depends on the web server.
"""
import select
import socket

TAP_PORT = 23460
PLAY_PORT = 23456
COPY_PORT = 23466
HOST = "127.0.0.1"


def main():
    out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    ins = {}
    for slot in (0, 1):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((HOST, TAP_PORT + slot))
        ins[s] = slot
    while True:
        ready, _, _ = select.select(list(ins), [], [], 5.0)
        for s in ready:
            try:
                data = s.recv(4096)
            except OSError:
                continue
            slot = ins[s]
            for port in (PLAY_PORT + slot, COPY_PORT):
                try:
                    out.sendto(data, (HOST, port))
                except OSError:
                    pass    # nothing listening (e.g. UI server restarting)


if __name__ == "__main__":
    main()
