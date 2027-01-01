from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable, Coroutine, Iterable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext
from dataclasses import dataclass, replace
from functools import wraps
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse

from homeassistant.components import tts
from homeassistant.components.assist_pipeline import PipelineEvent, PipelineEventType
from homeassistant.components.assist_satellite.entity import (
    AssistSatelliteAnnouncement,
    AssistSatelliteEntity,
)
from homeassistant.components.media_player import (
    ATTR_MEDIA_VOLUME_LEVEL,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.const import ATTR_ENTITY_ID, ATTR_SUPPORTED_FEATURES
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.util import slugify

from . import sonos, speak, volume
from .const import (
    DATA_RELAY,
    DOMAIN,
    DUCK_URL_PATH,
    ISSUE_NEEDS_FFMPEG,
    ISSUE_REPLY_FORMAT,
    PE_DOCS_URL,
    SILENCE_DOCS_URL,
)
from .live import Live, Waiting
from .rules import Rule, by_priority, decide, variables
from .silence import (
    local_file,
    reply_path,
    silence_stream,
    silent_url,
    stream_for_url,
    via_wav,
    wav_path,
)

_LOGGER = logging.getLogger(__name__)

DUCKED_VOLUME = 0.3
# The same announcement for several satellites of one route plays once.
ANNOUNCEMENT_REPEAT_WINDOW = 5.0  # seconds
ANSWER_WAIT = 5.0
NO_TEXT_ERROR = "stt-no-text-recognized"
# What a satellite plays instead of a reply we drop.
SILENCE = Path(__file__).parent / "silence.mp3"
# Sonos doesn't play other formats as an announcement.
SONOS_CLIP_FORMATS = frozenset({".mp3", ".wav"})


@dataclass(frozen=True, slots=True)
class Route:
    name: str
    satellites: tuple[str, ...]
    targets: tuple[str, ...]
    volume: float | None = None
    duck: bool = True
    rules: tuple[str, ...] | None = None  # None: the rules that are on by default
    announcements: bool = True
    silence: bool = False  # the satellites play a silent copy of what they'd play
    stream: bool = False  # play streamed (LLM) replies while they're being written
    convert_to_wav: bool = False  # for MP3/WAV-only speakers that aren't core Sonos
    live_duck: bool = True
    source: str = "ui"

    @property
    def id(self) -> str:
        return route_id(self.name)


def route_id(name: str) -> str:
    return slugify(name)


class Relay:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.routes: dict[str, Route] = {}  # by ID
        self._by_satellite: dict[str, Route] = {}
        self.rules: dict[str, Rule] = {}
        self.sounds: dict[str, str] = {}
        self._intent_output: dict[str, dict[str, Any] | None] = {}
        self._acknowledged: set[str] = set()
        self._ducks: dict[str, asyncio.Task[list[str]]] = {}
        self._locks: dict[str, asyncio.Lock] = {}  # Sonos websocket calls, by target
        self._holds: dict[str, volume.Hold] = {}  # volume ducks, by target
        self._speaking: dict[str, asyncio.Lock] = {}
        self._duckers: dict[str, set[str]] = {}
        self._announced: dict[tuple[str, str], float] = {}  # (target, what) -> when
        self._bad_format: set[str] = set()  # satellites already warned about
        self._stream_url: dict[str, str] = {}  # the run's reply, if it may stream
        self._streamed: set[str] = set()  # satellites whose reply plays already
        self._asking: set[str] = set()
        self._waiting: dict[str, CALLBACK_TYPE] = {}
        self._asked_at: dict[str, float] = {}
        self._answering: set[str] = set()
        self.ffmpeg_ok = True
        self.live = Live(hass)

    @callback
    def add_route(self, route: Route) -> CALLBACK_TYPE:
        self.routes[route.id] = route
        for satellite in route.satellites:
            self._by_satellite[satellite] = route
        _LOGGER.info(
            "Relaying %s to %s (%s, %s)",
            ", ".join(route.satellites),
            ", ".join(route.targets),
            route.name,
            route.source,
        )
        self._check_ffmpeg()

        @callback
        def remove() -> None:
            if self.routes.get(route.id) is route:
                del self.routes[route.id]
            for satellite in route.satellites:
                if self._by_satellite.get(satellite) is route:
                    del self._by_satellite[satellite]
            self._check_ffmpeg()

        return remove

    @callback
    def set_ffmpeg(self, ok: bool) -> None:
        if ok != self.ffmpeg_ok:
            self.ffmpeg_ok = ok
            self._check_ffmpeg()

    @callback
    def _check_ffmpeg(self) -> None:
        """Raise a repair while a route has an option on that ffmpeg is missing for."""
        routes = sorted(
            route.name for route in self.routes.values() if route.silence or route.convert_to_wav
        )
        if self.ffmpeg_ok or not routes:
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_NEEDS_FFMPEG)
            return
        docs_url = (
            SILENCE_DOCS_URL
            if any(route.silence for route in self.routes.values())
            else PE_DOCS_URL
        )
        if ir.async_get(self.hass).async_get_issue(DOMAIN, ISSUE_NEEDS_FFMPEG) is None:
            _LOGGER.warning(
                "ffmpeg isn't available, so %s can't silence or convert. See %s",
                ", ".join(routes),
                docs_url,
            )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ISSUE_NEEDS_FFMPEG,
            is_fixable=False,
            learn_more_url=docs_url,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_NEEDS_FFMPEG,
            translation_placeholders={"routes": ", ".join(routes)},
        )

    def route_for(self, satellite: str) -> Route | None:
        return self._by_satellite.get(satellite)

    def _speakers(self, route: Route) -> list[str]:
        return self._expand(route.targets)

    def _expand(self, entity_ids: Iterable[str], seen: set[str] | None = None) -> list[str]:
        if seen is None:
            seen = set()
        speakers: list[str] = []
        for entity_id in entity_ids:
            if entity_id in seen:
                continue
            seen.add(entity_id)
            state = self.hass.states.get(entity_id)
            members = state.attributes.get(ATTR_ENTITY_ID) if state else None
            if isinstance(members, list) and all(isinstance(m, str) for m in members):
                present = [m for m in members if self.hass.states.get(m) is not None]
                speakers += self._expand(present, seen)
            else:
                speakers.append(entity_id)
        return speakers

    def has_sonos(self, route: Route) -> bool:
        return any(sonos.is_sonos(self.hass, target) for target in self._speakers(route))

    def rules_for(self, route: Route) -> list[Rule]:
        if route.rules is None:
            return by_priority(rule for rule in self.rules.values() if rule.default)
        return by_priority(self.rules[r] for r in route.rules if r in self.rules)

    @callback
    def handle_event(self, satellite: str, event: PipelineEvent) -> None:
        route = self._by_satellite.get(satellite)
        if route is None:
            return
        data = event.data or {}

        match event.type:
            # Not wake_word-end! satellites detect the wake word themselves and
            # start the pipeline at speech-to-text, so it never fires for them.
            case PipelineEventType.RUN_START:
                self._intent_output.pop(satellite, None)
                self._acknowledged.discard(satellite)
                self._streamed.discard(satellite)
                tts_output = data.get("tts_output") or {}
                # Long before the satellite gets the reply to play.
                speech = self._speech_url(route, tts_output)
                if route.stream and tts_output.get("stream_response") and speech:
                    self._stream_url[satellite] = speech
                else:
                    self._stream_url.pop(satellite, None)
                self._asking.discard(satellite)
                asked_at = self._asked_at.pop(satellite, None)
                if asked_at is not None and time.monotonic() - asked_at < ANSWER_WAIT:
                    self._answering.add(satellite)
                else:
                    self._answering.discard(satellite)
                if route.duck and not self._stop_waiting(satellite):
                    self._duck(route, satellite)
            case PipelineEventType.ERROR if (
                satellite in self._answering and data.get("code") == NO_TEXT_ERROR
            ):
                url = self._reply_url(
                    route, satellite, None, None, acknowledged=False, no_answer=True
                )
                self._play_reply(route, satellite, url)
            case PipelineEventType.STT_VAD_END | PipelineEventType.STT_END:
                for target in self._speakers(route):
                    if self._live(route, target) and satellite in self._duckers.get(target, ()):
                        self._wait_for_reply(route, target, satellite)
                    else:
                        self._release(satellite, target)
            case PipelineEventType.RUN_END | PipelineEventType.ERROR:
                self._release(satellite)
            case PipelineEventType.INTENT_PROGRESS:
                # The agent has written enough that Home Assistant starts speaking
                # before it's done. The satellite starts playing now, too.
                if data.get("tts_start_streaming") and (
                    tts_url := self._stream_url.pop(satellite, None)
                ):
                    self._stream(route, satellite, tts_url)
            case PipelineEventType.INTENT_END:
                output = self._intent_output[satellite] = data.get("intent_output")
                if (output or {}).get("continue_conversation"):
                    self._asking.add(satellite)
            case PipelineEventType.TTS_START:
                if data.get("acknowledge_override"):
                    self._acknowledged.add(satellite)
                else:
                    self._acknowledged.discard(satellite)
            case PipelineEventType.TTS_END:
                self._stream_url.pop(satellite, None)
                if satellite in self._streamed:
                    # Playing since the agent started writing.
                    self._streamed.discard(satellite)
                    self._intent_output.pop(satellite, None)
                    self._acknowledged.discard(satellite)
                    return
                tts_output = data.get("tts_output") or {}
                tts_url = self._speech_url(route, tts_output)
                self._check_format(route, satellite, tts_url)
                url = self._reply_url(
                    route,
                    satellite,
                    self._intent_output.pop(satellite, None),
                    tts_url,
                    acknowledged=satellite in self._acknowledged,
                )
                self._acknowledged.discard(satellite)
                if tts_url and url != self._absolute(tts_url):
                    self._mirror_on_satellite(satellite, tts_output.get("token"), url)
                self._play_reply(route, satellite, url)

    def _speech_url(self, route: Route, tts_output: dict[str, Any]) -> str | None:
        """Where the speaker gets the reply's speech."""
        token = tts_output.get("token")
        if not token:
            return tts_output.get("url")
        silent = route.silence and silence_stream(self.hass, token)
        if self._via_wav_view(route, token):
            return wav_path(token)
        return reply_path(token) if silent else tts_output.get("url")

    def _via_wav_view(self, route: Route, token: str) -> bool:
        return self._needs_wav(route) and via_wav(self.hass, token)

    def _needs_wav(self, route: Route) -> bool:
        return route.convert_to_wav or self.has_sonos(route)

    def _mirror_on_satellite(self, satellite: str, token: str | None, url: str | None) -> None:
        try:
            stream = tts.async_get_stream(self.hass, token) if token else None
        except KeyError:  # No text-to-speech set up.
            stream = None
        if stream is None:
            return
        path = local_file(self.hass, url) if url else None
        _LOGGER.debug("%s plays %s instead of the speech", satellite, path or "silence")
        # Like Home Assistant's own acknowledge sound, in the satellite's format.
        stream.async_override_result(path or SILENCE)

    def _stream(self, route: Route, satellite: str, tts_url: str) -> None:
        """Play the reply while the agent is still writing it, if the rules allow.

        The rules can't see the response yet. If one decides anyway, e.g. on the
        time of day, we wait for the response and let them decide as usual.
        """
        url = self._reply_url(route, satellite, None, tts_url, acknowledged=False)
        if url is None or url != self._absolute(tts_url):
            return
        self._check_format(route, satellite, tts_url)
        _LOGGER.debug("%s: the agent streams, playing its reply early", satellite)
        self._streamed.add(satellite)
        self._play_reply(route, satellite, url)

    def _play_reply(self, route: Route, satellite: str, url: str | None) -> None:
        if url is None:
            self._release(satellite)
            return
        for target in self._speakers(route):
            others = self._leave(target, satellite)
            self._run(self._replace_duck(route, target, url, others), "reply", target)

    @callback
    def expect_answer(self, satellite: str, expected: bool = True) -> bool:
        was_expected = satellite in self._asking
        if expected:
            self._asking.add(satellite)
        else:
            self._asking.discard(satellite)
        return was_expected

    @callback
    def handle_reply_finished(self, satellite: str) -> None:
        if satellite not in self._asking:
            return
        self._asking.discard(satellite)
        self._asked_at[satellite] = time.monotonic()
        route = self._by_satellite.get(satellite)
        if route is None or not route.duck:
            return
        self._stop_waiting(satellite)
        self._duck(route, satellite)

        @callback
        def give_up(_now: Any) -> None:
            if self._waiting.pop(satellite, None) is not None:
                self._release(satellite)

        self._waiting[satellite] = async_call_later(self.hass, ANSWER_WAIT, give_up)

    def _stop_waiting(self, satellite: str) -> bool:
        if (cancel := self._waiting.pop(satellite, None)) is None:
            return False
        cancel()
        return True

    @callback
    def handle_announcement(
        self, satellite: str, announcement: AssistSatelliteAnnouncement
    ) -> None:
        route = self._by_satellite.get(satellite)
        if route is None or not route.announcements:
            return
        now = time.monotonic()
        self._announced = {
            key: when
            for key, when in self._announced.items()
            if now - when < ANNOUNCEMENT_REPEAT_WINDOW
        }
        # Satellites may speak it in different voices, so the text identifies it.
        what = announcement.message or announcement.original_media_id
        targets = [t for t in self._speakers(route) if (t, what) not in self._announced]
        if not targets:
            return
        for target in targets:
            self._announced[(target, what)] = now
        media = announcement.media_id
        token = announcement.tts_token
        if not token and media and (stream := stream_for_url(self.hass, media)) is not None:
            token = stream.token
        if token or announcement.media_id_source == "tts":
            media = self._speech_url(route, {"token": token, "url": media})
            self._check_format(route, satellite, media)
        if media and (url := self._absolute(media)) is not None:
            for target in targets:
                self._run(self.announce(route, target, url), "announcement", target)

    @callback
    def quiet_announcement(
        self, satellite: str, announcement: AssistSatelliteAnnouncement
    ) -> AssistSatelliteAnnouncement:
        """What the satellite plays of an announcement we relay: a silent copy."""
        route = self._by_satellite.get(satellite)
        if route is None or not (route.announcements and route.silence and self.ffmpeg_ok):
            return announcement
        changes: dict[str, str | None] = {}
        tts_silent = announcement.media_id_source == "tts" and silence_stream(
            self.hass, announcement.tts_token
        )
        if not tts_silent and announcement.media_id:
            changes["media_id"] = self._absolute(silent_url(self.hass, announcement.media_id))
        if announcement.preannounce_media_id:
            changes["preannounce_media_id"] = self._absolute(
                silent_url(self.hass, announcement.preannounce_media_id)
            )
        return replace(announcement, **changes) if changes else announcement

    def _check_format(self, route: Route, satellite: str, tts_url: str | None) -> None:
        speakers = [t for t in self._speakers(route) if sonos.is_sonos(self.hass, t)]
        if not tts_url or not speakers:
            return
        target = ", ".join(speakers)
        issue_id = f"{ISSUE_REPLY_FORMAT}_{satellite}"
        extension = PurePosixPath(urlparse(tts_url).path).suffix.lower()
        if not extension or extension in SONOS_CLIP_FORMATS:
            self._bad_format.discard(satellite)
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        if satellite not in self._bad_format:
            self._bad_format.add(satellite)
            _LOGGER.warning(
                "%s got %s speech, which %s can't play as an announcement. See %s",
                satellite,
                extension,
                target,
                PE_DOCS_URL,
            )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            learn_more_url=PE_DOCS_URL,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_REPLY_FORMAT,
            translation_placeholders={
                "satellite": satellite,
                "target": target,
                "format": extension.removeprefix(".").upper(),
            },
        )

    def _duck(self, route: Route, satellite: str) -> None:
        for target in self._speakers(route):
            duckers = self._duckers.setdefault(target, set())
            others = bool(duckers - {satellite})
            duckers.add(satellite)
            if others:
                continue  # Ducked already, for another satellite.
            if sonos.is_sonos(self.hass, target):
                self._start_duck(route, target)
            else:
                self._lower_volume(target)

    def _leave(self, target: str, satellite: str) -> bool:
        """Take the satellite off the target's duckers, return whether others remain."""
        duckers = self._duckers.get(target, set())
        duckers.discard(satellite)
        if not duckers:
            self._duckers.pop(target, None)
        return bool(duckers)

    def _release(self, satellite: str, *targets: str) -> None:
        for target in targets or list(self._duckers):
            if satellite in self._duckers.get(target, ()) and not self._leave(target, satellite):
                self._run(self._clear_duck(target), "clear_duck", target)

    def _reply_url(
        self,
        route: Route,
        satellite: str,
        intent_output: dict[str, Any] | None,
        tts_url: str | None,
        *,
        acknowledged: bool,
        no_answer: bool = False,
    ) -> str | None:
        url = tts_url
        if rules := self.rules_for(route):
            values = variables(
                intent_output=intent_output,
                satellite=satellite,
                target=route.targets[0],
                tts_url=tts_url,
                sounds=self.sounds,
                acknowledged=acknowledged,
                no_answer=no_answer,
            )
            if (reply := decide(rules, values, self.sounds)) is not None:
                _LOGGER.debug("%s: rule %s plays %s", satellite, reply.rule, reply.url)
                url = reply.url
        return self._absolute(url) if url else None

    def _absolute(self, url: str) -> str | None:
        # HA hands out paths like /api/tts_proxy/<token>.mp3.
        if url.startswith(("http://", "https://")):
            return url
        try:
            base = get_url(self.hass, allow_internal=True, prefer_external=False)
        except NoURLAvailableError:
            _LOGGER.error("No Home Assistant URL configured, can't relay %s", url)
            return None
        return base.rstrip("/") + url

    def _run(self, coro: Coroutine[Any, Any, object], what: str, target: str) -> None:
        self.hass.async_create_background_task(coro, name=f"tts_relay.{what}[{target}]")

    async def announce(self, route: Route, target: str, url: str) -> str | None:
        """Return the ID of the Sonos clip this started, if any."""
        try:
            return await self._announce(route, target, url)
        except Exception:
            _LOGGER.exception("Playing %s on %s failed", url, target)
            return None

    async def _announce(self, route: Route, target: str, url: str) -> str | None:
        data: dict[str, Any] = {
            "entity_id": target,
            "announce": True,
            "media_content_id": url,
            "media_content_type": "music",
        }
        if route.volume is not None and sonos.is_sonos(self.hass, target):
            data["extra"] = {"volume": round(route.volume * 100)}
        elif self._is_music_assistant(target):
            # Music Assistant plays a chime before announcements by default.
            data["extra"] = {"use_pre_announce": False}
            if route.volume is not None:
                data["extra"]["announce_volume"] = round(route.volume * 100)
        async with self._lock(target):
            before = sonos.last_announce_id(self.hass, target)
            await self.hass.services.async_call("media_player", "play_media", data, blocking=True)
            clip_id = sonos.last_announce_id(self.hass, target)
        # Unchanged means the clip didn't start.
        return clip_id if clip_id != before else None

    async def speak(
        self, targets: list[str], message: str, pipeline: str | None, level: float | None
    ) -> None:
        targets = self._expand(targets)
        if not targets:
            _LOGGER.warning("No media player to speak on")
            return
        wav = any(self._needs_wav(self._speak_route(target)[0]) for target in targets)
        stream = speak.synthesize(self.hass, message, pipeline, wav)
        seconds = await speak.duration(self.hass, stream)
        if seconds is None:
            _LOGGER.warning("Can't tell how long the speech is, not waiting for it to end")
        results = await asyncio.gather(
            *(self._speak_on(target, stream, seconds, level) for target in targets),
            return_exceptions=True,
        )
        errors = []
        for target, result in zip(targets, results, strict=True):
            if isinstance(result, BaseException):
                _LOGGER.error("Speaking on %s failed: %s", target, result)
                errors.append(result)
        if errors:
            raise errors[0]

    def _speak_route(self, target: str, level: float | None = None) -> tuple[Route, bool]:
        route = next((r for r in self.routes.values() if target in self._speakers(r)), None)
        if route is not None:
            return route, True
        return Route(name=target, satellites=(), targets=(target,), volume=level), False

    async def _speak_on(
        self, target: str, stream: tts.ResultStream, seconds: float | None, level: float | None
    ) -> None:
        route, routed = self._speak_route(target, level)
        if self._via_wav_view(route, stream.token):
            url = self._absolute(wav_path(stream.token))
        else:
            url = self._absolute(stream.url)
        if url is None:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="no_url")
        async with (
            self._speaking.setdefault(target, asyncio.Lock()),
            self._volume_for_speech(route, target, routed),
        ):
            await self._announce(route, target, url)
            if seconds is not None:
                await asyncio.sleep(seconds)

    @asynccontextmanager
    async def _volume_for_speech(
        self, route: Route, target: str, routed: bool
    ) -> AsyncIterator[None]:
        state = self.hass.states.get(target)
        previous = state.attributes.get(ATTR_MEDIA_VOLUME_LEVEL) if state else None
        features = state.attributes.get(ATTR_SUPPORTED_FEATURES, 0) if state else 0
        if (
            routed
            or route.volume is None
            or previous is None
            or not features & MediaPlayerEntityFeature.VOLUME_SET
            or sonos.is_sonos(self.hass, target)
            or self._is_music_assistant(target)
        ):
            yield
            return
        await volume.set_volume(self.hass, target, route.volume)
        try:
            yield
        finally:
            await volume.set_volume(self.hass, target, previous)

    def _lock(self, target: str) -> AbstractAsyncContextManager[Any]:
        """One websocket call at a time per Sonos speaker.

        The speaker's websocket answers calls in order and aiohttp refuses a
        second concurrent receive(), so overlapping clip calls fail and leave
        the next call reading a stale answer.
        """
        if not sonos.is_sonos(self.hass, target):
            return nullcontext()
        return self._locks.setdefault(target, asyncio.Lock())

    def _is_music_assistant(self, entity_id: str) -> bool:
        entry = er.async_get(self.hass).async_get(entity_id)
        return entry is not None and entry.platform == "music_assistant"

    def _start_duck(self, route: Route, target: str) -> None:
        previous = self._ducks.pop(target, None)
        old = self.live.detach(target)

        async def play() -> list[str]:
            await self._end_duck(target, previous, old)
            if (url := self._absolute(DUCK_URL_PATH)) is None:
                return []
            clip = await self.announce(route, target, url)
            return [clip] if clip else []

        self._ducks[target] = self.hass.async_create_background_task(
            play(), name=f"tts_relay.duck[{target}]"
        )

    def _live(self, route: Route, target: str) -> bool:
        return route.live_duck and route.duck and sonos.is_sonos(self.hass, target)

    def _wait_for_reply(self, route: Route, target: str, satellite: str) -> None:
        if self.live.waiting(target) is not None or self._duckers.get(target, set()) - {satellite}:
            return
        waiting = self.live.start(target)
        if (url := self._absolute(waiting.path)) is None:
            self.live.end(target)
            return
        previous = self._ducks.get(target)

        async def play() -> list[str]:
            clips = await previous if previous is not None else []
            clip = await self.announce(route, target, url)
            waiting.announced()
            waiting.clip = clip
            return [*clips, clip] if clip else clips

        self._ducks[target] = self.hass.async_create_background_task(
            play(), name=f"tts_relay.waiting[{target}]"
        )

    def _lower_volume(self, target: str) -> None:
        if (hold := self._holds.get(target)) is not None:
            if not hold.restoring:
                return  # Ducked already.
            # Back down before the player reported the restore. It may still
            # report the ducked volume, so keep what to restore to.
            hold.restoring = False
        else:
            state = self.hass.states.get(target)
            if state is None or state.state != MediaPlayerState.PLAYING:
                return
            level = state.attributes.get(ATTR_MEDIA_VOLUME_LEVEL)
            features = state.attributes.get(ATTR_SUPPORTED_FEATURES, 0)
            if level is None or not features & MediaPlayerEntityFeature.VOLUME_SET:
                return
            hold = self._holds[target] = volume.Hold(self.hass, target, level)
        self._run(volume.set_volume(self.hass, target, hold.volume * DUCKED_VOLUME), "duck", target)

    async def _restore_volume(self, target: str) -> None:
        hold = self._holds.get(target)
        if hold is None or hold.restoring:
            return
        hold.restoring = True
        await volume.set_volume(self.hass, target, hold.volume)
        if hold.held:
            # A "quieter" right after reads the player's volume, so changes keep
            # going to the hold until the player reports the restored one.
            # Not waited for here, or the reply would wait too.
            self._run(self._end_hold(target, hold), "end_hold", target)
        elif self._holds.get(target) is hold:
            del self._holds[target]

    async def _end_hold(self, target: str, hold: volume.Hold) -> None:
        await hold.until_reported()
        if self._holds.get(target) is hold and hold.restoring:
            hold.release()
            del self._holds[target]

    async def _clear_duck(self, target: str) -> None:
        task = self._ducks.pop(target, None)
        waiting = self.live.detach(target)
        await self._restore_volume(target)
        await self._end_duck(target, task, waiting)

    async def _end_duck(
        self,
        target: str,
        task: asyncio.Task[list[str]] | None,
        waiting: Waiting | None,
        last: str | None = None,
    ) -> None:
        # A short command can end before Sonos has started the clips. Waiting
        # gets their IDs, so the cancel can't miss them.
        clips = list(await task) if task is not None else []
        if last and last not in clips:
            clips.append(last)
        if waiting is not None and waiting.fetched_at is not None and waiting.over:
            clips = [clip for clip in clips if clip != waiting.clip]
        await self._cancel(target, clips)
        if waiting is not None:
            self.live.drop(waiting)

    async def _replace_duck(
        self, route: Route, target: str, url: str, others: bool = False
    ) -> None:
        if not others and await self._join(target, url):
            return
        # Cancel first, or the reply would wait for the duck clip to end.
        # Other speakers get their volume back too, or the reply would be quiet.
        await self._clear_duck(target)
        await self.announce(route, target, url)
        if others and sonos.is_sonos(self.hass, target):
            # Another satellite is still listening.
            self._start_duck(route, target)

    async def _join(self, target: str, url: str) -> bool:
        waiting = self.live.waiting(target)
        task = self._ducks.get(target)
        if waiting is None or (audio := await self.live.audio(url)) is None:
            return False
        if not await waiting.play(audio):
            return self._ducks.get(target) is not task
        if self._ducks.get(target) is task:
            del self._ducks[target]
        return True

    async def _cancel(self, target: str, clips: list[str]) -> None:
        for clip_id in reversed(clips):
            async with self._lock(target):
                await sonos.cancel_clip(self.hass, target, clip_id)

    async def stop(self, entity_ids: list[str], announcements_only: bool = False) -> None:
        entity_ids = self._expand(entity_ids)
        if not entity_ids:
            _LOGGER.warning("No media player to stop")
            return
        ducks = {entity_id: self._ducks.pop(entity_id, None) for entity_id in entity_ids}
        waitings = {entity_id: self.live.detach(entity_id) for entity_id in entity_ids}
        for entity_id in entity_ids:
            self._duckers.pop(entity_id, None)
        try:
            if announcements_only:
                for entity_id in entity_ids:
                    await self._restore_volume(entity_id)
            else:
                await self.hass.services.async_call(
                    "media_player", "media_stop", {"entity_id": entity_ids}, blocking=True
                )
        finally:
            # On Sonos, a playing announcement survives media_stop.
            for entity_id, task in ducks.items():
                await self._end_duck(
                    entity_id,
                    task,
                    waitings[entity_id],
                    sonos.last_announce_id(self.hass, entity_id),
                )


