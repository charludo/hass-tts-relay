from __future__ import annotations

import io
import logging

import mutagen
from homeassistant.components import tts
from homeassistant.components.assist_pipeline import (
    Pipeline,
    async_get_pipeline,
    async_get_pipelines,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from . import sonos
from .const import DOMAIN
from .silence import SilenceError, ffmpeg_ok, seconds_of

_LOGGER = logging.getLogger(__name__)


def resolve_pipeline(hass: HomeAssistant, pipeline: str | None) -> Pipeline:
    if "assist_pipeline" not in hass.config.components:
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="no_assist_pipeline")
    if pipeline is None:
        return async_get_pipeline(hass)
    for candidate in async_get_pipelines(hass):
        if pipeline in (candidate.id, candidate.name):
            return candidate
    raise HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="pipeline_not_found",
        translation_placeholders={"pipeline": pipeline},
    )


def synthesize(
    hass: HomeAssistant, message: str, pipeline: str | None, for_sonos: bool
) -> tts.ResultStream:
    resolved = resolve_pipeline(hass, pipeline)
    engine = tts.async_resolve_engine(hass, resolved.tts_engine)
    if engine is None:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="no_tts_engine",
            translation_placeholders={"pipeline": resolved.name},
        )
    options = {} if resolved.tts_voice is None else {tts.ATTR_VOICE: resolved.tts_voice}
    if for_sonos:
        options = sonos.wav_options(options)
    stream = tts.async_create_stream(
        hass, engine=engine, language=resolved.tts_language, options=options
    )
    stream.async_set_message(message)
    return stream


async def duration(hass: HomeAssistant, stream: tts.ResultStream) -> float | None:
    audio = b"".join([chunk async for chunk in stream.async_stream_result()])
    if ffmpeg_ok(hass):
        try:
            return await seconds_of(hass, audio, stream.extension)
        except SilenceError as err:
            _LOGGER.debug("Can't decode the speech to time it: %s", err)
    try:
        file = mutagen.File(io.BytesIO(audio))
    except mutagen.MutagenError:
        return None
    return file.info.length if file is not None else None
