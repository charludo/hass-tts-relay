import asyncio

import aiohttp
import pytest
from conftest import BASE_URL, FakeSonos, setup_relay
from homeassistant.components.assist_pipeline import PipelineEvent, PipelineEventType
from homeassistant.data_entry_flow import FlowResultType

SAT = "assist_satellite.living_room"
OTHER_SAT = "assist_satellite.kitchen"
SPEAKER = "media_player.living_room"
TTS = "/api/tts_proxy/abc.mp3"


def ev(type_, data=None):
    return PipelineEvent(type_, data)


def intent_end(response: dict) -> PipelineEvent:
    return ev(PipelineEventType.INTENT_END, {"intent_output": {"response": response}})


def tts_end(url: str | None = TTS) -> PipelineEvent:
    return ev(PipelineEventType.TTS_END, {"tts_output": {"url": url} if url else None})


async def run(hass, relay, *events, satellite=SAT):
    for event in events:
        relay.handle_event(satellite, event)
        await hass.async_block_till_done(wait_background_tasks=True)


async def test_relays_tts_as_absolute_announcement(hass, players):
    relay = await setup_relay(
        hass, players, [{"name": "Living room", "satellites": [SAT], "target": SPEAKER}]
    )
    await run(
        hass,
        relay,
        ev(PipelineEventType.RUN_START),
        ev(PipelineEventType.STT_VAD_END),
        intent_end({"speech": {"plain": {"speech": "Done"}}}),
        tts_end(),
        ev(PipelineEventType.RUN_END),
    )
    assert players.played == [
        {
            "entity_id": SPEAKER,
            "announce": True,
            "media_content_id": BASE_URL + TTS,
            "media_content_type": "music",
        }
    ]


async def test_ignores_unrouted_satellites(hass, players):
    relay = await setup_relay(
        hass, players, [{"name": "Living room", "satellites": [SAT], "target": SPEAKER}]
    )
    await run(hass, relay, ev(PipelineEventType.RUN_START), tts_end(), satellite=OTHER_SAT)
    assert players.played == []


async def test_sonos_ducks_while_listening(hass, players):
    sonos = players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(
        hass,
        players,
        [
            {
                "name": "Living room",
                "satellites": [SAT],
                "target": SPEAKER,
                "volume": 0.35,
                "live_duck": False,
            }
        ],
    )

    await run(hass, relay, ev(PipelineEventType.RUN_START))
    assert players.urls() == [BASE_URL + "/tts_relay/duck.mp3"]
    assert players.played[0]["extra"] == {"volume": 35}
    duck_clip = sonos.last_announce_id

    await run(hass, relay, ev(PipelineEventType.STT_VAD_END))
    assert sonos.websocket.cancelled == [duck_clip]

    await run(hass, relay, intent_end({}), tts_end(), ev(PipelineEventType.RUN_END))
    assert players.urls()[1:] == [BASE_URL + TTS]
    assert sonos.websocket.cancelled == [duck_clip]


async def test_duck_cancelled_before_reply_without_vad_end(hass, players):
    sonos = players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(
        hass, players, [{"name": "Living room", "satellites": [SAT], "target": SPEAKER}]
    )
    await run(hass, relay, ev(PipelineEventType.RUN_START))
    duck_clip = sonos.last_announce_id
    await run(hass, relay, tts_end())
    assert sonos.websocket.cancelled == [duck_clip]
    assert players.urls()[-1] == BASE_URL + TTS


async def test_aborted_run_cancels_duck(hass, players):
    sonos = players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(
        hass, players, [{"name": "Living room", "satellites": [SAT], "target": SPEAKER}]
    )
    await run(
        hass,
        relay,
        ev(PipelineEventType.RUN_START),
        ev(PipelineEventType.ERROR, {"code": "stt-no-text-recognized"}),
    )
    assert sonos.websocket.cancelled == [sonos.last_announce_id]


async def test_duck_can_be_turned_off(hass, players):
    players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(
        hass,
        players,
        [{"name": "Living room", "satellites": [SAT], "target": SPEAKER, "duck": False}],
    )
    await run(hass, relay, ev(PipelineEventType.RUN_START), tts_end())
    assert players.urls() == [BASE_URL + TTS]

    del players.sonos[SPEAKER]
    playing(hass)
    await run(hass, relay, ev(PipelineEventType.RUN_START), tts_end())
    assert players.volumes == []


def playing(hass, volume=0.5, state="playing", features=4):
    hass.states.async_set(SPEAKER, state, {"volume_level": volume, "supported_features": features})


async def test_other_players_duck_by_volume(hass, players):
    playing(hass)
    relay = await setup_relay(
        hass, players, [{"name": "Living room", "satellites": [SAT], "target": SPEAKER}]
    )
    await run(hass, relay, ev(PipelineEventType.RUN_START))
    assert players.volumes == [(SPEAKER, 0.15)]
    assert players.played == []

    await run(hass, relay, ev(PipelineEventType.STT_VAD_END))
    assert players.volumes == [(SPEAKER, 0.15), (SPEAKER, 0.5)]

    await run(hass, relay, tts_end(), ev(PipelineEventType.RUN_END))
    assert len(players.volumes) == 2
    assert players.urls() == [BASE_URL + TTS]