def install() -> None:
    """Wrap the satellite entity, and the relative volume intent."""
    _wrap_pipeline_events()
    _wrap_announcements()
    _wrap_reply_finished()
    _wrap_conversation_starts()
    _wrap_tts_options()
    volume.install()


def _relay_for(entity: AssistSatelliteEntity) -> Relay | None:
    return entity.hass.data.get(DATA_RELAY) if entity.hass else None


def _wrap_pipeline_events() -> None:
    original: Callable[[Any, PipelineEvent], None] = (
        AssistSatelliteEntity._internal_on_pipeline_event
    )
    if getattr(original, "_tts_relay", False):
        return

    @wraps(original)
    def on_pipeline_event(self, event: PipelineEvent) -> None:
        if (relay := _relay_for(self)) is not None:
            try:
                relay.handle_event(self.entity_id, event)
            except Exception:
                _LOGGER.exception("Handling %s for %s failed", event.type, self.entity_id)
        original(self, event)

    on_pipeline_event._tts_relay = True  # type: ignore[attr-defined]
    AssistSatelliteEntity._internal_on_pipeline_event = on_pipeline_event


def _wrap_announcements() -> None:
    original: Callable[..., Coroutine[Any, Any, AssistSatelliteAnnouncement]] = (
        AssistSatelliteEntity._resolve_announcement_media_id
    )
    if getattr(original, "_tts_relay", False):
        return

    @wraps(original)
    async def resolve_announcement(self, *args: Any, **kwargs: Any) -> AssistSatelliteAnnouncement:
        announcement = await original(self, *args, **kwargs)
        # A satellite already announcing refuses this one right after.
        if (relay := _relay_for(self)) is None or self._is_announcing:
            return announcement
        try:
            # First, so the speaker knows where to find the real speech.
            quiet = relay.quiet_announcement(self.entity_id, announcement)
            relay.handle_announcement(self.entity_id, announcement)
            announcement = quiet
        except Exception:
            _LOGGER.exception("Relaying an announcement for %s failed", self.entity_id)
        return announcement

    resolve_announcement._tts_relay = True  # type: ignore[attr-defined]
    AssistSatelliteEntity._resolve_announcement_media_id = resolve_announcement


