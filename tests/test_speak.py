# ruff: noqa: F811

import asyncio
import sys
import time

import pytest
from conftest import BASE_URL, FakeSonos, setup_relay
from homeassistant.components.assist_pipeline import (
    async_get_pipelines,
    async_update_pipeline,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component
from test_silence import (  # noqa: F401
    SPEAKER,
    decode,
    fetch,
    hass,
    no_ffmpeg,
    tone_tts_integration,
)

OTHER_SPEAKER = "media_player.kitchen"
THIRD_SPEAKER = "media_player.bedroom"


@pytest.fixture
async def pipeline(hass):
    assert await async_setup_component(hass, "assist_pipeline", {})
    await hass.async_block_till_done()
    [default] = async_get_pipelines(hass)
    await async_update_pipeline(
        hass, default, tts_engine="tone_tts", tts_language="en", tts_voice="mary"
    )
    return async_get_pipelines(hass)[0]


async def speak(hass, entity_id=SPEAKER, message="x" * 5, **data):
    await hass.services.async_call(
        "tts_relay", "speak", {"entity_id": entity_id, "message": message, **data}, blocking=True
    )


async def test_speaks_in_the_voice_of_the_preferred_pipeline(hass, players, pipeline):
    await setup_relay(hass, players)

    await speak(hass)

    [url] = players.urls()
    assert (await fetch(hass, url))[0] == 200
    assert sys.modules["custom_components.tone_tts.tts"].CALLS[-1] == ("en", {"voice": "mary"})
    assert players.played[0]["announce"] is True


async def test_waits_until_the_speech_has_finished(hass, players, pipeline):
    await setup_relay(hass, players)
    started = time.monotonic()
    await speak(hass, message="x" * 10)
    assert time.monotonic() - started == pytest.approx(1.0, abs=0.3)


async def test_targets_speak_at_the_same_time(hass, players, pipeline):
    await setup_relay(hass, players)
    started = time.monotonic()
    await speak(hass, entity_id=[SPEAKER, OTHER_SPEAKER], message="x" * 10)
    assert time.monotonic() - started == pytest.approx(1.0, abs=0.3)
    assert sorted(p["entity_id"] for p in players.played) == [OTHER_SPEAKER, SPEAKER]


async def test_a_pipeline_is_found_by_name_or_id(hass, players, pipeline):
    await setup_relay(hass, players)
    await speak(hass, pipeline=pipeline.name)
    await speak(hass, pipeline=pipeline.id)
    assert len(players.played) == 2


async def test_an_unknown_pipeline_is_an_error(hass, players, pipeline):
    await setup_relay(hass, players)
    with pytest.raises(HomeAssistantError) as error:
        await speak(hass, pipeline="nope")
    assert error.value.translation_key == "pipeline_not_found"
    assert players.played == []


async def test_a_pipeline_without_an_engine_is_an_error(hass, players, pipeline):
    await async_update_pipeline(hass, pipeline, tts_engine="gone")
    await setup_relay(hass, players)
    with pytest.raises(HomeAssistantError) as error:
        await speak(hass)
    assert error.value.translation_key == "no_tts_engine"


async def test_a_sonos_route_speaks_at_its_volume(hass, players, pipeline):
    players.sonos[SPEAKER] = FakeSonos()
    await setup_relay(
        hass,
        players,
        [
            {
                "name": "Living room",
                "satellites": ["assist_satellite.living_room"],
                "target": SPEAKER,
                "volume": 0.35,
            }
        ],
    )
    await speak(hass, volume=0.9)
    assert players.played[0]["extra"] == {"volume": 35}


async def test_a_sonos_without_a_route_speaks_at_the_given_volume(hass, players, pipeline):
    players.sonos[SPEAKER] = FakeSonos()
    await setup_relay(hass, players)
    await speak(hass, volume=0.5)
    assert players.played[0]["extra"] == {"volume": 50}
    await speak(hass)
    assert "extra" not in players.played[1]


async def test_unrouted_players_get_the_volume_for_the_speech_only(hass, players, pipeline):
    hass.states.async_set(SPEAKER, "idle", {"volume_level": 0.2, "supported_features": 4})
    await setup_relay(hass, players)
    await speak(hass, volume=0.6)
    assert players.volumes == [(SPEAKER, 0.6), (SPEAKER, 0.2)]
    assert "extra" not in players.played[0]


async def test_players_without_volume_set_keep_their_volume(hass, players, pipeline):
    hass.states.async_set(SPEAKER, "idle", {"volume_level": 0.2, "supported_features": 0})
    await setup_relay(hass, players)
    await speak(hass, volume=0.6)
    assert players.volumes == []


async def test_a_routed_player_speaks_like_a_reply_without_touching_the_volume(
    hass, players, pipeline
):
    hass.states.async_set(SPEAKER, "idle", {"volume_level": 0.2, "supported_features": 4})
    await setup_relay(
        hass,
        players,
        [
            {
                "name": "Living room",
                "satellites": ["assist_satellite.living_room"],
                "target": SPEAKER,
                "volume": 0.35,
            }
        ],
    )
    await speak(hass, volume=0.6)
    assert players.volumes == []
    assert "extra" not in players.played[0]


async def test_sonos_gets_the_speech_as_wav(hass, players, pipeline):
    players.sonos[SPEAKER] = FakeSonos()
    await setup_relay(hass, players)
    await speak(hass)
    [url] = players.urls()
    assert url.startswith(BASE_URL + "/api/tts_relay/wav/")
    audio = (await fetch(hass, url))[1]
    assert audio[:4] == b"RIFF"
    assert (await decode(audio))[1] > 10000


async def test_a_sonos_and_another_player_share_one_wav(hass, players, pipeline):
    players.sonos[SPEAKER] = FakeSonos()
    await setup_relay(hass, players)
    await speak(hass, entity_id=[SPEAKER, OTHER_SPEAKER])
    urls = {p["entity_id"]: p["media_content_id"] for p in players.played}
    assert urls[SPEAKER].startswith(BASE_URL + "/api/tts_relay/wav/")
    assert urls[OTHER_SPEAKER].startswith(BASE_URL + "/api/tts_proxy/")
    assert urls[OTHER_SPEAKER].endswith(".wav")


async def test_other_players_get_the_speech_as_it_is(hass, players, pipeline):
    await setup_relay(hass, players)
    await speak(hass)
    [url] = players.urls()
    assert url.startswith(BASE_URL + "/api/tts_proxy/")
    assert url.endswith(".mp3")


async def test_one_speech_at_a_time_per_speaker(hass, players, pipeline):
    await setup_relay(hass, players)
    started = time.monotonic()
    await asyncio.gather(speak(hass, message="x" * 5), speak(hass, message="x" * 5))
    assert time.monotonic() - started == pytest.approx(1.0, abs=0.3)


async def test_without_ffmpeg_the_container_tells_how_long(hass, players, pipeline, monkeypatch):
    no_ffmpeg(monkeypatch)
    await setup_relay(hass, players)
    started = time.monotonic()
    await speak(hass, message="x" * 10)
    assert time.monotonic() - started == pytest.approx(0.7, abs=0.2)


async def test_a_failing_player_is_an_error_and_the_others_still_speak(
    hass, players, pipeline, caplog
):
    async def play_media(call):
        if call.data["entity_id"] != THIRD_SPEAKER:
            raise HomeAssistantError(f"no {call.data['entity_id']}")
        players.played.append(dict(call.data))

    hass.services.async_register("media_player", "play_media", play_media)
    await setup_relay(hass, players)
    with pytest.raises(HomeAssistantError):
        await speak(hass, entity_id=[SPEAKER, OTHER_SPEAKER, THIRD_SPEAKER])
    assert [p["entity_id"] for p in players.played] == [THIRD_SPEAKER]
    assert f"Speaking on {SPEAKER} failed" in caplog.text
    assert f"Speaking on {OTHER_SPEAKER} failed" in caplog.text


async def test_a_group_speaks_through_its_members(hass, players, pipeline):
    group = "media_player.downstairs"
    for member in (SPEAKER, OTHER_SPEAKER):
        hass.states.async_set(member, "idle")
    hass.states.async_set(group, "idle", {"entity_id": [SPEAKER, OTHER_SPEAKER]})
    players.sonos[SPEAKER] = FakeSonos()
    await setup_relay(
        hass,
        players,
        [
            {
                "name": "Downstairs",
                "satellites": ["assist_satellite.living_room"],
                "target": group,
                "volume": 0.35,
            }
        ],
    )
    await speak(hass, entity_id=group, volume=0.9)
    assert [(p["entity_id"], p.get("extra")) for p in players.played] == [
        (SPEAKER, {"volume": 35}),
        (OTHER_SPEAKER, None),
    ]


async def test_convert_to_wav_gives_any_player_the_speech_as_wav(hass, players, pipeline):
    await setup_relay(
        hass,
        players,
        [
            {
                "name": "Clips",
                "satellites": ["assist_satellite.living_room"],
                "target": SPEAKER,
                "convert_to_wav": True,
            }
        ],
    )
    await speak(hass)
    [url] = players.urls()
    assert url.startswith(BASE_URL + "/api/tts_relay/wav/")
    assert (await fetch(hass, url))[1][:4] == b"RIFF"