async def test_volume_restored_before_the_intent_without_vad_end(hass, players):
    # STT engines that find the end of speech themselves skip vad-end.
    playing(hass)
    sonos = players.sonos["media_player.sonos"] = FakeSonos()
    relay = await setup_relay(
        hass,
        players,
        [
            {"name": "Living room", "satellites": [SAT], "target": SPEAKER},
            {
                "name": "Kitchen",
                "satellites": [OTHER_SAT],
                "target": "media_player.sonos",
                "live_duck": False,
            },
        ],
    )
    for satellite in (SAT, OTHER_SAT):
        await run(hass, relay, ev(PipelineEventType.RUN_START), satellite=satellite)
    stt_end = ev(PipelineEventType.STT_END, {"stt_output": {"text": "Quieter"}})
    for satellite in (SAT, OTHER_SAT):
        await run(hass, relay, stt_end, satellite=satellite)
    assert players.volumes == [(SPEAKER, 0.15), (SPEAKER, 0.5)]
    assert sonos.websocket.cancelled == [sonos.last_announce_id]

    # vad-end already restored it, so stt-end has nothing left to do.
    await run(
        hass, relay, ev(PipelineEventType.RUN_START), ev(PipelineEventType.STT_VAD_END), stt_end
    )
    assert players.volumes[2:] == [(SPEAKER, 0.15), (SPEAKER, 0.5)]


async def test_volume_restored_before_the_reply(hass, players):
    playing(hass)
    relay = await setup_relay(
        hass, players, [{"name": "Living room", "satellites": [SAT], "target": SPEAKER}]
    )
    await run(hass, relay, ev(PipelineEventType.RUN_START), tts_end())
    assert players.volumes == [(SPEAKER, 0.15), (SPEAKER, 0.5)]


async def test_no_volume_duck_when_idle_or_unsupported(hass, players):
    relay = await setup_relay(
        hass, players, [{"name": "Living room", "satellites": [SAT], "target": SPEAKER}]
    )
    for kwargs in ({"state": "idle"}, {"features": 0}):
        playing(hass, **kwargs)
        await run(hass, relay, ev(PipelineEventType.RUN_START), ev(PipelineEventType.RUN_END))
    assert players.volumes == []


async def test_wraps_the_satellite_entity(hass, players):
    from homeassistant.components.assist_satellite.entity import AssistSatelliteEntity

    await setup_relay(
        hass, players, [{"name": "Living room", "satellites": [SAT], "target": SPEAKER}]
    )

    class Satellite(AssistSatelliteEntity):
        def on_pipeline_event(self, event):
            self.events.append(event.type)

        def async_get_configuration(self):
            raise NotImplementedError

        async def async_set_configuration(self, config):
            raise NotImplementedError

    satellite = Satellite()
    satellite.hass = hass
    satellite.entity_id = SAT
    satellite.events = []
    satellite._internal_on_pipeline_event(tts_end())
    await hass.async_block_till_done(wait_background_tasks=True)

    assert satellite.events == [PipelineEventType.TTS_END]
    assert players.urls() == [BASE_URL + TTS]


async def test_stop(hass, players):
    sonos = players.sonos[SPEAKER] = FakeSonos()
    sonos.last_announce_id = "clip-playing"
    await setup_relay(hass, players)
    await hass.services.async_call(
        "tts_relay", "stop", {"entity_id": [SPEAKER, "media_player.other"]}, blocking=True
    )
    assert players.stopped == [[SPEAKER, "media_player.other"]]
    assert sonos.websocket.cancelled == ["clip-playing"]


async def test_stop_cancels_the_duck_clip_and_the_one_playing_last(hass, players):
    sonos = players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(
        hass, players, [{"name": "Living room", "satellites": [SAT], "target": SPEAKER}]
    )
    await run(hass, relay, ev(PipelineEventType.RUN_START))
    duck_clip = sonos.last_announce_id
    sonos.last_announce_id = "clip-playing"
    await hass.services.async_call("tts_relay", "stop", {"entity_id": [SPEAKER]}, blocking=True)
    assert sonos.websocket.cancelled == ["clip-playing", duck_clip]


async def test_stop_announcements_only_keeps_the_music_playing(hass, players):
    sonos = players.sonos[SPEAKER] = FakeSonos()
    sonos.last_announce_id = "clip-playing"
    await setup_relay(hass, players)
    await hass.services.async_call(
        "tts_relay", "stop", {"entity_id": [SPEAKER], "announcements_only": True}, blocking=True
    )
    assert players.stopped == []
    assert sonos.websocket.cancelled == ["clip-playing"]


async def test_stop_announcements_only_restores_a_ducked_volume(hass, players):
    playing(hass)
    relay = await setup_relay(
        hass, players, [{"name": "Living room", "satellites": [SAT], "target": SPEAKER}]
    )
    await run(hass, relay, ev(PipelineEventType.RUN_START))
    await hass.services.async_call(
        "tts_relay", "stop", {"entity_id": [SPEAKER], "announcements_only": True}, blocking=True
    )
    assert players.volumes == [(SPEAKER, 0.15), (SPEAKER, 0.5)]
    assert players.stopped == []


