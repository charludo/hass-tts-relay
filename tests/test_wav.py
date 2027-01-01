# The fixtures from test_silence are imported, so tests taking them look like redefinitions.
# ruff: noqa: F811

import pytest
from conftest import BASE_URL, FakeSonos, setup_relay
from homeassistant.components import tts
from homeassistant.helpers import issue_registry as ir
from test_relay import satellite_entity
from test_silence import (  # noqa: F401 - hass and tone_tts_integration are fixtures
    SAT,
    SPEAKER,
    decode,
    fetch,
    hass,
    no_ffmpeg,
    read,
    reply,
    start,
    tone_tts_integration,
)

ROUTE = {"name": "Living room", "satellites": [SAT], "target": SPEAKER}


def format_issue(hass):
    return ir.async_get(hass).async_get_issue("tts_relay", f"reply_format_{SAT}")


async def test_sonos_gets_a_flac_reply_as_wav_and_the_satellite_keeps_flac(hass, players):
    players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(hass, players, [ROUTE])
    stream = reply(hass, "flac")
    await start(hass, relay, stream)
    url = players.urls()[-1]  # After the duck clip.
    assert url == f"{BASE_URL}/api/tts_relay/wav/{stream.token}.wav"
    assert format_issue(hass) is None
    audio = (await fetch(hass, url))[1]
    assert audio[:4] == b"RIFF" and audio[8:12] == b"WAVE"
    seconds, loudest = await decode(audio)
    assert loudest > 10000
    assert seconds == pytest.approx(2.0, abs=0.1)
    assert (await read(stream))[:4] == b"fLaC"


@pytest.mark.parametrize("convert", [True, False])
async def test_other_players_get_wav_only_when_the_route_says_so(hass, players, convert):
    relay = await setup_relay(hass, players, [{**ROUTE, "convert_to_wav": convert}])
    stream = reply(hass, "flac")
    await start(hass, relay, stream)
    expected = f"/api/tts_relay/wav/{stream.token}.wav" if convert else stream.url
    assert players.urls() == [BASE_URL + expected]


async def test_without_ffmpeg_sonos_gets_the_flac_and_a_repair_says_why(hass, players, monkeypatch):
    no_ffmpeg(monkeypatch)
    players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(hass, players, [ROUTE])
    stream = reply(hass, "flac")
    await start(hass, relay, stream)
    assert players.urls()[-1] == BASE_URL + stream.url
    assert format_issue(hass) is not None


async def test_the_original_when_the_conversion_fails_after_all(hass, players, monkeypatch):
    relay = await setup_relay(hass, players, [{**ROUTE, "convert_to_wav": True}])
    stream = reply(hass, "flac")
    await start(hass, relay, stream)
    [url] = players.urls()
    no_ffmpeg(monkeypatch)  # E.g. uninstalled since.
    status, audio = await fetch(hass, url)
    assert status == 200
    assert audio[:4] == b"fLaC"


@pytest.mark.parametrize("extension", ["wav", "mp3"])
async def test_formats_every_speaker_plays_stay_as_they_are(hass, players, extension):
    relay = await setup_relay(hass, players, [ROUTE])
    stream = reply(hass, extension)
    await start(hass, relay, stream)
    assert players.urls() == [BASE_URL + stream.url]


async def test_with_silence_the_satellite_is_silent_and_the_speaker_gets_wav(hass, players):
    players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(hass, players, [{**ROUTE, "silence": True}])
    stream = reply(hass, "wav")
    await start(hass, relay, stream)
    url = players.urls()[-1]  # After the duck clip.
    assert url == f"{BASE_URL}/api/tts_relay/wav/{stream.token}.wav"
    assert (await decode((await fetch(hass, url))[1]))[1] > 10000
    assert (await decode(await read(stream)))[1] == 0


async def test_sonos_gets_a_wav_that_streams_when_the_engine_could_not_say_how_long(hass, players):
    players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(hass, players, [ROUTE])
    stream = reply(hass, "wav", "unsized" + "x" * 13)
    assert (await read(stream))[40:44] == bytes(4)
    await start(hass, relay, stream)

    assert players.urls()[-1] == f"{BASE_URL}/api/tts_relay/wav/{stream.token}.wav"
    audio = (await fetch(hass, players.urls()[-1]))[1]
    assert audio[4:8] == audio[40:44] == b"\xff" * 4
    assert audio[8:40] == (await read(stream))[8:40]
    seconds, loudest = await decode(audio)
    assert seconds == pytest.approx(2.0, abs=0.1)
    assert loudest > 10000


@pytest.mark.parametrize("source", ["tts", "url"], ids=["message", "speech URL as media"])
async def test_wav_announcements_reach_sonos_with_a_streaming_header(hass, players, source):
    from homeassistant.components.assist_satellite.entity import AssistSatelliteAnnouncement

    players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(hass, players, [ROUTE])
    stream = reply(hass, "wav", "unsized" + "x" * 3)
    announcement = AssistSatelliteAnnouncement(
        message="unsized" + "x" * 3 if source == "tts" else "",
        media_id=BASE_URL + stream.url,
        original_media_id="media-source://tts/..." if source == "tts" else BASE_URL + stream.url,
        tts_token=stream.token if source == "tts" else None,
        media_id_source=source,
    )
    relay.handle_announcement(SAT, announcement)
    await hass.async_block_till_done(wait_background_tasks=True)

    [url] = players.urls()
    assert url == f"{BASE_URL}/api/tts_relay/wav/{stream.token}.wav"
    audio = (await fetch(hass, url))[1]
    assert audio[4:8] == audio[40:44] == b"\xff" * 4
    assert (await decode(audio))[1] > 10000


def satellite(hass, options=None):
    entity = satellite_entity(hass, SAT)
    entity._attr_tts_options = options
    return entity


@pytest.mark.parametrize("named", [None, {"preferred_format": "flac"}], ids=["no format", "flac"])
async def test_sonos_replies_come_from_home_assistant_as_wav(hass, players, named):
    players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(hass, players, [ROUTE])
    options = satellite(hass, named).tts_options
    assert options == {"preferred_format": "wav"}

    stream = tts.async_create_stream(hass, "tone_tts", "en", options)
    stream.async_set_message("x" * 20)
    await start(hass, relay, stream)
    assert stream.extension == "wav"
    assert players.urls()[-1] == f"{BASE_URL}/api/tts_relay/wav/{stream.token}.wav"
    audio = (await fetch(hass, players.urls()[-1]))[1]
    assert audio[:4] == b"RIFF"
    assert audio == await read(stream)
    assert (await decode(audio))[0] == pytest.approx(2.0, abs=0.1)
    assert format_issue(hass) is None


async def test_a_format_the_satellite_names_gives_way_to_wav_on_sonos(hass, players):
    players.sonos[SPEAKER] = FakeSonos()
    await setup_relay(hass, players, [ROUTE])
    named = {"preferred_format": "flac", "preferred_sample_rate": 48000, "voice": "eve"}
    assert satellite(hass, named).tts_options == {**named, "preferred_format": "wav"}


@pytest.mark.parametrize("sonos", [False, True], ids=["not a Sonos", "satellite without a route"])
async def test_options_stay_as_they_were_without_a_sonos_route(hass, players, sonos):
    routes = [ROUTE]
    if sonos:
        players.sonos["media_player.kitchen"] = FakeSonos()
        routes = [{**routes[0], "satellites": ["assist_satellite.other"]}]
    await setup_relay(hass, players, routes)
    assert satellite(hass).tts_options is None
    named = {"preferred_format": "flac", "voice": "eve"}
    assert satellite(hass, named).tts_options == named
