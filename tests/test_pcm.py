import struct

import pytest

from custom_components.tts_relay import pcm


def wav(
    samples: list[int], rate: int = 24000, channels: int = 1, *, size: int = 0, bits: int = 16
) -> bytes:
    block = bits // 8 * channels
    fmt = struct.pack("<HHIIHH", 1, channels, rate, rate * block, block, bits)
    return (
        b"RIFF" + struct.pack("<I", size) + b"WAVEfmt " + struct.pack("<I", 16) + fmt
        + b"data" + struct.pack("<I", size) + struct.pack(f"<{len(samples)}h", *samples)
    )  # fmt: skip


def unpack(data: bytes) -> list[int]:
    return list(struct.unpack(f"<{len(data) // 2}h", data))


def convert(data: bytes, chunk: int | None = None) -> list[int]:
    converter = pcm.Converter()
    step = chunk or len(data)
    return unpack(b"".join(converter.feed(data[i : i + step]) for i in range(0, len(data), step)))


def test_the_header_is_48_khz_stereo_16_bit_of_unknown_length():
    header = pcm.wav_header()
    assert len(header) == 44
    assert header[:4] == b"RIFF" and header[8:16] == b"WAVEfmt "
    assert struct.unpack("<IHHIIHH", header[16:36]) == (16, 1, 2, 48000, 192000, 4, 16)
    assert header[36:40] == b"data"
    assert header[4:8] == header[40:44] == b"\xff\xff\xff\xff"


def test_a_wav_whose_header_claims_no_samples_converts_all_of_them():
    assert convert(wav([100, 200], size=0)) == [100, 100, 100, 100, 150, 150, 200, 200]
    assert convert(wav([100, 200], size=0xFFFFFFFF)) == convert(wav([100, 200], size=4))


def test_factor_two_interpolates_between_the_samples_and_duplicates_mono():
    assert convert(wav([100, 200, 0])) == [100, 100, 100, 100, 150, 150, 200, 200, 100, 100, 0, 0]


def test_factor_three_puts_two_samples_between_each_pair():
    out = convert(wav([0, 30, 0], rate=16000))
    assert out[0::2] == [0, 0, 0, 10, 20, 30, 20, 10, 0]
    assert out[1::2] == out[0::2]


def test_stereo_keeps_the_channels_apart():
    out = convert(wav([0, 100, 20, 200], channels=2))
    assert out[0::2] == [0, 0, 10, 20]
    assert out[1::2] == [100, 100, 150, 200]


def test_48_khz_input_is_only_widened():
    converter = pcm.Converter(pcm.Format(48000, 1))
    assert unpack(converter.feed(struct.pack("<3h", 1, 2, 3))) == [1, 1, 2, 2, 3, 3]


@pytest.mark.parametrize("chunk", [1, 2, 3, 5, 7, 45, 46, 47])
@pytest.mark.parametrize("channels", [1, 2])
def test_chunks_split_anywhere_give_the_same_samples(chunk, channels):
    samples = [(i * 997) % 20000 - 10000 for i in range(60 * channels)]
    data = wav(samples, rate=16000, channels=channels)
    assert convert(data, chunk) == convert(data)


def test_the_header_may_arrive_in_pieces_and_nothing_is_converted_before_its_end():
    converter = pcm.Converter()
    data = wav([1, 2])
    assert converter.feed(data[:20]) == b""
    assert not converter.ready
    assert converter.feed(data[20:44]) == b""
    assert converter.ready
    assert unpack(converter.feed(data[44:])) == [1, 1, 1, 1, 1, 1, 2, 2]


@pytest.mark.parametrize(
    "data",
    [
        wav([0], rate=44100),
        wav([0], rate=96000),
        wav([0], channels=3),
        wav([0], bits=24),
        wav([0], bits=8),
        b"not a wav at all, but long enough",
    ],
)
def test_audio_that_needs_a_decoder_is_refused(data):
    with pytest.raises(pcm.Unsupported):
        pcm.Converter().feed(data + bytes(8))


def test_a_told_rate_that_does_not_divide_48_khz_is_refused():
    with pytest.raises(pcm.Unsupported):
        pcm.Converter(pcm.Format(44100, 1))