async def test_serves_duck_clip(hass, players):
    await setup_relay(hass, players)
    await hass.async_start()
    url = f"http://127.0.0.1:{hass.data['test_port']}/tts_relay/duck.mp3"
    async with aiohttp.ClientSession() as session, session.get(url) as response:
        assert response.status == 200
        assert len(await response.read()) > 1000


BOTH = {
    "name": "Living room",
    "satellites": [SAT, OTHER_SAT],
    "target": [SPEAKER],
    "live_duck": False,
}
DUCK = BASE_URL + "/tts_relay/duck.mp3"


async def test_shared_speaker_stays_ducked_until_the_last_satellite_is_done(hass, players):
    playing(hass)
    relay = await setup_relay(hass, players, [BOTH])
    await run(hass, relay, ev(PipelineEventType.RUN_START))
    await run(hass, relay, ev(PipelineEventType.RUN_START), satellite=OTHER_SAT)
    assert players.volumes == [(SPEAKER, 0.15)]

    await run(hass, relay, ev(PipelineEventType.STT_VAD_END))
    assert players.volumes == [(SPEAKER, 0.15)]
    await run(hass, relay, ev(PipelineEventType.STT_VAD_END), satellite=OTHER_SAT)
    assert players.volumes == [(SPEAKER, 0.15), (SPEAKER, 0.5)]


async def test_shared_sonos_keeps_one_duck_clip(hass, players):
    sonos = players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(hass, players, [BOTH])
    await run(hass, relay, ev(PipelineEventType.RUN_START))
    duck_clip = sonos.last_announce_id
    await run(hass, relay, ev(PipelineEventType.RUN_START), satellite=OTHER_SAT)
    assert players.urls() == [DUCK]

    await run(hass, relay, ev(PipelineEventType.STT_VAD_END))
    assert sonos.websocket.cancelled == []
    await run(hass, relay, ev(PipelineEventType.RUN_END), satellite=OTHER_SAT)
    assert sonos.websocket.cancelled == [duck_clip]


async def test_sonos_ducks_again_after_a_reply_while_another_listens(hass, players):
    sonos = players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(hass, players, [BOTH])
    await run(hass, relay, ev(PipelineEventType.RUN_START))
    first_clip = sonos.last_announce_id
    await run(hass, relay, ev(PipelineEventType.RUN_START), satellite=OTHER_SAT)

    await run(hass, relay, tts_end())
    assert sonos.websocket.cancelled == [first_clip]
    assert players.urls() == [DUCK, BASE_URL + TTS, DUCK]

    await run(hass, relay, ev(PipelineEventType.STT_VAD_END), satellite=OTHER_SAT)
    assert sonos.websocket.cancelled == [first_clip, sonos.last_announce_id]


async def settle_tasks() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


async def test_follow_up_duck_waits_for_the_reply_call(hass, players, caplog):
    sonos = players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(
        hass,
        players,
        [{"name": "Living room", "satellites": [SAT], "target": SPEAKER, "live_duck": False}],
    )
    await run(hass, relay, ev(PipelineEventType.RUN_START), ev(PipelineEventType.STT_VAD_END))
    first_clip = sonos.last_announce_id

    # A slow speaker is still answering the reply's clip call when the next command starts.
    sonos.websocket.answers.clear()
    relay.handle_event(SAT, tts_end())
    await settle_tasks()
    relay.handle_event(SAT, ev(PipelineEventType.RUN_START))
    await settle_tasks()
    assert players.urls() == [DUCK, BASE_URL + TTS]
    sonos.websocket.answers.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert players.urls() == [DUCK, BASE_URL + TTS, DUCK]
    assert "failed" not in caplog.text

    await run(hass, relay, ev(PipelineEventType.STT_VAD_END))
    assert sonos.websocket.cancelled == [first_clip, sonos.last_announce_id]


async def test_failed_duck_behind_the_reply_leaves_the_reply_playing(hass, players):
    sonos = players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(
        hass,
        players,
        [{"name": "Living room", "satellites": [SAT], "target": SPEAKER, "live_duck": False}],
    )
    await run(hass, relay, ev(PipelineEventType.RUN_START), ev(PipelineEventType.STT_VAD_END))
    first_clip = sonos.last_announce_id
    sonos.websocket.answers.clear()
    relay.handle_event(SAT, tts_end())
    await settle_tasks()
    relay.handle_event(SAT, ev(PipelineEventType.RUN_START))
    await settle_tasks()
    sonos.websocket.fail_next = True
    sonos.websocket.answers.set()
    await hass.async_block_till_done(wait_background_tasks=True)

    await run(hass, relay, ev(PipelineEventType.STT_VAD_END))
    assert sonos.websocket.cancelled == [first_clip]


async def test_stop_lets_a_loading_duck_clip_finish_before_cancelling(hass, players):
    sonos = players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(
        hass, players, [{"name": "Living room", "satellites": [SAT], "target": SPEAKER}]
    )
    sonos.websocket.answers.clear()
    relay.handle_event(SAT, ev(PipelineEventType.RUN_START))
    await settle_tasks()
    stop = hass.async_create_task(
        hass.services.async_call("tts_relay", "stop", {"entity_id": [SPEAKER]}, blocking=True)
    )
    await settle_tasks()
    assert players.stopped == [[SPEAKER]]
    assert not stop.done()
    sonos.websocket.answers.set()
    await stop
    assert sonos.websocket.cancelled == [sonos.last_announce_id]


