"""Offline tests for the Mac mini relay (loopback sockets only)."""
import asyncio
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import callcatch_smtp_relay as relay  # noqa: E402


def test_config_guards():
    with pytest.raises(ValueError):
        relay.check_bind("0.0.0.0")
    with pytest.raises(ValueError):
        relay.check_bind("8.8.8.8")
    assert relay.check_bind("192.168.1.5") == "192.168.1.5"
    with pytest.raises(ValueError):
        relay.parse_allow("")
    with pytest.raises(ValueError):
        relay.parse_allow("8.8.8.8")
    assert relay.parse_allow("10.0.0.2, 127.0.0.1") == frozenset({"10.0.0.2", "127.0.0.1"})


async def _echo_bridge():
    async def h(r, w):
        w.write(b"220 bridge\r\n")
        await w.drain()
        data = await r.read(100)
        w.write(b"echo:" + data)
        await w.drain()
        w.close()
    srv = await asyncio.start_server(h, "127.0.0.1", 0)
    return srv, srv.sockets[0].getsockname()[1]


def test_allowlisted_source_is_piped_and_others_denied():
    async def go():
        bridge, bport = await _echo_bridge()
        ok = relay.Relay(frozenset({"127.0.0.1"}), bport, idle_s=2)
        s1 = await relay.serve("127.0.0.1", 0, ok)
        p1 = s1.sockets[0].getsockname()[1]
        r, w = await asyncio.open_connection("127.0.0.1", p1)
        assert await r.readline() == b"220 bridge\r\n"
        w.write(b"EHLO x\r\n")
        await w.drain()
        assert (await r.read(100)).startswith(b"echo:EHLO x")
        w.close()
        no = relay.Relay(frozenset({"10.9.9.9"}), bport, idle_s=2)
        s2 = await relay.serve("127.0.0.1", 0, no)
        p2 = s2.sockets[0].getsockname()[1]
        r2, _w2 = await asyncio.open_connection("127.0.0.1", p2)
        assert await r2.read(100) == b""
        assert no.denied == 1
        for s in (s1, s2, bridge):
            s.close()
    asyncio.run(go())


def test_byte_cap_cuts_the_connection():
    async def go():
        bridge, bport = await _echo_bridge()
        rl = relay.Relay(frozenset({"127.0.0.1"}), bport, idle_s=2, max_bytes=10)
        s = await relay.serve("127.0.0.1", 0, rl)
        p = s.sockets[0].getsockname()[1]
        r, w = await asyncio.open_connection("127.0.0.1", p)
        await r.readline()
        w.write(b"x" * 50)
        await w.drain()
        data = await r.read(100)
        assert b"x" * 50 not in data
        s.close()
        bridge.close()
    asyncio.run(go())



def test_idle_connection_is_closed_after_idle_timeout():
    """Python 3.9 raises asyncio.TimeoutError (not the builtin) from wait_for; the
    relay must treat it as an idle close, not leak it or hang."""
    async def go():
        async def silent(r, w):
            w.write(b"220 bridge\r\n")
            await w.drain()
            await asyncio.sleep(30)
        bridge = await asyncio.start_server(silent, "127.0.0.1", 0)
        bport = bridge.sockets[0].getsockname()[1]
        rel = relay.Relay(frozenset({"127.0.0.1"}), bport, idle_s=0.3)
        srv = await asyncio.start_server(rel.handle, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        r, w = await asyncio.open_connection("127.0.0.1", port)
        assert (await asyncio.wait_for(r.readline(), 2)).startswith(b"220")
        t0 = asyncio.get_event_loop().time()
        rest = await asyncio.wait_for(r.read(), 3)  # relay closes after ~idle_s
        elapsed = asyncio.get_event_loop().time() - t0
        assert rest == b"" and elapsed < 2.5
        for _ in range(20):
            if rel.active == 0:
                break
            await asyncio.sleep(0.1)
        assert rel.active == 0
        w.close()
        srv.close()
        bridge.close()
    asyncio.run(go())


def test_pipe_swallows_asyncio_timeout_error_explicitly():
    class Slow:
        async def read(self, n):
            raise asyncio.TimeoutError()  # noqa: UP041

    class W:
        def write(self, d):
            pass

        async def drain(self):
            pass

        def close(self):
            self.closed = True

    rel = relay.Relay(frozenset({"127.0.0.1"}), 1, idle_s=1)
    w = W()
    asyncio.run(rel._pipe(Slow(), w, [0]))
    assert w.closed


def test_max_lifetime_closes_a_trickling_client(monkeypatch):
    monkeypatch.setattr(relay, "MAX_LIFE_S", 0.5)

    async def go():
        async def silent(r, w):
            await asyncio.sleep(5)
        bridge = await asyncio.start_server(silent, "127.0.0.1", 0)
        bport = bridge.sockets[0].getsockname()[1]
        rl = relay.Relay(frozenset({"127.0.0.1"}), bport, idle_s=10)
        srv = await relay.serve("127.0.0.1", 0, rl)
        port = srv.sockets[0].getsockname()[1]
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(b"x")
        await w.drain()
        data = await asyncio.wait_for(r.read(10), timeout=3)
        assert data == b""
        assert rl.active == 0
        srv.close()
        bridge.close()

    asyncio.run(go())
