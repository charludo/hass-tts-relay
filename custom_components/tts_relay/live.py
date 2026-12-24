from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import AsyncGenerator, AsyncIterator, Iterable, Sequence
from contextlib import aclosing
from pathlib import Path

from aiohttp import web
from homeassistant.components import tts
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from . import pcm
from .silence import (
    CONTENT_TYPES,
    SilenceError,
    ffmpeg_ok,
    local_file,
    pcm_copy,
    stream_for_url,
)

_LOGGER = logging.getLogger(__name__)

LIVE_PATH = "/api/tts_relay/live"
DELIVERY_WAIT = 3.0
JOIN_LIMIT = 9.0


class Waiting:
    def __init__(self, target: str, waiting_id: str) -> None:
        loop = asyncio.get_running_loop()
        self.target = target
        self.id = waiting_id
        self.announced_at: float | None = None
        self.fetched_at: float | None = None
        self.clip: str | None = None
        self._announced: asyncio.Future[None] = loop.create_future()
        self._streaming = False
        self._fetched: asyncio.Future[None] = loop.create_future()
        self._over = False
        self._reply: asyncio.Future[AsyncGenerator[bytes] | None] = loop.create_future()
        self._started: asyncio.Future[bool] = loop.create_future()

    @property
    def path(self) -> str:
        return f"{LIVE_PATH}/{self.id}.wav"

    @property
    def over(self) -> bool:
        return self._over

    @property
    def taken(self) -> bool:
        return self._over or self.fetched_at is not None

    def announced(self) -> None:
        self.announced_at = asyncio.get_running_loop().time()
        if not self._announced.done():
            self._announced.set_result(None)

    def fetch(self) -> None:
        self.fetched_at = asyncio.get_running_loop().time()
        if not self._fetched.done():
            self._fetched.set_result(None)

    def end(self) -> None:
        self._over = True
        if not self._reply.done():
            self._reply.set_result(None)
        if not self._started.done():
            self._started.set_result(False)

    async def play(self, reply: AsyncGenerator[bytes]) -> bool:
        if self._over or self._reply.done():
            await reply.aclose()
            return False
        self._reply.set_result(reply)
        await asyncio.wait(
            [self._announced, self._fetched, self._started], return_when=asyncio.FIRST_COMPLETED
        )
        now = asyncio.get_running_loop().time()
        wait = (self.announced_at or now) + DELIVERY_WAIT - now
        await asyncio.wait(
            [self._fetched, self._started],
            timeout=max(0.0, wait),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if not (self._fetched.done() or self._started.done()):
            self.end()
            await reply.aclose()
            return False
        if await self._started:
            return True
        if not self._streaming:
            await reply.aclose()
        return False

    async def chunks(self) -> AsyncGenerator[bytes]:
        loop = asyncio.get_running_loop()
        deadline = (self.fetched_at or loop.time()) + JOIN_LIMIT
        try:
            yield pcm.wav_header()
            await asyncio.wait([self._reply], timeout=max(0.0, deadline - loop.time()))
            reply = self._reply.result() if self._reply.done() else None
            if reply is None:
                return
            self._streaming = True
            async with aclosing(reply):
                try:
                    async with asyncio.timeout_at(deadline):
                        first = await anext(reply, None)
                except TimeoutError:
                    return
                if first is None or self._over:
                    return
                self._started.set_result(True)
                yield first
                async for chunk in reply:
                    if self._over:
                        break
                    yield chunk
        except (SilenceError, pcm.Unsupported) as err:
            _LOGGER.warning("Can't play the reply into the announcement: %s", err)
        finally:
            self.end()


async def _replay(head: Sequence[bytes], rest: AsyncIterator[bytes]) -> AsyncGenerator[bytes]:
    for chunk in head:
        yield chunk
    async for chunk in rest:
        yield chunk


class Live:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._by_target: dict[str, Waiting] = {}
        self._by_id: dict[str, Waiting] = {}
        self._sounds: dict[Path, tuple[int, bytes]] = {}

    def start(self, target: str) -> Waiting:
        self.end(target)
        waiting = Waiting(target, secrets.token_urlsafe(8))
        self._by_target[target] = self._by_id[waiting.id] = waiting
        return waiting

    def waiting(self, target: str) -> Waiting | None:
        waiting = self._by_target.get(target)
        return None if waiting is None or waiting.over else waiting

    def end(self, target: str) -> None:
        if (waiting := self._by_target.get(target)) is not None:
            self.drop(waiting)

    def detach(self, target: str) -> Waiting | None:
        return self._by_target.pop(target, None)

    def drop(self, waiting: Waiting) -> None:
        waiting.end()
        self.forget(waiting)
        if self._by_target.get(waiting.target) is waiting:
            del self._by_target[waiting.target]

    def get(self, waiting_id: str) -> Waiting | None:
        return self._by_id.get(waiting_id)

    def forget(self, waiting: Waiting) -> None:
        self._by_id.pop(waiting.id, None)

    async def audio(self, url: str) -> AsyncGenerator[bytes] | None:
        if (stream := stream_for_url(self.hass, url)) is not None:
            if stream.extension != "wav" and not ffmpeg_ok(self.hass):
                return None
            return self._speech(stream)
        path = await self.hass.async_add_executor_job(local_file, self.hass, url)
        if path is None or not ffmpeg_ok(self.hass):
            return None
        return self._sound(path)

    async def preload(self, urls: Iterable[str]) -> None:
        if not ffmpeg_ok(self.hass):
            return
        for url in urls:
            if (path := await self.hass.async_add_executor_job(local_file, self.hass, url)) is None:
                continue
            try:
                await self._decode_sound(path)
            except (SilenceError, OSError) as err:
                _LOGGER.warning("Can't decode %s ahead of time: %s", path, err)

    async def _sound(self, path: Path) -> AsyncGenerator[bytes]:
        yield await self._decode_sound(path)

    async def _decode_sound(self, path: Path) -> bytes:
        modified = (await self.hass.async_add_executor_job(path.stat)).st_mtime_ns
        if (cached := self._sounds.get(path)) is not None and cached[0] == modified:
            return cached[1]
        decoded = self._decoded(["-i", str(path)], None)
        samples = b"".join([chunk async for chunk in decoded])
        self._sounds[path] = (modified, samples)
        return samples

    async def _speech(self, stream: tts.ResultStream) -> AsyncGenerator[bytes]:
        audio = tts.ResultStream.async_stream_result(stream)
        async with aclosing(audio):
            if stream.extension != "wav":
                async for chunk in self._decoded(["-f", stream.extension, "-i", "pipe:0"], audio):
                    yield chunk
                return
            converter = pcm.Converter()
            head: list[bytes] = []
            async for chunk in audio:
                if not converter.ready:
                    head.append(chunk)
                try:
                    converted = converter.feed(chunk)
                except pcm.Unsupported:
                    rest = _replay(head, audio)
                    async for converted in self._decoded(["-f", "wav", "-i", "pipe:0"], rest):
                        yield converted
                    return
                if converted:
                    yield converted

    async def _decoded(
        self, source: list[str], audio: AsyncIterator[bytes] | None
    ) -> AsyncGenerator[bytes]:
        converter = pcm.Converter(pcm.Format(pcm.RATE, 1))
        async with aclosing(pcm_copy(self.hass, source, audio, pcm.RATE)) as decoded:
            async for chunk in decoded:
                if converted := converter.feed(chunk):
                    yield converted


class LiveView(HomeAssistantView):
    url = LIVE_PATH + "/{name}"
    name = "api:tts_relay:live"
    requires_auth = False

    def __init__(self, live: Live) -> None:
        self.live = live

    def _waiting(self, name: str) -> Waiting:
        if (waiting := self.live.get(name.removesuffix(".wav"))) is None:
            raise web.HTTPNotFound
        return waiting

    async def head(self, request: web.Request, name: str) -> web.StreamResponse:
        self._waiting(name)
        return web.Response(content_type=CONTENT_TYPES["wav"])

    async def get(self, request: web.Request, name: str) -> web.StreamResponse:
        waiting = self._waiting(name)
        if waiting.taken:
            raise web.HTTPConflict
        waiting.fetch()
        response = web.StreamResponse()
        response.content_type = CONTENT_TYPES["wav"]
        try:
            await response.prepare(request)
            async with aclosing(waiting.chunks()) as chunks:
                async for chunk in chunks:
                    await response.write(chunk)
        finally:
            self.live.forget(waiting)
            waiting.end()
        await response.write_eof()
        return response
