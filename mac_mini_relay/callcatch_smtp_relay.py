#!/usr/bin/env python3
"""callcatch-smtp-relay: one-port TCP relay from the HA host to Proton Bridge SMTP.

Runs on the Mac mini as a LaunchAgent (home.arpa.callcatch-smtp-relay).
Proton Bridge only listens on 127.0.0.1:1025.  This relay listens on ONE
LAN address and port, accepts connections ONLY from the allowlisted source
IPv4 address(es) (the Home Assistant host), and pipes raw bytes to
127.0.0.1:1025.  It never terminates TLS: the client runs STARTTLS end to
end with Bridge and pins Bridge's certificate, so the relay sees ciphertext
after the greeting and never sees the Bridge password.

Limits: max concurrent connections, idle timeout, max bytes per connection.
Logs: allow/deny decisions with the source address class only (no payload).
Python 3.9 standard library only (the Mac mini ships 3.9.6).

Config by environment (set in the LaunchAgent plist):
  RELAY_BIND        LAN IPv4 address of the Mac mini (never 0.0.0.0)
  RELAY_PORT        default 1026
  RELAY_ALLOW       comma list of allowed source IPv4 addresses (HA host)
  RELAY_TARGET_PORT default 1025 (Bridge SMTP on 127.0.0.1)
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import sys

log = logging.getLogger("callcatch-smtp-relay")
TARGET_HOST = "127.0.0.1"
MAX_CONN = 4
IDLE_S = 60
MAX_LIFE_S = 120  # SA R-L1: absolute connection lifetime
MAX_BYTES = 4 * 1024 * 1024


def parse_allow(raw: str) -> frozenset:
    out = set()
    for part in str(raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        ip = ipaddress.ip_address(part)
        if ip.version != 4 or not (ip.is_private or ip.is_loopback):
            raise ValueError("allowlist must be private IPv4 addresses")
        out.add(str(ip))
    if not out:
        raise ValueError("empty allowlist")
    return frozenset(out)


def check_bind(raw: str) -> str:
    ip = ipaddress.ip_address(str(raw or "").strip())
    if ip.version != 4 or ip.is_unspecified or not (ip.is_private or ip.is_loopback):
        raise ValueError("bind must be one private IPv4 address, never 0.0.0.0")
    return str(ip)


class Relay:
    def __init__(self, allow: frozenset, target_port: int = 1025,
                 max_conn: int = MAX_CONN, idle_s: float = IDLE_S, max_bytes: int = MAX_BYTES):
        self.allow = allow
        self.target_port = target_port
        self.max_conn = max_conn
        self.idle_s = idle_s
        self.max_bytes = max_bytes
        self.active = 0
        self.denied = 0

    async def _pipe(self, reader, writer, budget: list) -> None:
        try:
            while True:
                data = await asyncio.wait_for(reader.read(65536), timeout=self.idle_s)
                if not data:
                    break
                budget[0] += len(data)
                if budget[0] > self.max_bytes:
                    break
                writer.write(data)
                await writer.drain()
        except (asyncio.TimeoutError, ConnectionError, OSError):  # noqa: UP041 (py3.9: not the builtin)
            pass
        finally:
            try:
                writer.close()
            except Exception as exc:  # noqa: BLE001
                log.debug("close %s", type(exc).__name__)

    async def handle(self, reader, writer) -> None:
        peer = writer.get_extra_info("peername") or ("", 0)
        src = str(peer[0])
        if src not in self.allow or self.active >= self.max_conn:
            self.denied += 1
            log.warning("deny src=%s (%s)", src, "not-allowlisted" if src not in self.allow else "busy")  # SA R-L2
            writer.close()
            return
        self.active += 1
        try:
            try:
                up_r, up_w = await asyncio.wait_for(
                    asyncio.open_connection(TARGET_HOST, self.target_port), timeout=10)
            except (asyncio.TimeoutError, OSError):  # noqa: UP041 (py3.9: not the builtin)
                log.warning("bridge unreachable")
                writer.close()
                return
            log.info("allow")
            budget = [0]
            try:
                await asyncio.wait_for(
                    asyncio.gather(self._pipe(reader, up_w, budget), self._pipe(up_r, writer, budget)),
                    timeout=MAX_LIFE_S)
            except asyncio.TimeoutError:  # noqa: UP041 (py3.9: not the builtin)
                log.info("closed (max lifetime)")
            finally:
                for w in (up_w, writer):
                    try:
                        w.close()
                    except Exception as exc:  # noqa: BLE001
                        log.debug("close %s", type(exc).__name__)
        finally:
            self.active -= 1


async def serve(bind: str, port: int, relay: Relay):
    return await asyncio.start_server(relay.handle, host=bind, port=port, reuse_address=True)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        bind = check_bind(os.environ.get("RELAY_BIND", ""))
        allow = parse_allow(os.environ.get("RELAY_ALLOW", ""))
        port = int(os.environ.get("RELAY_PORT", "1026"))
        target = int(os.environ.get("RELAY_TARGET_PORT", "1025"))
    except (ValueError, TypeError) as exc:
        log.error("config refused: %s", exc)
        return 2
    relay = Relay(allow, target)

    async def run():
        server = await serve(bind, port, relay)
        log.info("listening on configured LAN address, port %s", port)
        async with server:
            await server.serve_forever()

    asyncio.run(run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