async def test_yaml_routes_must_be_distinct(hass):
    import pytest
    import voluptuous as vol

    from custom_components.tts_relay import CONFIG_SCHEMA

    office = {"name": "Office", "satellites": "assist_satellite.office", "target": SPEAKER}
    conf = CONFIG_SCHEMA({"tts_relay": {"routes": [office]}})
    assert conf["tts_relay"]["routes"][0]["satellites"] == ["assist_satellite.office"]
    for routes in (
        [BOTH, {**BOTH, "name": "Living Room", "satellites": ["assist_satellite.office"]}],
        [BOTH, {**BOTH, "name": "Other", "satellites": [SAT]}],
    ):
        with pytest.raises(vol.Invalid):
            CONFIG_SCHEMA({"tts_relay": {"routes": routes}})


@pytest.mark.parametrize("value", [True, False])
async def test_an_old_convert_to_wav_in_yaml_is_ignored(hass, players, caplog, value):
    relay = await setup_relay(hass, players, [{**BOTH, "convert_to_wav": value}])
    assert relay.route_for(SAT) is not None
    assert "convert_to_wav" in caplog.text


async def test_an_old_convert_to_wav_in_a_ui_route_is_ignored(hass, players):
    relay = await setup_relay(hass, players)
    await start_setup(hass, "finish")
    await settle(hass)
    data = {"name": "Old", "satellites": [SAT], "target": SPEAKER, "convert_to_wav": True}
    add_subentry(hass, "old", data)
    await settle(hass)
    assert relay.route_for(SAT).source == "ui"


async def start_setup(hass, choice):
    result = await hass.config_entries.flow.async_init("tts_relay", context={"source": "user"})
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": choice}
    )


async def settle(hass):
    await hass.async_block_till_done(wait_background_tasks=True)


def entry(hass):
    (only,) = hass.config_entries.async_entries("tts_relay")
    return only


def subentry(hass, id_):
    (sub,) = [s for s in entry(hass).subentries.values() if s.unique_id == id_]
    return sub


async def add_route(hass, form):
    result = await hass.config_entries.subentries.async_init(
        (entry(hass).entry_id, "route"), context={"source": "user"}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], form)
    await settle(hass)
    return result


async def reconfigure(hass, id_, form=None):
    result = await hass.config_entries.subentries.async_init(
        (entry(hass).entry_id, "route"),
        context={"source": "reconfigure", "subentry_id": subentry(hass, id_).subentry_id},
    )
    if form is not None:
        result = await hass.config_entries.subentries.async_configure(result["flow_id"], form)
        await settle(hass)
    return result


def add_subentry(hass, id_, data):
    from types import MappingProxyType

    from homeassistant.config_entries import ConfigSubentry

    hass.config_entries.async_add_subentry(
        entry(hass),
        ConfigSubentry(
            data=MappingProxyType(data), subentry_type="route", title=data["name"], unique_id=id_
        ),
    )


