import asyncio
import itertools
import socket
from dataclasses import dataclass
from pathlib import Path

import pytest
from homeassistant import block_async_io, loader
from homeassistant.auth import auth_manager_from_config
from homeassistant.bootstrap import async_load_base_functionality
from homeassistant.config_entries import ConfigEntries
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.setup import async_setup_component

PKG_DIR = Path(__file__).resolve().parent.parent / "custom_components" / "tts_relay"
BASE_URL = "http://ha.test:8123"

block_async_io._IN_TESTS = False
block_async_io.enable()


@pytest.fixture(autouse=True)
def no_blocking_calls_in_the_loop(caplog):
    yield
    blocking = [
        message
        for phase in ("setup", "call")
        for record in caplog.get_records(phase)
        if "Detected blocking call" in (message := record.getMessage())
        and "integration 'tts_relay'" in message
    ]
    assert not blocking, blocking[0]


async def start_hass(config_dir: Path) -> HomeAssistant:
    custom = config_dir / "custom_components"
    custom.mkdir(exist_ok=True)
    (custom / "tts_relay").symlink_to(PKG_DIR)
    hass = HomeAssistant(str(config_dir))
    hass.config.skip_pip = True
    loader.async_setup(hass)
    hass.config_entries = ConfigEntries(hass, {})
    await hass.config_entries.async_initialize()
    assert await async_load_base_functionality(hass)
    hass.auth = await auth_manager_from_config(hass, [], [])
    assert await async_setup_component(hass, "homeassistant", {})
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        hass.data["test_port"] = sock.getsockname()[1]
    assert await async_setup_component(
        hass,
        "http",
        {"http": {"server_host": "127.0.0.1", "server_port": hass.data["test_port"]}},
    )
    await hass.config.async_update(internal_url=BASE_URL)
    return hass


@pytest.fixture
async def hass(tmp_path):
    hass = await start_hass(tmp_path)
    yield hass
    await hass.async_stop(force=True)


class Players:
    def __init__(self, hass: HomeAssistant) -> None:
        self.played: list[dict] = []
        self.stopped: list[list[str]] = []
        self.volumes: list[tuple[str, float]] = []
        self.sonos: dict[str, FakeSonos] = {}
        self.hass = hass

        async def play_media(call: ServiceCall) -> None:
            data = dict(call.data)
            self.played.append(data)
            ids = data["entity_id"]
            for entity_id in [ids] if isinstance(ids, str) else ids:
                if entity_id in self.sonos and data.get("announce"):
                    await self.sonos[entity_id].websocket.play_clip()
                    self.sonos[entity_id].started_clip(self.waiting_for(data["media_content_id"]))

        async def media_stop(call: ServiceCall) -> None:
            self.stopped.append(list(call.data["entity_id"]))

        hass.services.async_register("media_player", "play_media", play_media)

        async def volume_set(call: ServiceCall) -> None:
            self.volumes.append((call.data["entity_id"], round(call.data["volume_level"], 2)))

        hass.services.async_register("media_player", "media_stop", media_stop)
        hass.services.async_register("media_player", "volume_set", volume_set)

    def waiting_for(self, url: str):
        from custom_components.tts_relay.const import DATA_RELAY
        from custom_components.tts_relay.live import LIVE_PATH

        relay = self.hass.data.get(DATA_RELAY)
        if relay is None or LIVE_PATH not in url:
            return None
        return relay.live.get(url.rsplit("/", 1)[1].removesuffix(".wav"))

    def urls(self) -> list[str]:
        return [p["media_content_id"] for p in self.played]


@dataclass
class Clip:
    state: str
    waiting: object | None


class FakeWebsocket:
    """Takes one call at a time, like the real one. Clear `answers` to keep calls waiting."""

    def __init__(self) -> None:
        self.cancelled: list[str] = []
        self.rejected: list[str] = []
        self.clips: dict[str, Clip] = {}
        self.answers = asyncio.Event()
        self.answers.set()
        self.fail_next = False
        self._busy = False

    async def _call(self) -> None:
        if self._busy:
            raise RuntimeError("Concurrent call to receive() is not allowed")
        self._busy = True
        try:
            await self.answers.wait()
        finally:
            self._busy = False

    async def play_clip(self) -> None:
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("Sonos rejected the clip")
        await self._call()

    async def cancel_clip(self, clip_id: str):
        await self._call()
        self.settle()
        clip = self.clips.get(clip_id)
        if clip is not None and clip.state not in ("active", "inactive"):
            self.rejected.append(clip_id)
            return {"success": False, "error": "ERROR_AUDIO_CLIP_ID_NOT_FOUND"}, {}
        self.cancelled.append(clip_id)
        if clip is not None:
            clip.state = "dismissed"
            self.settle()
        return {"success": True}, {}

    def start(self, clip_id: str, waiting) -> None:
        self.settle()
        interrupts = waiting is None
        if interrupts:
            for clip in self.clips.values():
                if clip.state == "active":
                    clip.state = "interrupted"
        queued = not interrupts and any(clip.state == "active" for clip in self.clips.values())
        self.clips[clip_id] = Clip("inactive" if queued else "active", waiting)

    def settle(self) -> None:
        for clip in self.clips.values():
            waiting = clip.waiting
            if waiting is None or clip.state in ("interrupted", "error", "dismissed"):
                continue
            if waiting.fetched_at is not None and waiting.over:
                clip.state = "error"
            elif clip.state == "inactive" and waiting._started.done() and waiting._started.result():
                for other in self.clips.values():
                    if other.state == "active":
                        other.state = "interrupted"
                clip.state = "active"
        if not any(clip.state == "active" for clip in self.clips.values()):
            for clip in self.clips.values():
                if clip.state == "inactive":
                    clip.state = "active"
                    break


class FakeSonos:
    _ids = itertools.count(1)

    def __init__(self) -> None:
        self.websocket = FakeWebsocket()
        self.last_announce_id: str | None = None

    def started_clip(self, waiting) -> None:
        self.last_announce_id = f"clip-{next(self._ids)}"
        self.websocket.start(self.last_announce_id, waiting)


@pytest.fixture
def players(hass, monkeypatch):
    players = Players(hass)

    def speaker(_hass, entity_id):
        return players.sonos.get(entity_id)

    def patch_sonos() -> None:
        monkeypatch.setattr("custom_components.tts_relay.sonos.speaker", speaker)

    players.patch_sonos = patch_sonos
    return players


async def setup_relay(
    hass: HomeAssistant,
    players: Players,
    routes: list[dict] | None = None,
    sounds: dict[str, str] | None = None,
):
    config = {"tts_relay": {"routes": routes or [], "sounds": sounds or {}}}
    assert await async_setup_component(hass, "tts_relay", config)
    await hass.async_block_till_done(wait_background_tasks=True)
    players.patch_sonos()
    from custom_components.tts_relay.const import DATA_RELAY

    return hass.data[DATA_RELAY]
