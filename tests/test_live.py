# ruff: noqa: F811

import asyncio
import logging
import os
import struct
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import aiohttp
import pytest
from conftest import BASE_URL, FakeSonos, setup_relay
from homeassistant.components import tts
from homeassistant.components.assist_pipeline import PipelineEvent, PipelineEventType
from test_silence import (  # noqa: F401
    SAT,
    SPEAKER,
    hass,
    no_ffmpeg,
    reply,
    tone,
    tone_tts_integration,
)

from custom_components.tts_relay import live

SAT_2 = "assist_satellite.kitchen"
ROUTE = {"name": "Living room", "satellites": [SAT], "target": SPEAKER}
LIVE = BASE_URL + "/api/tts_relay/live/"
HEADER = 44
DUCK = BASE_URL + "/tts_relay/duck.mp3"


def send(relay, *events: PipelineEvent, satellite: str = SAT) -> None:
    for event in events:
        relay.handle_event(satellite, event)


def run_start(stream=None) -> PipelineEvent:
    output = {"url": stream.url, "token": stream.token, "stream_response": False} if stream else {}
    return PipelineEvent(PipelineEventType.RUN_START, {"tts_output": output})


def tts_end(stream) -> PipelineEvent:
    output = {"url": stream.url, "token": stream.token}
    return PipelineEvent(PipelineEventType.TTS_END, {"tts_output": output})


STT_END = PipelineEvent(PipelineEventType.STT_END)
VAD_END = PipelineEvent(PipelineEventType.STT_VAD_END)
RUN_END = PipelineEvent(PipelineEventType.RUN_END)


def local(hass, url: str) -> str:
    return f"http://127.0.0.1:{hass.data['test_port']}" + url.removeprefix(BASE_URL)


@asynccontextmanager
async def fetch(hass, url: str):
    if not hass.is_running:
        await hass.async_start()
    async with (
        aiohttp.ClientSession() as session,
        session.get(local(hass, url)) as response,
    ):
        assert response.status == 200
        yield response


async def status(hass, url: str, method: str = "HEAD") -> int:
    if not hass.is_running:
        await hass.async_start()
    async with (
        aiohttp.ClientSession() as session,
        session.request(method, local(hass, url)) as response,
    ):
        return response.status


async def waiting_url(hass, players) -> str:
    await hass.async_block_till_done(wait_background_tasks=True)
    url = players.urls()[-1]
    assert url.startswith(LIVE) and url.endswith(".wav")
    return url


async def started(hass, players, relay, *, stream=None) -> tuple[FakeSonos, str]:
    sonos = players.sonos[SPEAKER] = FakeSonos()
    send(relay, run_start(stream), STT_END)
    return sonos, await waiting_url(hass, players)


def samples(body: bytes) -> list[int]:
    return list(struct.unpack(f"<{len(body) // 2}h", body))


def assert_loud_stereo(body: bytes, seconds: float) -> None:
    heard = samples(body)
    assert len(heard) == pytest.approx(seconds * 48000 * 2, abs=2 * 48000 * 0.1)
    assert heard[0::2] == heard[1::2]
    assert max(heard) > 10000


def clip_states(sonos: FakeSonos) -> list[str]:
    return [clip.state for clip in sonos.websocket.clips.values()]


async def test_the_end_of_speech_queues_a_waiting_announcement_behind_the_duck_clip(hass, players):
    relay = await setup_relay(hass, players, [ROUTE])
    sonos, url = await started(hass, players, relay)
    send(relay, VAD_END)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert players.urls() == [DUCK, url]
    assert clip_states(sonos) == ["active", "inactive"]
    assert sonos.websocket.cancelled == []
    assert players.volumes == []


async def test_without_the_option_or_on_another_player_nothing_waits(hass, players):
    relay = await setup_relay(
        hass,
        players,
        [
            {**ROUTE, "live_duck": False},
            {**ROUTE, "name": "Kitchen", "satellites": [SAT_2], "target": "media_player.kitchen"},
        ],
    )
    players.sonos[SPEAKER] = FakeSonos()
    send(relay, run_start(), VAD_END)
    send(relay, run_start(), STT_END, satellite=SAT_2)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert players.urls() == [DUCK]
    assert len(players.sonos[SPEAKER].websocket.cancelled) == 1


