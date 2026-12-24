from __future__ import annotations

import struct
from collections.abc import Iterator
from dataclasses import dataclass

RATE = 48000
CHANNELS = 2
UNKNOWN_SIZE = 0xFFFFFFFF
PCM_TAGS = (1, 0xFFFE)


class Unsupported(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Format:
    rate: int
    channels: int


def wav_header() -> bytes:
    unknown = struct.pack("<I", UNKNOWN_SIZE)
    block = CHANNELS * 2
    fmt = struct.pack("<HHIIHH", 1, CHANNELS, RATE, RATE * block, block, 16)
    return b"RIFF" + unknown + b"WAVEfmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + unknown


def _chunks(header: bytes) -> Iterator[tuple[bytes, int, int]]:
    position = 12
    while position + 8 <= len(header):
        name = header[position : position + 4]
        size = int.from_bytes(header[position + 4 : position + 8], "little")
        yield name, position + 8, size
        if name == b"data":
            return
        position += 8 + size + (size & 1)


def wav_data_start(header: bytes) -> int | None:
    """Where the samples begin, or None if the header isn't complete yet."""
    if len(header) < 12:
        return None
    if header[:4] != b"RIFF" or header[8:12] != b"WAVE":
        return 0  # Raw samples.
    return next((start for name, start, _ in _chunks(header) if name == b"data"), None)


def _wav_format(header: bytes) -> Format:
    if header[:4] != b"RIFF" or header[8:12] != b"WAVE":
        raise Unsupported("not a WAV")
    for name, start, size in _chunks(header):
        if name == b"fmt " and size >= 16:
            tag, channels, rate, _, _, bits = struct.unpack("<HHIIHH", header[start : start + 16])
            if tag not in PCM_TAGS or bits != 16:
                raise Unsupported(f"WAV format {tag} with {bits} bits")
            return Format(rate, channels)
    raise Unsupported("WAV without a format")


class Converter:
    def __init__(self, source: Format | None = None) -> None:
        self._format = source
        self._pending = b""
        self._last: list[int | None] = [None, None]
        if source is not None:
            self._check(source)

    @property
    def ready(self) -> bool:
        return self._format is not None

    @staticmethod
    def _check(source: Format) -> None:
        if source.channels not in (1, 2) or source.rate <= 0 or RATE % source.rate:
            raise Unsupported(f"{source.channels} channels at {source.rate} Hz")

    def feed(self, data: bytes) -> bytes:
        if self._format is None:
            self._pending += data
            start = wav_data_start(self._pending)
            if start is None:
                return b""
            if start == 0:
                raise Unsupported("not a WAV")
            self._format = _wav_format(self._pending[:start])
            self._check(self._format)
            data, self._pending = self._pending[start:], b""
        return self._convert(data)

    def _convert(self, data: bytes) -> bytes:
        assert self._format is not None
        channels = self._format.channels
        data = self._pending + data
        usable = len(data) - len(data) % (2 * channels)
        self._pending = data[usable:]
        samples = struct.unpack(f"<{usable // 2}h", data[:usable])
        left = self._upsample(0, samples[0::channels])
        right = self._upsample(1, samples[1::channels]) if channels == 2 else left
        out = [0] * (2 * len(left))
        out[0::2] = left
        out[1::2] = right
        return struct.pack(f"<{len(out)}h", *out)

    def _upsample(self, channel: int, samples: tuple[int, ...]) -> list[int]:
        assert self._format is not None
        factor = RATE // self._format.rate
        if not samples:
            return []
        previous = self._last[channel]
        self._last[channel] = samples[-1]
        if factor == 1:
            return list(samples)
        if previous is None:
            previous = samples[0]
        out: list[int] = []
        for current in samples:
            step = current - previous
            out.extend(previous + step * k // factor for k in range(1, factor + 1))
            previous = current
        return out
