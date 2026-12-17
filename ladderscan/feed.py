"""Public market WebSocket shards and REST resynchronization."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from dataclasses import dataclass

import httpx
import websockets

try:
    from orjson import loads as _loads
except ImportError:  # pragma: no cover
    _loads = json.loads

from .book import BookStore

log = logging.getLogger(__name__)
WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
CLOB = "https://clob.polymarket.com"


@dataclass
class ShardHealth:
    connects: int = 0
    disconnects: int = 0
    messages: int = 0
    last_msg: float = 0.0
    rtt_ms: float | None = None
    rtt_max_ms: float = 0.0
    last_error: str = ""


class Shard:
    def __init__(self, idx: int, store: BookStore, on_change, cfg) -> None:
        self.idx, self.store, self.on_change, self.cfg = idx, store, on_change, cfg
        self.tokens: set[str] = set()
        self.ws = None
        self.h = ShardHealth()
        self._ping_sent = 0.0

    async def add(self, toks: list[str]) -> None:
        self.tokens |= set(toks)
        if self.ws is not None:
            await self._send_ids(toks, "subscribe")

    async def remove(self, toks: list[str]) -> None:
        self.tokens -= set(toks)
        if self.ws is not None:
            await self._send_ids(toks, "unsubscribe")

    async def _send_ids(self, toks: list[str], op: str | None) -> None:
        b = self.cfg.sub_batch
        for i in range(0, len(toks), b):
            chunk = toks[i : i + b]
            if op is None and i == 0:
                frame = {"assets_ids": chunk, "type": "market"}
            else:
                frame = {"assets_ids": chunk, "operation": op or "subscribe"}
            await self.ws.send(json.dumps(frame))

    async def run(self, stop: asyncio.Event) -> None:
        backoff = 1.0
        while not stop.is_set():
            # A rotated-out shard can be reused. Opening a socket with no ids
            # triggers a 1008 close and a perpetual reconnect loop.
            if not self.tokens:
                await asyncio.sleep(0.5)
                continue
            try:
                async with websockets.connect(
                    WS_URL, max_size=None, ping_interval=None, open_timeout=10, close_timeout=2
                ) as ws:
                    self.ws = ws
                    self.h.connects += 1
                    toks = sorted(self.tokens)
                    self.store.mark_unsynced(toks)  # until fresh snapshots arrive
                    await self._send_ids(toks, None)
                    log.info("shard %d connected, %d tokens", self.idx, len(toks))
                    backoff = 1.0
                    pinger = asyncio.create_task(self._pinger(ws))
                    try:
                        await self._read(ws, stop)
                    finally:
                        pinger.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # network errors of every kind -> reconnect
                self.h.last_error = f"{type(e).__name__}: {e}"[:200]
                log.warning("shard %d: %s", self.idx, self.h.last_error)
            finally:
                if self.ws is not None:
                    self.h.disconnects += 1
                self.ws = None
                self.store.mark_unsynced(sorted(self.tokens))
            if stop.is_set():
                break
            delay = backoff * (0.5 + random.random())
            log.info("shard %d reconnecting in %.1fs", self.idx, delay)
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2, 30.0)

    async def _pinger(self, ws) -> None:
        while True:
            await asyncio.sleep(10)
            self._ping_sent = time.perf_counter()
            await ws.send("PING")

    async def _read(self, ws, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=self.cfg.ws_idle_timeout_s)
            except asyncio.TimeoutError:
                raise TimeoutError(f"no message for {self.cfg.ws_idle_timeout_s}s")
            now = time.time()
            self.h.last_msg = now
            self.h.messages += 1
            if raw == "PONG":
                if self._ping_sent:
                    rtt = (time.perf_counter() - self._ping_sent) * 1000
                    self.h.rtt_ms, self.h.rtt_max_ms = rtt, max(self.h.rtt_max_ms, rtt)
                continue
            try:
                msg = _loads(raw)
            except ValueError:
                log.warning("shard %d: non-JSON frame", self.idx)
                continue
            changed: set[str] = set()
            for m in msg if isinstance(msg, list) else [msg]:
                changed |= self.store.handle(m, now)
            if changed:
                self.on_change(changed)


class Feed:
    """Owns the shards and the REST resync loop."""

    def __init__(self, store: BookStore, on_change, cfg) -> None:
        self.store, self.on_change, self.cfg = store, on_change, cfg
        self.shards: list[Shard] = []
        self._tasks: list[asyncio.Task] = []
        self._unsynced_since: dict[str, float] = {}
        self.resync_errors = 0

    async def set_tokens(self, wanted: set[str], stop: asyncio.Event) -> None:
        have = {t for s in self.shards for t in s.tokens}
        gone, new = have - wanted, sorted(wanted - have)
        for s in self.shards:
            g = sorted(s.tokens & gone)
            if g:
                await s.remove(g)
        self.store.untrack(gone)
        self.store.track(new)
        for s in self.shards:  # fill existing shards first
            room = self.cfg.tokens_per_conn - len(s.tokens)
            if room > 0 and new:
                await s.add(new[:room])
                new = new[room:]
        while new:  # then open new shards
            s = Shard(len(self.shards), self.store, self.on_change, self.cfg)
            s.tokens = set(new[: self.cfg.tokens_per_conn])
            new = new[self.cfg.tokens_per_conn :]
            self.shards.append(s)
            self._tasks.append(asyncio.create_task(s.run(stop), name=f"shard-{s.idx}"))
        if gone or wanted - have:
            log.info(
                "tokens: %d tracked (+%d -%d) on %d shards",
                len(wanted),
                len(wanted - have),
                len(gone),
                len(self.shards),
            )

    async def resync_loop(self, stop: asyncio.Event, interval: float = 0.1) -> None:
        async with httpx.AsyncClient(timeout=10, headers={"User-Agent": "ladderscan/observe-only"}) as c:
            while not stop.is_set():
                now = time.time()
                self.store.promote_suspects(now, self.cfg.suspect_grace_s)
                for t in self.store.need_resync:
                    self._unsynced_since.setdefault(t, now)
                for t in list(self._unsynced_since):
                    if t not in self.store.need_resync:
                        del self._unsynced_since[t]
                due = [
                    t
                    for t, since in self._unsynced_since.items()
                    if now - since >= self.cfg.resync_delay_s and self._shard_connected(t)
                ]
                due += [
                    t
                    for t in self.store.need_verify
                    if t not in self._unsynced_since and self._shard_connected(t)
                ]
                pause = interval
                for i in range(0, len(due), 100):
                    batch = due[i : i + 100]
                    try:
                        r = await c.post(f"{CLOB}/books", json=[{"token_id": t} for t in batch])
                        r.raise_for_status()
                        got = time.time()
                        changed = {b["asset_id"] for b in r.json() if self.store.apply_rest(b, got)}
                        for t in changed:
                            self._unsynced_since.pop(t, None)
                        if changed:
                            self.on_change(changed)
                    except Exception as e:
                        self.resync_errors += 1
                        log.warning("REST resync of %d books failed: %s", len(batch), e)
                        if isinstance(e, httpx.HTTPStatusError) and e.response.status_code in (403, 429):
                            retry = e.response.headers.get("Retry-After", "")
                            pause = max(60, int(retry) if retry.isdecimal() else 0)
                            break
                try:
                    await asyncio.wait_for(stop.wait(), timeout=pause)
                except asyncio.TimeoutError:
                    pass

    def _shard_connected(self, token: str) -> bool:
        # resyncing a book whose WS is down is pointless: it would go stale again at once
        return any(token in s.tokens and s.ws is not None for s in self.shards)

    async def close(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