async def test_the_announcement_sends_its_header_at_once_and_then_nothing(hass, players):
    relay = await setup_relay(hass, players, [ROUTE])
    _, url = await started(hass, players, relay)

    async with fetch(hass, url) as response:
        header = await asyncio.wait_for(response.content.readexactly(HEADER), timeout=2)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(response.content.read(1), timeout=0.3)
    assert header[:4] == b"RIFF" and header[8:12] == b"WAVE"
    assert struct.unpack("<HHI", header[20:28]) == (1, 2, 48000)
    assert struct.unpack("<H", header[34:36]) == (16,)
    assert header[4:8] == header[40:44] == b"\xff\xff\xff\xff"


async def test_a_wav_reply_joins_as_48_khz_stereo(hass, players):
    relay = await setup_relay(hass, players, [ROUTE])
    stream = reply(hass, "wav")
    sonos, url = await started(hass, players, relay, stream=stream)

    async with fetch(hass, url) as response:
        await response.content.readexactly(HEADER)
        send(relay, tts_end(stream))
        body = await asyncio.wait_for(response.content.read(), timeout=5)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert_loud_stereo(body, 2)
    assert players.urls() == [DUCK, url]
    assert sonos.websocket.cancelled == []


async def test_a_reply_that_comes_before_the_speaker_fetches_is_sent_at_the_fetch(hass, players):
    relay = await setup_relay(hass, players, [ROUTE])
    stream = reply(hass, "wav")
    _, url = await started(hass, players, relay, stream=stream)
    send(relay, tts_end(stream))
    await asyncio.sleep(0.3)

    async with fetch(hass, url) as response:
        body = await asyncio.wait_for(response.content.read(), timeout=5)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert_loud_stereo(body[HEADER:], 2)
    assert players.urls() == [DUCK, url]
    assert SPEAKER not in relay._ducks


async def test_a_reply_after_the_time_limit_plays_the_usual_way(hass, players, monkeypatch):
    monkeypatch.setattr("custom_components.tts_relay.live.JOIN_LIMIT", 0.4)
    relay = await setup_relay(hass, players, [ROUTE])
    stream = reply(hass, "wav")
    sonos, url = await started(hass, players, relay, stream=stream)
    duck_clip, _ = sonos.websocket.clips

    async with fetch(hass, url) as response:
        body = await asyncio.wait_for(response.content.read(), timeout=5)
    assert len(body) == HEADER

    send(relay, tts_end(stream))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert sonos.websocket.cancelled == [duck_clip]
    assert sonos.websocket.rejected == []
    assert players.urls()[-1] == f"{BASE_URL}/api/tts_relay/wav/{stream.token}.wav"


async def test_a_speaker_that_never_fetches_leads_to_the_usual_way(hass, players, monkeypatch):
    monkeypatch.setattr("custom_components.tts_relay.live.DELIVERY_WAIT", 0.4)
    relay = await setup_relay(hass, players, [ROUTE])
    stream = reply(hass, "wav")
    sonos, url = await started(hass, players, relay, stream=stream)
    duck_clip, waiting_clip = sonos.websocket.clips

    send(relay, tts_end(stream))
    await hass.async_block_till_done(wait_background_tasks=True)

    assert sonos.websocket.cancelled == [waiting_clip, duck_clip]
    assert sonos.websocket.rejected == []
    assert players.urls()[-1] == f"{BASE_URL}/api/tts_relay/wav/{stream.token}.wav"
    assert await status(hass, url, "GET") == 404


async def test_a_run_without_a_reply_cancels_both_clips_and_ends_the_announcement(hass, players):
    relay = await setup_relay(hass, players, [ROUTE])
    sonos, url = await started(hass, players, relay)
    duck_clip, waiting_clip = sonos.websocket.clips

    async with fetch(hass, url) as response:
        await response.content.readexactly(HEADER)
        send(relay, PipelineEvent(PipelineEventType.ERROR, {"code": "stt-no-text-recognized"}))
        assert await asyncio.wait_for(response.content.read(), timeout=5) == b""
    await hass.async_block_till_done(wait_background_tasks=True)
    assert sonos.websocket.cancelled == [waiting_clip, duck_clip]
    assert sonos.websocket.rejected == []


