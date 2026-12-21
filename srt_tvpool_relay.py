#!/usr/bin/env python3
"""Lightweight multi-client SRT fan-out relay for TV Pool using libsrt via ctypes.

Connects as an SRT caller to an upstream MediaMTX path (MPEG-TS) and listens
on a single UDP port, fanning out every 1316-byte MPEG-TS packet verbatim to
all connected SRT callers (no Stream ID required, optional AES-128 passphrase,
full multitrack audio & codec passthrough).
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import os
import signal
import socket
import struct
import sys
import threading
import time

# libsrt 1.4.x constants (from srt/srt.h)
SRT_INVALID_SOCKET = -1
SRT_ERROR = -1

SRTO_SNDSYN = 1
SRTO_RCVSYN = 2
SRTO_SNDBUF = 5
SRTO_RCVBUF = 6
SRTO_REUSEADDR = 9
SRTO_TSBPDMODE = 21
SRTO_LATENCY = 23
SRTO_PASSPHRASE = 26
SRTO_PBKEYLEN = 27
SRTO_SNDTIMEO = 28
SRTO_RCVTIMEO = 29
SRTO_TLPKTDROP = 31
SRTO_CONNTIMEO = 36
SRTO_SNDDROPDELAY = 39
SRTO_PAYLOADSIZE = 44
SRTO_STREAMID = 46
SRTO_TRANSTYPE = 50

SRTT_LIVE = 0

SRTS_BROKEN = 6
SRTS_CLOSED = 8
SRTS_NONEXIST = 9

SRT_ECONGEST = 6003
SRT_EASYNCSND = 6001
SRT_EASYNCRCV = 6002

TS_PAYLOAD = 1316

_running = True


def _load_libsrt():
    candidates = (
        "/usr/lib/x86_64-linux-gnu/libsrt-gnutls.so.1.4",
        "/usr/lib/aarch64-linux-gnu/libsrt-gnutls.so.1.4",
        "/usr/lib/x86_64-linux-gnu/libsrt.so.1.4",
        "/usr/lib/x86_64-linux-gnu/libsrt.so.1.5",
        ctypes.util.find_library("srt-gnutls"),
        ctypes.util.find_library("srt"),
    )
    for path in candidates:
        if path and (os.path.exists(path) or not path.startswith("/")):
            try:
                lib = ctypes.CDLL(path)
                break
            except OSError:
                continue
    else:
        raise RuntimeError("libsrt shared library not found on this host")

    lib.srt_startup.restype = ctypes.c_int
    lib.srt_cleanup.restype = ctypes.c_int
    lib.srt_create_socket.restype = ctypes.c_int
    lib.srt_close.argtypes = [ctypes.c_int]
    lib.srt_close.restype = ctypes.c_int
    lib.srt_setsockopt.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    lib.srt_setsockopt.restype = ctypes.c_int
    lib.srt_bind.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    lib.srt_bind.restype = ctypes.c_int
    lib.srt_listen.argtypes = [ctypes.c_int, ctypes.c_int]
    lib.srt_listen.restype = ctypes.c_int
    lib.srt_accept.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
    lib.srt_accept.restype = ctypes.c_int
    lib.srt_connect.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    lib.srt_connect.restype = ctypes.c_int
    lib.srt_recvmsg.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
    lib.srt_recvmsg.restype = ctypes.c_int
    lib.srt_sendmsg.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    lib.srt_sendmsg.restype = ctypes.c_int
    lib.srt_getsockstate.argtypes = [ctypes.c_int]
    lib.srt_getsockstate.restype = ctypes.c_int
    lib.srt_getlasterror.argtypes = [ctypes.POINTER(ctypes.c_int)]
    lib.srt_getlasterror.restype = ctypes.c_int
    lib.srt_getlasterror_str.restype = ctypes.c_char_p
    return lib


def _set_int(lib, sock: int, opt: int, value: int) -> int:
    v = ctypes.c_int(value)
    return lib.srt_setsockopt(sock, 0, opt, ctypes.byref(v), ctypes.sizeof(v))


def _set_str(lib, sock: int, opt: int, value: str) -> int:
    b = value.encode("utf-8")
    return lib.srt_setsockopt(sock, 0, opt, b, len(b))


def _sockaddr_in(ip: str, port: int) -> bytes:
    return struct.pack("=HH4s8s", socket.AF_INET, socket.htons(port), socket.inet_aton(ip), b"\x00" * 8)


def _configure_live(lib, sock: int, latency_ms: int, is_sender: bool = False):
    _set_int(lib, sock, SRTO_TRANSTYPE, SRTT_LIVE)
    _set_int(lib, sock, SRTO_PAYLOADSIZE, TS_PAYLOAD)
    _set_int(lib, sock, SRTO_LATENCY, latency_ms)
    _set_int(lib, sock, SRTO_TSBPDMODE, 1)
    _set_int(lib, sock, SRTO_TLPKTDROP, 1)
    _set_int(lib, sock, SRTO_SNDBUF, 4 * 1024 * 1024)
    _set_int(lib, sock, SRTO_RCVBUF, 4 * 1024 * 1024)
    if is_sender:
        _set_int(lib, sock, SRTO_SNDSYN, 0)
        _set_int(lib, sock, SRTO_SNDDROPDELAY, 500)


def main() -> int:
    global _running
    parser = argparse.ArgumentParser(description="Multi-client SRT TV Pool fan-out relay")
    parser.add_argument("--listen-port", type=int, required=True)
    parser.add_argument("--streamid", required=True)
    parser.add_argument("--source-host", default="127.0.0.1")
    parser.add_argument("--source-port", type=int, default=8890)
    parser.add_argument("--passphrase", default="")
    parser.add_argument("--latency", type=int, default=200)
    parser.add_argument("--max-clients", type=int, default=128)
    args = parser.parse_args()

    def _stop(_sig, _frame):
        global _running
        _running = False

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    lib = _load_libsrt()
    if lib.srt_startup() < 0:
        sys.stderr.write("srt_tvpool_relay: srt_startup failed\n")
        return 1

    clients_lock = threading.Lock()
    clients: list[int] = []

    def accept_loop():
        global _running
        ls = lib.srt_create_socket()
        if ls == SRT_INVALID_SOCKET:
            sys.stderr.write(f"srt_tvpool_relay: listener socket error: {lib.srt_getlasterror_str()}\n")
            _running = False
            return
        _set_int(lib, ls, SRTO_REUSEADDR, 1)
        _configure_live(lib, ls, args.latency, is_sender=False)
        _set_int(lib, ls, SRTO_RCVTIMEO, 500)
        if args.passphrase:
            _set_str(lib, ls, SRTO_PASSPHRASE, args.passphrase)
            _set_int(lib, ls, SRTO_PBKEYLEN, 16)

        sa = _sockaddr_in("0.0.0.0", args.listen_port)
        if lib.srt_bind(ls, sa, len(sa)) == SRT_ERROR:
            sys.stderr.write(f"srt_tvpool_relay: bind failed on {args.listen_port}: {lib.srt_getlasterror_str()}\n")
            lib.srt_close(ls)
            _running = False
            return
        if lib.srt_listen(ls, 64) == SRT_ERROR:
            sys.stderr.write(f"srt_tvpool_relay: listen failed on {args.listen_port}: {lib.srt_getlasterror_str()}\n")
            lib.srt_close(ls)
            _running = False
            return

        sys.stderr.write(
            f"srt_tvpool_relay: listening UDP 0.0.0.0:{args.listen_port} "
            f"(max_clients={args.max_clients}, passphrase={'on' if args.passphrase else 'off'})\n"
        )
        sys.stderr.flush()

        peer_buf = ctypes.create_string_buffer(128)
        while _running:
            peer_len = ctypes.c_int(128)
            cs = lib.srt_accept(ls, peer_buf, ctypes.byref(peer_len))
            if cs == SRT_INVALID_SOCKET:
                time.sleep(0.05)
                continue
            _configure_live(lib, cs, args.latency, is_sender=True)
            with clients_lock:
                if len(clients) >= args.max_clients:
                    lib.srt_close(cs)
                    sys.stderr.write(f"srt_tvpool_relay: max clients ({args.max_clients}) reached\n")
                    sys.stderr.flush()
                    continue
                clients.append(cs)
                active = len(clients)
            sys.stderr.write(f"srt_tvpool_relay: caller connected on {args.listen_port} (active={active})\n")
            sys.stderr.flush()

        lib.srt_close(ls)

    acc_thread = threading.Thread(target=accept_loop, daemon=True)
    acc_thread.start()

    recv_buf = ctypes.create_string_buffer(2048)
    src_addr = _sockaddr_in(args.source_host, args.source_port)
    while _running:
        src = lib.srt_create_socket()
        if src == SRT_INVALID_SOCKET:
            time.sleep(1.0)
            continue
        _configure_live(lib, src, args.latency, is_sender=False)
        _set_int(lib, src, SRTO_CONNTIMEO, 2000)
        _set_int(lib, src, SRTO_RCVTIMEO, 1000)
        _set_str(lib, src, SRTO_STREAMID, args.streamid)

        if lib.srt_connect(src, src_addr, len(src_addr)) == SRT_ERROR:
            lib.srt_close(src)
            time.sleep(0.5)
            continue

        sys.stderr.write(f"srt_tvpool_relay: connected upstream {args.source_host}:{args.source_port} ({args.streamid})\n")
        sys.stderr.flush()

        while _running:
            n = lib.srt_recvmsg(src, recv_buf, TS_PAYLOAD)
            if n > 0:
                with clients_lock:
                    if not clients:
                        continue
                    alive: list[int] = []
                    for cs in clients:
                        st = lib.srt_getsockstate(cs)
                        if st in (SRTS_BROKEN, SRTS_CLOSED, SRTS_NONEXIST):
                            lib.srt_close(cs)
                            continue
                        sent = lib.srt_sendmsg(cs, recv_buf, n, -1, 0)
                        if sent == SRT_ERROR:
                            err = lib.srt_getlasterror(None)
                            if err in (SRT_EASYNCSND, SRT_ECONGEST):
                                alive.append(cs)
                            else:
                                lib.srt_close(cs)
                        else:
                            alive.append(cs)
                    if len(alive) != len(clients):
                        clients[:] = alive
                        sys.stderr.write(f"srt_tvpool_relay: caller disconnected (active={len(clients)})\n")
                        sys.stderr.flush()
            elif n == SRT_ERROR:
                err = lib.srt_getlasterror(None)
                if err == SRT_EASYNCRCV:
                    continue
                break
            else:
                break

        lib.srt_close(src)
        if _running:
            time.sleep(0.5)

    _running = False
    acc_thread.join(timeout=2.0)
    with clients_lock:
        for cs in clients:
            lib.srt_close(cs)
        clients.clear()
    lib.srt_cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