async def test_setup_with_a_first_route(hass, players):
    relay = await setup_relay(hass, players)

    result = await start_setup(hass, "add_route")
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**BOTH, "volume": 40}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await settle(hass)
    route = relay.route_for(OTHER_SAT)
    assert route is relay.route_for(SAT)
    assert (route.name, route.targets, route.volume, route.duck) == (
        "Living room",
        (SPEAKER,),
        0.4,
        True,
    )
    assert subentry(hass, "living_room").title == "Living room"

    result = await hass.config_entries.flow.async_init("tts_relay", context={"source": "user"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "single_instance_allowed"


async def test_setup_without_routes_then_add_change_remove(hass, players):
    relay = await setup_relay(hass, players)

    result = await start_setup(hass, "finish")
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await settle(hass)
    assert not entry(hass).subentries
    assert not relay.routes

    result = await add_route(hass, BOTH)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert relay.route_for(OTHER_SAT).targets == (SPEAKER,)

    office = "media_player.office"
    result = await add_route(
        hass, {"name": "Living Room", "satellites": ["assist_satellite.x"], "target": [office]}
    )
    assert result["errors"] == {"name": "name_taken"}
    result = await add_route(hass, {"name": "Office", "satellites": [SAT], "target": [office]})
    assert result["errors"] == {"satellites": "satellite_taken"}
    assert result["description_placeholders"]["taken"] == f"{SAT} (Living room)"

    result = await reconfigure(hass, "living_room", {**BOTH, "duck": False})
    assert result["reason"] == "reconfigure_successful"
    assert relay.route_for(SAT).duck is False

    result = await reconfigure(
        hass, "living_room", {"name": "Downstairs", "satellites": [SAT], "target": [office]}
    )
    assert result["reason"] == "reconfigure_successful"
    route = relay.route_for(SAT)
    assert (route.name, route.targets, route.duck) == ("Downstairs", (office,), False)
    assert relay.route_for(OTHER_SAT) is None
    assert subentry(hass, "downstairs").title == "Downstairs"

    hass.config_entries.async_remove_subentry(entry(hass), subentry(hass, "downstairs").subentry_id)
    await settle(hass)
    assert relay.route_for(SAT) is None


async def test_yaml_routes_are_listed_but_not_editable(hass, players):
    relay = await setup_relay(hass, players, [{**BOTH, "satellites": [SAT], "volume": 0.3}])
    result = await start_setup(hass, "add_route")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": "Other", "satellites": [SAT, OTHER_SAT], "target": [SPEAKER]}
    )
    assert result["errors"] == {"satellites": "satellite_taken"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": "Living room", "satellites": [OTHER_SAT], "target": [SPEAKER]}
    )
    assert result["errors"] == {"name": "name_taken"}

    await start_setup(hass, "finish")
    await settle(hass)
    mirror = subentry(hass, "living_room")
    assert mirror.title == "Living room (YAML)"
    assert (mirror.data["satellites"], mirror.data["volume"]) == ([SAT], 0.3)

    result = await reconfigure(hass, "living_room")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "managed_in_yaml"

    result = await add_route(hass, {"name": "Kitchen", "satellites": [SAT], "target": [SPEAKER]})
    assert result["errors"] == {"satellites": "satellite_taken"}

    hass.config_entries.async_remove_subentry(entry(hass), mirror.subentry_id)
    await settle(hass)
    assert relay.route_for(SAT).source == "yaml"
    assert subentry(hass, "living_room").data["yaml"] is True


async def test_mirrors_follow_the_yaml(hass, players):
    relay = await setup_relay(hass, players, [BOTH])
    await start_setup(hass, "finish")
    await settle(hass)
    gone = {"name": "Gone", "satellites": ["assist_satellite.x"], "target": SPEAKER, "yaml": True}
    add_subentry(hass, "gone", gone)
    await settle(hass)
    assert [s.unique_id for s in entry(hass).subentries.values()] == ["living_room"]
    assert relay.route_for("assist_satellite.x") is None


async def test_yaml_takes_over_a_ui_route(hass, players):
    relay = await setup_relay(hass, players, [{**BOTH, "satellites": [SAT]}])
    await start_setup(hass, "finish")
    await settle(hass)
    hass.config_entries.async_update_subentry(
        entry(hass), subentry(hass, "living_room"), data={**BOTH, "target": "media_player.office"}
    )
    await settle(hass)
    assert relay.route_for(SAT).targets == (SPEAKER,)
    assert subentry(hass, "living_room").data["yaml"] is True

    add_subentry(
        hass, "kitchen", {"name": "Kitchen", "satellites": [SAT, OTHER_SAT], "target": SPEAKER}
    )
    await settle(hass)
    assert relay.route_for(SAT).source == "yaml"
    assert relay.route_for(OTHER_SAT).name == "Kitchen"


async def test_ui_texts_load(hass, players):
    from homeassistant.helpers.translation import async_get_translations

    await setup_relay(hass, players)
    texts = await async_get_translations(hass, "en", "config", ["tts_relay"])
    assert texts["component.tts_relay.config.step.add_route.data.satellites"] == "Satellites"
    texts = await async_get_translations(hass, "en", "config_subentries", ["tts_relay"])
    assert texts["component.tts_relay.config_subentries.route.initiate_flow.user"] == "Add route"
    texts = await async_get_translations(hass, "en", "issues", ["tts_relay"])
    assert "{format}" in texts["component.tts_relay.issues.reply_format.description"]
    texts = await async_get_translations(hass, "en", "exceptions", ["tts_relay"])
    assert "{pipeline}" in texts["component.tts_relay.exceptions.pipeline_not_found.message"]


def satellite_entity(hass, entity_id):
    from homeassistant.components.assist_satellite.entity import AssistSatelliteEntity

    class Satellite(AssistSatelliteEntity):
        def on_pipeline_event(self, event):
            pass

        def async_get_configuration(self):
            raise NotImplementedError

        async def async_set_configuration(self, config):
            raise NotImplementedError

    satellite = Satellite()
    satellite.hass = hass
    satellite.entity_id = entity_id
    return satellite


async def announce(hass, satellite, message="Dinner is ready", media="/local/dinner.mp3"):
    await satellite._resolve_announcement_media_id(
        message, media, preannounce_media_id="/local/chime.mp3"
    )
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_relays_announcements_without_the_chime(hass, players):
    await setup_relay(hass, players, [{**BOTH, "volume": 0.2}])
    players.sonos[SPEAKER] = FakeSonos()
    await announce(hass, satellite_entity(hass, SAT))
    assert players.urls() == [BASE_URL + "/local/dinner.mp3"]
    assert players.played[0]["extra"] == {"volume": 20}


async def test_an_announcement_to_a_whole_route_plays_once(hass, players):
    await setup_relay(hass, players, [BOTH])
    await announce(hass, satellite_entity(hass, SAT))
    await announce(hass, satellite_entity(hass, OTHER_SAT))
    await announce(hass, satellite_entity(hass, OTHER_SAT), message="Other", media="/local/o.mp3")
    assert players.urls() == [BASE_URL + "/local/dinner.mp3", BASE_URL + "/local/o.mp3"]


async def test_announcements_can_be_left_on_the_satellite(hass, players):
    await setup_relay(hass, players, [{**BOTH, "announcements": False}])
    await announce(hass, satellite_entity(hass, SAT))
    await announce(hass, satellite_entity(hass, "assist_satellite.unrouted"))
    busy = satellite_entity(hass, SAT)
    busy._is_announcing = True
    await announce(hass, busy, message="Busy")
    assert players.played == []


def reply_issues(hass):
    from homeassistant.helpers import issue_registry as ir

    return {
        issue_id: issue.translation_placeholders
        for (domain, issue_id), issue in ir.async_get(hass).issues.items()
        if domain == "tts_relay"
    }


async def test_flags_speech_sonos_cant_play(hass, players, caplog):
    players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(
        hass, players, [{"name": "Living room", "satellites": [SAT], "target": SPEAKER}]
    )
    flac = "/api/tts_proxy/abc.flac"
    await run(hass, relay, tts_end(flac), tts_end(flac))
    # Still tried, in case the speaker copes after all.
    assert players.urls() == [BASE_URL + flac] * 2
    assert reply_issues(hass) == {
        f"reply_format_{SAT}": {"satellite": SAT, "target": SPEAKER, "format": "FLAC"}
    }
    assert caplog.text.count("got .flac speech") == 1

    await run(hass, relay, tts_end("/api/tts_proxy/abc.wav"))
    assert reply_issues(hass) == {}


async def test_other_players_play_any_speech_format(hass, players):
    relay = await setup_relay(
        hass, players, [{"name": "Living room", "satellites": [SAT], "target": SPEAKER}]
    )
    await run(hass, relay, tts_end("/api/tts_proxy/abc.flac"))
    assert reply_issues(hass) == {}


async def test_flags_tts_announcements_sonos_cant_play(hass, players):
    from homeassistant.components.assist_satellite.entity import AssistSatelliteAnnouncement

    await setup_relay(hass, players, [BOTH])
    players.sonos[SPEAKER] = FakeSonos()
    relay = hass.data["tts_relay"]

    def announcement(message, media_id, source):
        return AssistSatelliteAnnouncement(
            message=message,
            media_id=media_id,
            original_media_id=media_id,
            tts_token=None,
            media_id_source=source,
        )

    # A file someone picked isn't the satellite's doing.
    relay.handle_announcement(SAT, announcement("", "/local/song.flac", "url"))
    assert reply_issues(hass) == {}
    relay.handle_announcement(SAT, announcement("Hi", "/api/tts_proxy/abc.flac", "tts"))
    assert list(reply_issues(hass)) == [f"reply_format_{SAT}"]
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_music_assistant_plays_replies_without_its_chime(hass, players):
    from homeassistant.helpers import entity_registry as er

    target = er.async_get(hass).async_get_or_create(
        "media_player", "music_assistant", "living-room", suggested_object_id="ma_living_room"
    )
    relay = await setup_relay(
        hass,
        players,
        [{"name": "Living room", "satellites": [SAT], "target": target.entity_id}],
    )
    await run(hass, relay, tts_end())
    assert players.played[0]["extra"] == {"use_pre_announce": False}


def asking() -> PipelineEvent:
    return ev(
        PipelineEventType.INTENT_END,
        {"intent_output": {"response": {}, "continue_conversation": True}},
    )


async def ask(hass, relay, ending=None):
    await run(
        hass,
        relay,
        ev(PipelineEventType.RUN_START),
        ev(PipelineEventType.STT_VAD_END),
        ending or asking(),
        tts_end(),
        ev(PipelineEventType.RUN_END),
    )
    relay.handle_reply_finished(SAT)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_sonos_stays_ducked_between_a_question_and_its_answer(hass, players):
    sonos = players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(
        hass,
        players,
        [{"name": "Living room", "satellites": [SAT], "target": SPEAKER, "live_duck": False}],
    )
    await ask(hass, relay)
    duck = BASE_URL + "/tts_relay/duck.mp3"
    assert players.urls() == [duck, BASE_URL + TTS, duck]
    held = sonos.last_announce_id

    await run(hass, relay, ev(PipelineEventType.RUN_START))
    assert players.urls()[3:] == []
    await run(hass, relay, ev(PipelineEventType.STT_VAD_END))
    assert sonos.websocket.cancelled[-1] == held


async def test_ducked_for_an_answer_only_for_a_while(hass, players, monkeypatch):
    monkeypatch.setattr("custom_components.tts_relay.relay.ANSWER_WAIT", 0.05)
    sonos = players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(
        hass, players, [{"name": "Living room", "satellites": [SAT], "target": SPEAKER}]
    )
    await ask(hass, relay)
    held = sonos.last_announce_id
    await asyncio.sleep(0.1)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert sonos.websocket.cancelled[-1] == held


async def test_no_duck_after_a_reply_that_asks_nothing(hass, players):
    players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(
        hass, players, [{"name": "Living room", "satellites": [SAT], "target": SPEAKER}]
    )
    await ask(hass, relay, ending=intent_end({}))
    assert players.urls()[-1] == BASE_URL + TTS


async def test_announced_question_ducks_until_the_answer(hass, players):
    players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(
        hass, players, [{"name": "Living room", "satellites": [SAT], "target": SPEAKER}]
    )
    relay.expect_answer(SAT)
    relay.handle_reply_finished(SAT)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert players.urls() == [BASE_URL + "/tts_relay/duck.mp3"]
    await run(hass, relay, ev(PipelineEventType.RUN_START))
    assert len(players.urls()) == 1


async def test_wraps_the_end_of_a_satellite_reply(hass, players):
    relay = await setup_relay(
        hass, players, [{"name": "Living room", "satellites": [SAT], "target": SPEAKER}]
    )
    satellite = satellite_entity(hass, SAT)
    states = []
    satellite._set_state = states.append
    players.sonos[SPEAKER] = FakeSonos()
    relay.expect_answer(SAT)
    satellite.tts_response_finished()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert states == ["idle"]
    assert players.urls() == [BASE_URL + "/tts_relay/duck.mp3"]


@pytest.mark.parametrize("running_reply_asks", [True, False])
async def test_a_failing_second_question_leaves_the_duck_hold_as_it_was(
    hass, players, running_reply_asks
):
    from homeassistant.components.assist_satellite.entity import SatelliteBusyError

    players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(
        hass, players, [{"name": "Living room", "satellites": [SAT], "target": SPEAKER}]
    )
    satellite = satellite_entity(hass, SAT)
    satellite._is_announcing = True
    if running_reply_asks:
        relay.expect_answer(SAT)

    with pytest.raises(SatelliteBusyError):
        await satellite.async_internal_ask_question(question_media_id="http://x/q.mp3")
    relay.handle_reply_finished(SAT)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert players.urls() == ([BASE_URL + "/tts_relay/duck.mp3"] if running_reply_asks else [])


NO_SPEECH = ev(PipelineEventType.ERROR, {"code": "stt-no-text-recognized", "message": ""})


async def no_answer_relay(hass, players, rules=("chime_on_no_answer",)):
    return await setup_relay(
        hass,
        players,
        [{"name": "Living room", "satellites": [SAT], "target": SPEAKER, "rules": list(rules)}],
        sounds={"error": "/local/error.mp3"},
    )


async def test_a_listen_that_hears_nothing_after_a_question_plays_the_error_sound(hass, players):
    relay = await no_answer_relay(hass, players)
    await ask(hass, relay)
    await run(hass, relay, ev(PipelineEventType.RUN_START), NO_SPEECH)
    assert players.urls()[-1] == BASE_URL + "/local/error.mp3"


async def test_a_wake_word_run_that_hears_nothing_stays_silent(hass, players):
    relay = await no_answer_relay(hass, players)
    await run(hass, relay, ev(PipelineEventType.RUN_START), NO_SPEECH)
    assert players.played == []


async def test_a_run_long_after_a_question_stays_silent(hass, players, monkeypatch):
    monkeypatch.setattr("custom_components.tts_relay.relay.ANSWER_WAIT", 0.05)
    relay = await no_answer_relay(hass, players)
    await ask(hass, relay)
    played = len(players.played)
    await asyncio.sleep(0.1)
    await run(hass, relay, ev(PipelineEventType.RUN_START), NO_SPEECH)
    assert len(players.played) == played


async def test_the_error_sound_needs_the_rule(hass, players):
    relay = await no_answer_relay(hass, players, rules=())
    await ask(hass, relay)
    played = len(players.played)
    await run(hass, relay, ev(PipelineEventType.RUN_START), NO_SPEECH)
    assert len(players.played) == played


SECOND = "media_player.kitchen"
TWO = {"name": "Downstairs", "satellites": [SAT], "target": [SPEAKER, SECOND], "live_duck": False}


async def test_a_reply_plays_on_every_speaker_of_the_route(hass, players):
    relay = await setup_relay(hass, players, [TWO])
    await run(hass, relay, tts_end())
    assert [(p["entity_id"], p["media_content_id"]) for p in players.played] == [
        (SPEAKER, BASE_URL + TTS),
        (SECOND, BASE_URL + TTS),
    ]


async def test_each_speaker_ducks_its_own_way(hass, players):
    sonos = players.sonos[SPEAKER] = FakeSonos()
    hass.states.async_set(SECOND, "playing", {"volume_level": 0.5, "supported_features": 4})
    relay = await setup_relay(hass, players, [{**TWO, "volume": 0.35}])

    await run(hass, relay, ev(PipelineEventType.RUN_START))
    assert [(p["entity_id"], p["extra"]) for p in players.played] == [(SPEAKER, {"volume": 35})]
    assert players.volumes == [(SECOND, 0.15)]
    duck_clip = sonos.last_announce_id

    await run(hass, relay, ev(PipelineEventType.STT_VAD_END))
    assert sonos.websocket.cancelled == [duck_clip]
    assert players.volumes == [(SECOND, 0.15), (SECOND, 0.5)]

    await run(hass, relay, tts_end(), ev(PipelineEventType.RUN_END))
    assert [(p["entity_id"], p.get("extra")) for p in players.played[1:]] == [
        (SPEAKER, {"volume": 35}),
        (SECOND, None),
    ]


async def test_stop_cancels_the_clips_on_every_speaker(hass, players):
    first = players.sonos[SPEAKER] = FakeSonos()
    second = players.sonos[SECOND] = FakeSonos()
    relay = await setup_relay(hass, players, [TWO])
    await run(hass, relay, ev(PipelineEventType.RUN_START))
    assert [p["entity_id"] for p in players.played] == [SPEAKER, SECOND]

    await hass.services.async_call(
        "tts_relay", "stop", {"entity_id": [SPEAKER, SECOND]}, blocking=True
    )
    assert first.websocket.cancelled == [first.last_announce_id]
    assert second.websocket.cancelled == [second.last_announce_id]
    assert players.stopped == [[SPEAKER, SECOND]]


async def test_announcements_reach_every_speaker_once(hass, players):
    await setup_relay(hass, players, [{**TWO, "satellites": [SAT, OTHER_SAT]}])
    await announce(hass, satellite_entity(hass, SAT))
    await announce(hass, satellite_entity(hass, OTHER_SAT))
    assert [p["entity_id"] for p in players.played] == [SPEAKER, SECOND]


async def test_a_yaml_target_is_one_entity_or_a_list(hass):
    import voluptuous as vol

    from custom_components.tts_relay import CONFIG_SCHEMA

    one = {"name": "One", "satellites": [SAT], "target": SPEAKER}
    conf = CONFIG_SCHEMA({"tts_relay": {"routes": [one, {**TWO, "satellites": [OTHER_SAT]}]}})
    assert [route["target"] for route in conf["tts_relay"]["routes"]] == [
        [SPEAKER],
        [SPEAKER, SECOND],
    ]
    with pytest.raises(vol.Invalid):
        CONFIG_SCHEMA({"tts_relay": {"routes": [{**one, "target": []}]}})


async def test_a_route_stored_with_one_speaker_still_loads_and_shows_in_the_form(hass, players):
    relay = await setup_relay(hass, players)
    await start_setup(hass, "finish")
    await settle(hass)
    add_subentry(hass, "old", {"name": "Old", "satellites": [SAT], "target": SPEAKER})
    await settle(hass)
    assert relay.route_for(SAT).targets == (SPEAKER,)

    result = await reconfigure(hass, "old")
    (target,) = [key for key in result["data_schema"].schema if key == "target"]
    assert target.default() == [SPEAKER]


async def test_a_route_needs_a_speaker(hass, players):
    await setup_relay(hass, players)
    await start_setup(hass, "finish")
    await settle(hass)
    result = await add_route(hass, {"name": "Nowhere", "satellites": [SAT], "target": []})
    assert result["errors"] == {"target": "no_target"}


GROUP = "media_player.downstairs"


def group(hass, entity_id, *members, missing=()):
    for member in members:
        if hass.states.get(member) is None:
            hass.states.async_set(member, "idle")
    hass.states.async_set(entity_id, "idle", {"entity_id": [*members, *missing]})


async def test_a_media_player_group_stands_for_its_members(hass, players):
    group(hass, GROUP, SPEAKER, SECOND)
    sonos = players.sonos[SPEAKER] = FakeSonos()
    relay = await setup_relay(hass, players, [{**TWO, "target": GROUP, "volume": 0.35}])

    await run(hass, relay, ev(PipelineEventType.RUN_START), tts_end())
    assert [(p["entity_id"], p.get("extra")) for p in players.played] == [
        (SPEAKER, {"volume": 35}),
        (SPEAKER, {"volume": 35}),
        (SECOND, None),
    ]
    assert sonos.websocket.cancelled == [list(sonos.websocket.clips)[0]]


async def test_members_are_read_when_the_group_is_used(hass, players):
    group(hass, GROUP, SPEAKER)
    relay = await setup_relay(hass, players, [{**TWO, "target": GROUP}])
    await run(hass, relay, tts_end())
    group(hass, GROUP, SECOND)
    await run(hass, relay, tts_end())
    assert [p["entity_id"] for p in players.played] == [SPEAKER, SECOND]


async def test_nested_groups_play_each_member_once_and_skip_missing_ones(hass, players):
    group(hass, GROUP, SPEAKER, "media_player.upstairs", GROUP)
    group(hass, "media_player.upstairs", SECOND, SPEAKER, missing=["media_player.missing"])
    relay = await setup_relay(hass, players, [{**TWO, "target": [GROUP, SECOND]}])
    await run(hass, relay, tts_end())
    assert [p["entity_id"] for p in players.played] == [SPEAKER, SECOND]


async def test_stop_takes_a_group_too(hass, players):
    group(hass, GROUP, SPEAKER, SECOND)
    first = players.sonos[SPEAKER] = FakeSonos()
    first.last_announce_id = "clip-1"
    second = players.sonos[SECOND] = FakeSonos()
    second.last_announce_id = "clip-2"
    await setup_relay(hass, players)
    await hass.services.async_call("tts_relay", "stop", {"entity_id": [GROUP]}, blocking=True)
    assert players.stopped == [[SPEAKER, SECOND]]
    assert (first.websocket.cancelled, second.websocket.cancelled) == (["clip-1"], ["clip-2"])


async def test_music_assistant_takes_the_route_volume_with_the_announcement(hass, players):
    from homeassistant.helpers import entity_registry as er

    target = er.async_get(hass).async_get_or_create(
        "media_player", "music_assistant", "living-room", suggested_object_id="ma_living_room"
    )
    relay = await setup_relay(
        hass,
        players,
        [{"name": "Living room", "satellites": [SAT], "target": target.entity_id, "volume": 0.35}],
    )
    await run(hass, relay, tts_end())
    assert players.played[0]["extra"] == {"use_pre_announce": False, "announce_volume": 35}