async def test_a_reply_a_rule_plays_nothing_for_cancels_both_clips_and_ends_the_announcement(
    hass, players
):
    relay = await setup_relay(hass, players, [ROUTE])
    sonos, url = await started(hass, players, relay)
    duck_clip, waiting_clip = sonos.websocket.clips
    relay._play_reply(relay.routes["living_room"], SAT, None)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert sonos.websocket.cancelled == [waiting_clip, duck_clip]
    assert sonos.websocket.rejected == []
    assert await status(hass, url) == 404


async def test_a_second_fetch_is_refused(hass, players):
    relay = await setup_relay(hass, players, [ROUTE])
    _, url = await started(hass, players, relay)

    async with fetch(hass, url) as response:
        await response.content.readexactly(HEADER)
        assert await status(hass, url, "GET") == 409
        send(relay, RUN_END)
        await asyncio.sleep(0)
    assert await status(hass, url) == 404


async def test_a_speaker_that_left_early_leads_to_the_usual_way_and_logs_no_error(
    hass, players, caplog
):
    relay = await setup_relay(hass, players, [ROUTE])
    stream = reply(hass, "wav")
    sonos, url = await started(hass, players, relay, stream=stream)
    duck_clip, _ = sonos.websocket.clips

    async with fetch(hass, url) as response:
        await response.content.readexactly(HEADER)
    await asyncio.sleep(0.3)
    send(relay, tts_end(stream))
    await hass.async_block_till_done(wait_background_tasks=True)

    assert sonos.websocket.cancelled == [duck_clip]
    assert sonos.websocket.rejected == []
    assert players.urls()[-1] == f"{BASE_URL}/api/tts_relay/wav/{stream.token}.wav"
    ours = [r for r in caplog.records if r.name.startswith("custom_components.tts_relay")]
    assert [r for r in ours if r.levelno >= logging.WARNING] == []


async def test_stop_ends_the_waiting_announcement(hass, players):
    relay = await setup_relay(hass, players, [ROUTE])
    sonos, url = await started(hass, players, relay)
    duck_clip, waiting_clip = sonos.websocket.clips

    async with fetch(hass, url) as response:
        await response.content.readexactly(HEADER)
        await relay.stop([SPEAKER])
        assert await asyncio.wait_for(response.content.read(), timeout=5) == b""
    assert sonos.websocket.cancelled == [waiting_clip, duck_clip]
    assert sonos.websocket.rejected == []
    assert players.stopped == [[SPEAKER]]


async def test_another_listening_satellite_gets_the_usual_way(hass, players):
    relay = await setup_relay(hass, players, [{**ROUTE, "satellites": [SAT, SAT_2]}])
    stream = reply(hass, "wav")
    players.sonos[SPEAKER] = FakeSonos()
    send(relay, run_start(stream))
    send(relay, run_start(), satellite=SAT_2)
    send(relay, STT_END, tts_end(stream))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert f"{BASE_URL}/api/tts_relay/wav/{stream.token}.wav" in players.urls()


async def test_a_new_run_ends_the_previous_waiting_announcement(hass, players):
    relay = await setup_relay(hass, players, [ROUTE])
    sonos, first = await started(hass, players, relay)
    duck_clip, waiting_clip = sonos.websocket.clips
    async with fetch(hass, first) as response:
        await response.content.readexactly(HEADER)
        send(relay, run_start())
        assert await asyncio.wait_for(response.content.read(), timeout=5) == b""
    await hass.async_block_till_done(wait_background_tasks=True)
    assert sonos.websocket.cancelled == [waiting_clip, duck_clip]
    assert sonos.websocket.rejected == []


async def test_a_reply_that_needs_a_decoder_goes_through_ffmpeg(hass, players):
    relay = await setup_relay(hass, players, [ROUTE])
    stream = reply(hass, "mp3")
    _, url = await started(hass, players, relay, stream=stream)

    async with fetch(hass, url) as response:
        await response.content.readexactly(HEADER)
        send(relay, tts_end(stream))
        body = await asyncio.wait_for(response.content.read(), timeout=5)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert_loud_stereo(body, 2)
    assert players.urls() == [DUCK, url]
    assert ffmpeg_children() == []


def count_decodes(monkeypatch) -> list[list[str]]:
    decodes: list[list[str]] = []
    real = live.pcm_copy

    def counting(hass, source, audio, rate):
        decodes.append(source)
        return real(hass, source, audio, rate)

    monkeypatch.setattr(live, "pcm_copy", counting)
    return decodes


