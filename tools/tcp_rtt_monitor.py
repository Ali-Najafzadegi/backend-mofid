#!/usr/bin/env python3
"""Live TCP RTT to the EasyTrader OMS.

Each line is a new handshake. Linux does not refresh tcpi_rtt on keepalive
ACKs, and a payload byte gets a delayed ACK (~40 ms) that inflates the sample.
A fresh SYN/SYN-ACK is the RTT the kernel records at offset 68.

Usage:
  python3 tools/tcp_rtt_monitor.py
  python3 tools/tcp_rtt_monitor.py --interval 0.1
"""

from __future__ import annotations

import argparse
import socket
import struct
import time

# linux/tcp.h on 6.12: tcpi_rtt, tcpi_rttvar, tcpi_min_rtt.
_RTT_OFFSET = 68
_RTTVAR_OFFSET = 72
_MIN_RTT_OFFSET = 148

DEFAULT_HOST = "api-mts.orbis.easytrader.ir"
DEFAULT_PORT = 443


def read_tcp_info(sock: socket.socket) -> tuple[int, int, int]:
    raw = sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_INFO, 256)
    need = _MIN_RTT_OFFSET + 4
    if len(raw) < need:
        raise RuntimeError(f"TCP_INFO is {len(raw)} bytes, need {need}")
    rtt_us = struct.unpack_from("I", raw, _RTT_OFFSET)[0]
    rttvar_us = struct.unpack_from("I", raw, _RTTVAR_OFFSET)[0]
    min_rtt_us = struct.unpack_from("I", raw, _MIN_RTT_OFFSET)[0]
    return rtt_us, rttvar_us, min_rtt_us


def resolve(host: str, port: int) -> str:
    infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    return infos[0][4][0]


def one_sample(ip: str, port: int, timeout_s: float) -> tuple[int, int, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout_s)
        sock.connect((ip, port))
        return read_tcp_info(sock)
    finally:
        sock.close()


def monitor(host: str, port: int, interval_s: float, timeout_s: float) -> None:
    print(f"[*] Resolving {host}:{port} ...", flush=True)
    ip = resolve(host, port)
    print(
        f"[+] {ip}:{port}  a new handshake every {interval_s * 1000:.0f} ms. Ctrl+C to stop.",
        flush=True,
    )
    print(
        f"{'rtt_ms':>10} {'rttvar_ms':>10} {'min_rtt_ms':>10}  {'rtt_us':>8}",
        flush=True,
    )
    try:
        while True:
            started = time.perf_counter()
            try:
                rtt_us, rttvar_us, min_rtt_us = one_sample(ip, port, timeout_s)
            except OSError as exc:
                print(f"{'err':>10}  {exc}", flush=True)
            else:
                print(
                    f"{rtt_us / 1000.0:10.3f} {rttvar_us / 1000.0:10.3f} "
                    f"{min_rtt_us / 1000.0:10.3f}  {rtt_us:8d}",
                    flush=True,
                )
            remain = interval_s - (time.perf_counter() - started)
            if remain > 0:
                time.sleep(remain)
    except KeyboardInterrupt:
        print("\n[*] Stopped.", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Print live TCP handshake RTT to the OMS host.")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--interval", type=float, default=0.1, help="seconds between samples")
    parser.add_argument("--timeout", type=float, default=2.0, help="connect timeout seconds")
    args = parser.parse_args()
    if args.interval <= 0:
        raise SystemExit("--interval must be > 0")
    monitor(args.host, args.port, args.interval, args.timeout)


if __name__ == "__main__":
    main()
