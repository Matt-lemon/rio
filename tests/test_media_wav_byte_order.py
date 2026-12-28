from array import array
from io import BytesIO
import struct
import sys
from types import SimpleNamespace
import wave

import pytest

from core.execution import media_formats


SAMPLES = (-32768, 32767, 1000, 0)
LEVELS = {
    'channels': 1, 'sample_rate_hz': 8000, 'frames': 4, 'duration_ms': 0,
    'peak_pcm': 32768, 'rms_pcm': 23175, 'clipped_samples': 2, 'zero_samples': 1,
}


def pcm_wave():
    # RIFF uses little-endian bytes regardless of the host's wave writer.
    pcm = struct.pack('<4h', *SAMPLES)
    fmt = struct.pack('<HHIIHH', 1, 1, 8000, 16000, 2, 16)
    chunks = b'WAVEfmt ' + struct.pack('<I', len(fmt)) + fmt + b'data' + struct.pack('<I', len(pcm)) + pcm
    return b'RIFF' + struct.pack('<I', len(chunks)) + chunks


def assert_levels(byteorder):
    raw = pcm_wave()
    order = '<' if byteorder == 'little' else '>'
    with wave.open(BytesIO(raw), 'rb') as reader:
        assert reader.readframes(len(SAMPLES)) == struct.pack(order + '4h', *SAMPLES)
    assert media_formats.wav_levels(raw) == LEVELS


def test_wav_levels_with_native_wave_and_array():
    assert_levels(sys.byteorder)


@pytest.mark.parametrize('byteorder', ['little', 'big'])
def test_wav_levels_with_emulated_native_byte_order(monkeypatch, byteorder):
    def native_shorts(typecode, raw):
        assert typecode == 'h'
        values = array(typecode, raw)
        if byteorder != sys.byteorder:
            values.byteswap()
        return values

    # Keep wave's real parser and conversion branch, but have it target the
    # emulated order. Only emulate how the native array interprets those bytes.
    emulated_sys = SimpleNamespace(byteorder=byteorder)
    monkeypatch.setattr(wave, 'sys', emulated_sys)
    # Also set the module-local order for implementations that handle it twice.
    monkeypatch.setattr(media_formats, 'sys', emulated_sys, raising=False)
    monkeypatch.setattr(media_formats, 'array', native_shorts)
    assert_levels(byteorder)