async def play_sound(hass, players, relay) -> bytes:
    send(relay, run_start(), STT_END)
    url = await waiting_url(hass, players)
    async with fetch(hass, url) as response:
        await response.content.readexactly(HEADER)
        relay._play_reply(relay.routes["living_room"], SAT, BASE_URL + "/local/ack.wav")
        return await asyncio.wait_for(response.content.read(), timeout=5)


async def test_a_sound_file_is_decoded_once_and_again_after_it_changed(hass, players, monkeypatch):
    www = Path(hass.config.path("www"))
    www.mkdir()
    (www / "ack.wav").write_bytes(tone(0.5, 44100))
    decodes = count_decodes(monkeypatch)
    players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(hass, players, [ROUTE])

    assert_loud_stereo(await play_sound(hass, players, relay), 0.5)
    assert_loud_stereo(await play_sound(hass, players, relay), 0.5)
    assert len(decodes) == 1

    (www / "ack.wav").write_bytes(tone(1, 44100))
    os.utime(www / "ack.wav", ns=(0, 10**18))
    assert_loud_stereo(await play_sound(hass, players, relay), 1)
    assert len(decodes) == 2


async def test_the_configured_sounds_are_decoded_at_setup(hass, players, monkeypatch):
    www = Path(hass.config.path("www"))
    www.mkdir()
    (www / "ack.wav").write_bytes(tone(0.5, 44100))
    decodes = count_decodes(monkeypatch)
    players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(hass, players, [ROUTE], sounds={"ack": "/local/ack.wav"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(decodes) == 1

    assert_loud_stereo(await play_sound(hass, players, relay), 0.5)
    assert len(decodes) == 1


async def test_without_ffmpeg_only_what_needs_it_plays_the_usual_way(hass, players, monkeypatch):
    no_ffmpeg(monkeypatch)
    relay = await setup_relay(hass, players, [ROUTE])
    wav, mp3 = reply(hass, "wav"), reply(hass, "mp3")
    sonos, url = await started(hass, players, relay, stream=wav)

    async with fetch(hass, url) as response:
        await response.content.readexactly(HEADER)
        send(relay, tts_end(wav))
        body = await asyncio.wait_for(response.content.read(), timeout=5)
    assert_loud_stereo(body, 2)

    send(relay, run_start(mp3), STT_END, tts_end(mp3))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert players.urls()[-1] == BASE_URL + mp3.url


async def test_a_wav_at_a_rate_that_does_not_divide_48_khz_goes_through_ffmpeg(
    hass, players, monkeypatch
):
    async def odd_rate(self):
        data = tone(0.5, 44100)
        for i in range(0, len(data), 1000):
            yield data[i : i + 1000]

    monkeypatch.setattr(tts.ResultStream, "async_stream_result", odd_rate)
    relay = await setup_relay(hass, players, [ROUTE])
    stream = reply(hass, "wav")
    _, url = await started(hass, players, relay, stream=stream)

    async with fetch(hass, url) as response:
        await response.content.readexactly(HEADER)
        send(relay, tts_end(stream))
        body = await asyncio.wait_for(response.content.read(), timeout=5)
    assert_loud_stereo(body, 0.5)
    assert ffmpeg_children() == []


def ffmpeg_children() -> list[str]:
    found = []
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            comm, rest = stat.read_text().rsplit(") ", 1)
        except OSError:
            continue
        if rest.split()[1] == str(os.getpid()) and "ffmpeg" in comm:
            found.append(comm)
    return found


async def test_a_new_run_during_the_join_drops_the_stale_reply_and_keeps_its_duck(hass, players):
    relay = await setup_relay(hass, players, [ROUTE])
    stream = reply(hass, "wav")
    _, url = await started(hass, players, relay, stream=stream)
    send(relay, tts_end(stream))
    await asyncio.sleep(0.1)

    send(relay, run_start())
    await hass.async_block_till_done(wait_background_tasks=True)

    assert f"{BASE_URL}/api/tts_relay/wav/{stream.token}.wav" not in players.urls()
    assert players.urls()[-1] == DUCK
    assert SPEAKER in relay._ducks
    assert await status(hass, url) == 404


async def test_stop_during_the_join_drops_the_stale_reply(hass, players):
    relay = await setup_relay(hass, players, [ROUTE])
    stream = reply(hass, "wav")
    await started(hass, players, relay, stream=stream)
    send(relay, tts_end(stream))
    await asyncio.sleep(0.1)

    await relay.stop([SPEAKER])
    await hass.async_block_till_done(wait_background_tasks=True)
    assert f"{BASE_URL}/api/tts_relay/wav/{stream.token}.wav" not in players.urls()


async def test_a_fetch_that_fails_before_the_response_starts_leads_to_the_usual_way(
    hass, players, monkeypatch
):
    async def refuse(self, request):
        raise ConnectionResetError

    relay = await setup_relay(hass, players, [ROUTE])
    stream = reply(hass, "wav")
    _, url = await started(hass, players, relay, stream=stream)
    send(relay, tts_end(stream))
    monkeypatch.setattr("custom_components.tts_relay.live.web.StreamResponse.prepare", refuse)
    async with aiohttp.ClientSession() as session:
        await hass.async_start()
        with suppress(aiohttp.ClientError):
            await session.get(local(hass, url))
    async with asyncio.timeout(5):
        await hass.async_block_till_done(wait_background_tasks=True)
    assert players.urls()[-1] == f"{BASE_URL}/api/tts_relay/wav/{stream.token}.wav"


async def test_the_duck_clip_is_cancelled_when_the_waiting_announcement_fails(hass, players):
    relay = await setup_relay(hass, players, [ROUTE])
    sonos = players.sonos[SPEAKER] = FakeSonos()
    send(relay, run_start())
    await hass.async_block_till_done(wait_background_tasks=True)
    clip = sonos.last_announce_id
    sonos.websocket.fail_next = True
    send(relay, STT_END)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert sonos.websocket.cancelled == []

    send(relay, RUN_END)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert sonos.websocket.cancelled == [clip]


async def test_no_waiting_announcement_while_another_satellite_still_ducks(hass, players):
    relay = await setup_relay(hass, players, [{**ROUTE, "satellites": [SAT, SAT_2]}])
    sonos = players.sonos[SPEAKER] = FakeSonos()
    send(relay, run_start())
    send(relay, run_start(), satellite=SAT_2)
    send(relay, STT_END)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert players.urls() == [DUCK]
    assert sonos.websocket.cancelled == []


async def test_a_new_run_during_a_clear_keeps_its_own_waiting_announcement(hass, players):
    relay = await setup_relay(hass, players, [ROUTE])
    sonos, first = await started(hass, players, relay)
    sonos.websocket.answers.clear()
    relay._play_reply(relay.routes["living_room"], SAT, None)
    await asyncio.sleep(0.1)
    assert await status(hass, first) == 200

    send(relay, run_start(), STT_END)
    await asyncio.sleep(0.1)
    sonos.websocket.answers.set()
    await hass.async_block_till_done(wait_background_tasks=True)

    waiting = relay.live.waiting(SPEAKER)
    assert waiting is not None
    assert await status(hass, first) == 404
    assert await status(hass, f"{BASE_URL}{waiting.path}") == 200
    mine = list(sonos.websocket.clips)[-1]
    assert mine not in sonos.websocket.cancelled + sonos.websocket.rejected


async def test_every_sonos_of_the_route_gets_the_reply_in_its_own_announcement(hass, players):
    second = "media_player.kitchen"
    relay = await setup_relay(hass, players, [{**ROUTE, "target": [SPEAKER, second]}])
    players.sonos[second] = FakeSonos()
    stream = reply(hass, "wav")
    sonos, _ = await started(hass, players, relay, stream=stream)
    urls = players.urls()
    assert [url.startswith(LIVE) for url in urls] == [False, False, True, True]
    assert [p["entity_id"] for p in players.played] == [SPEAKER, second, SPEAKER, second]

    async with fetch(hass, urls[2]) as first, fetch(hass, urls[3]) as other:
        await first.content.readexactly(HEADER)
        await other.content.readexactly(HEADER)
        send(relay, tts_end(stream))
        bodies = await asyncio.gather(
            asyncio.wait_for(first.content.read(), timeout=5),
            asyncio.wait_for(other.content.read(), timeout=5),
        )
    await hass.async_block_till_done(wait_background_tasks=True)

    for body in bodies:
        assert_loud_stereo(body, 2)
    assert players.urls() == urls
    assert sonos.websocket.cancelled == players.sonos[second].websocket.cancelled == []
