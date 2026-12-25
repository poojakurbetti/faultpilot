"""A small fault-injecting proxy. It runs in-process and needs no privileges.

Point your app's dependency URL at `listen`; traffic passes through untouched
until a fault is set. HTTP targets are parsed on the request side only, so
faults apply per request even on keep-alive connections; responses are relayed
byte for byte. TCP targets (databases, caches, TLS) get per-connection faults.
"""

from __future__ import annotations

import asyncio
import random
import threading


def _addr(s):
    host, port = str(s).rsplit(":", 1)
    return host.strip("[]"), int(port)


class ProxyHub:
    """Runs every proxy target on one background event loop."""

    def __init__(self, targets: dict):
        self.targets = targets
        self.proxies: dict[str, _Proxy] = {}
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)

    def _call(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(15)

    def start(self):
        self.thread.start()
        try:
            for name, t in self.targets.items():
                p = _Proxy(t)
                self._call(p.start())
                self.proxies[name] = p
        except OSError as e:
            self.stop()
            raise RuntimeError(f"cannot listen on {t['listen']} for target {name}: {e.strerror or e}") from None
        return self

    def set(self, name, fault: dict | None):
        async def go():
            self.proxies[name].set(fault)
        self._call(go())

    def stop(self):
        async def close():
            for p in self.proxies.values():
                p.close()
            await asyncio.sleep(0)
            tasks = [x for x in asyncio.all_tasks() if x is not asyncio.current_task()]
            for x in tasks:
                x.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        if self.thread.is_alive():
            self._call(close())
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(5)


class _Conn:
    def __init__(self, writer):
        self.writer = writer
        self.roll = random.random() * 100


class _Proxy:
    def __init__(self, t):
        self.listen, self.upstream = _addr(t["listen"]), _addr(t["upstream"])
        self.http = t.get("protocol", "http") == "http"
        self.fault = None
        self.clear = None
        self.conns: set[_Conn] = set()
        self.server = None

    async def start(self):
        self.clear = asyncio.Event()
        self.clear.set()
        self.server = await asyncio.start_server(self._serve, *self.listen, limit=1 << 17)

    def close(self):
        self.server.close()
        for c in list(self.conns):
            c.writer.transport.abort()

    def set(self, fault):
        self.fault = fault
        if fault and fault["type"] == "blackhole":
            self.clear.clear()
        else:
            self.clear.set()
        if fault and fault["type"] == "down":
            for c in list(self.conns):
                c.writer.transport.abort()

    async def _delay(self, conn):
        f = self.fault
        if f and f["type"] == "latency":
            roll = random.random() * 100 if self.http else conn.roll
            if roll < f["percent"]:
                j = f["jitter_ms"]
                await asyncio.sleep(max(0, f["latency_ms"] + random.uniform(-j, j)) / 1000)

    async def _serve(self, reader, writer):
        if self.fault and self.fault["type"] == "down":
            writer.transport.abort()
            return
        conn = _Conn(writer)
        self.conns.add(conn)
        up_w = None
        try:
            await self.clear.wait()
            up_r, up_w = await asyncio.open_connection(*self.upstream, limit=1 << 17)
            send = self._http_requests if self.http else self._raw
            pumps = [asyncio.create_task(send(conn, reader, up_w, writer)),
                     asyncio.create_task(self._responses(up_r, writer))]
            done, _ = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
            # A client that half-closes after its request still deserves the answer.
            if pumps[0] in done and not pumps[0].exception() and not pumps[1].done():
                await asyncio.wait([pumps[1]], timeout=60)
            for p in pumps:
                p.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            self.conns.discard(conn)
            for w in (up_w, writer):
                if w:
                    w.close()

    async def _responses(self, up_r, writer):
        while True:
            f = self.fault
            slow = f and f["type"] == "throttle"
            data = await up_r.read(1024 if slow else 65536)
            await self.clear.wait()
            if not data:
                return
            if slow:
                await asyncio.sleep(len(data) * 8 / (f["kbps"] * 1000))
            writer.write(data)
            await writer.drain()

    async def _raw(self, conn, reader, up_w, _client=None):
        while data := await reader.read(65536):
            await self.clear.wait()
            await self._delay(conn)
            up_w.write(data)
            await up_w.drain()
        if up_w.can_write_eof():
            up_w.write_eof()

    async def _http_requests(self, conn, reader, up_w, client):
        while True:
            try:
                head = await reader.readuntil(b"\r\n\r\n")
            except asyncio.IncompleteReadError as e:
                if e.partial:
                    up_w.write(e.partial)
                if up_w.can_write_eof():
                    up_w.write_eof()
                return
            except asyncio.LimitOverrunError:
                return await self._raw(conn, reader, up_w)
            headers = {}
            for line in head.split(b"\r\n")[1:]:
                k, sep, v = line.partition(b":")
                if sep:
                    headers[k.strip().lower()] = v.strip().lower()
            await self.clear.wait()
            f = self.fault
            if f and f["type"] == "error" and random.random() * 100 < f["percent"]:
                if b"expect" not in headers:
                    async for _ in _body(reader, headers):
                        pass
                body = b"injected by faultpilot\n"
                client.write(b"HTTP/1.1 %d Injected Fault\r\nContent-Type: text/plain\r\nX-Faultpilot: error\r\n"
                             b"Content-Length: %d\r\nConnection: close\r\n\r\n" % (f["status"], len(body)))
                if not head.startswith(b"HEAD "):
                    client.write(body)
                await client.drain()
                up_w.close()  # ends this connection; the client was told to close
                return
            await self._delay(conn)
            up_w.write(head)
            if b"upgrade" in headers or head.startswith((b"CONNECT ", b"PRI ")):
                return await self._raw(conn, reader, up_w)
            async for chunk in _body(reader, headers):
                up_w.write(chunk)
                await up_w.drain()
            await up_w.drain()


async def _body(reader, headers):
    """Yield the request body exactly as framed on the wire."""
    if b"chunked" in headers.get(b"transfer-encoding", b""):
        while True:
            line = await reader.readuntil(b"\r\n")
            yield line
            size = int(line.split(b";")[0], 16)
            if size == 0:
                while (trailer := await reader.readuntil(b"\r\n")) != b"\r\n":
                    yield trailer
                yield trailer
                return
            yield await reader.readexactly(size + 2)
    left = int(headers.get(b"content-length", b"0"))
    while left:
        data = await reader.read(min(left, 65536))
        if not data:
            raise asyncio.IncompleteReadError(b"", left)
        left -= len(data)
        yield data