def _wrap_reply_finished() -> None:
    original: Callable[[Any], None] = AssistSatelliteEntity.tts_response_finished
    if getattr(original, "_tts_relay", False):
        return

    @wraps(original)
    def reply_finished(self) -> None:
        original(self)
        if (relay := _relay_for(self)) is not None:
            try:
                relay.handle_reply_finished(self.entity_id)
            except Exception:
                _LOGGER.exception("Handling the end of a reply for %s failed", self.entity_id)

    reply_finished._tts_relay = True  # type: ignore[attr-defined]
    AssistSatelliteEntity.tts_response_finished = reply_finished


def _wrap_tts_options() -> None:
    original = AssistSatelliteEntity.tts_options
    if getattr(original.fget, "_tts_relay", False):
        return

    @wraps(original.fget)
    def tts_options(self) -> dict[str, Any] | None:
        options = original.fget(self)
        relay = _relay_for(self)
        route = relay.route_for(self.entity_id) if relay is not None else None
        if route is None or not relay.has_sonos(route):
            return options
        return sonos.wav_options(options)

    tts_options._tts_relay = True  # type: ignore[attr-defined]
    AssistSatelliteEntity.tts_options = property(tts_options)


def _wrap_conversation_starts() -> None:
    for name in ("async_internal_start_conversation", "async_internal_ask_question"):
        original = getattr(AssistSatelliteEntity, name)
        if not getattr(original, "_tts_relay", False):
            setattr(AssistSatelliteEntity, name, _expecting_answer(original))


def _expecting_answer(
    original: Callable[..., Coroutine[Any, Any, Any]],
) -> Callable[..., Coroutine[Any, Any, Any]]:
    @wraps(original)
    async def start(self, *args: Any, **kwargs: Any) -> Any:
        relay = _relay_for(self)
        already = relay is not None and relay.expect_answer(self.entity_id)
        try:
            return await original(self, *args, **kwargs)
        except BaseException:
            if relay is not None and not already:
                relay.expect_answer(self.entity_id, expected=False)
            raise

    start._tts_relay = True  # type: ignore[attr-defined]
    return start
