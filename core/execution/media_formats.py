"""Bounded, standard-library-only processing of already authorized bytes."""
from array import array
from dataclasses import dataclass
import codecs
import heapq
from io import BytesIO
import math
import re
import struct
import wave


def wav_levels(raw):
    # Reject truncated RIFF containers as well as short decoded frame data.
    if (len(raw) < 12 or raw[:4] != b'RIFF' or raw[8:12]!=b'WAVE'
            or int.from_bytes(raw[4:8], 'little') != len(raw) - 8):
        raise ValueError('MEDIA_FORMAT')
    fmt, data_size, pos = None, None, 12
    while pos < len(raw):
        if pos+8 > len(raw):
            raise ValueError('MEDIA_FORMAT')
        tag, size = struct.unpack_from('<4sI', raw, pos)
        begin, pos = pos+8, pos+8+size+(size&1)
        if pos > len(raw):
            raise ValueError('MEDIA_FORMAT')
        if tag==b'fmt ':
            if fmt is not None or data_size is not None or size not in (16,18):
                raise ValueError('MEDIA_FORMAT')
            fmt = struct.unpack_from('<HHIIHH', raw, begin)
        elif tag==b'data':
            if data_size is not None or fmt is None:
                raise ValueError('MEDIA_FORMAT')
            data_size = size
    if fmt is None or data_size is None:
        raise ValueError('MEDIA_FORMAT')
    tag, ch, hz, byte_rate, align, bits = fmt
    if tag!=1 or ch not in (1,2) or bits!=16 or align!=2*ch or byte_rate!=hz*align or data_size%align:
        raise ValueError('MEDIA_FORMAT')
    with wave.open(BytesIO(raw), 'rb') as stream:
        channels, rate, count = stream.getnchannels(), stream.getframerate(), stream.getnframes()
        if (stream.getsampwidth() != 2 or channels not in (1, 2) or not 8000 <= rate <= 96000
                or not 1 <= count <= min(30 * rate, len(raw) // (2 * channels))):
            raise ValueError('MEDIA_FORMAT')
        # wave returns host-order PCM, which array reads in the same order.
        samples = array('h', stream.readframes(count))
        if len(samples) != count * channels:
            raise ValueError('MEDIA_FORMAT')
    return {'channels': channels, 'sample_rate_hz': rate, 'frames': count,
            'duration_ms': count * 1000 // rate, 'peak_pcm': max(map(abs, samples)),
            'rms_pcm': math.isqrt(sum(s * s for s in samples) // len(samples)),
            'clipped_samples': sum(s in (-32768, 32767) for s in samples),
            'zero_samples': samples.count(0)}


def bmp_bounds(raw):
    # Windows BITMAPINFOHEADER, RGB24, both row directions. No palettes,
    # codecs, profiles, compression or interpretation of textual metadata.
    if len(raw) < 54 or raw[:2] != b'BM':
        raise ValueError('MEDIA_FORMAT')
    size, reserved1, reserved2, offset = struct.unpack_from('<IHHI', raw, 2)
    dib, width, height, planes, bpp, compression, image = struct.unpack_from('<IiiHHII', raw, 14)
    if (size != len(raw) or reserved1 or reserved2 or offset != 54 or dib != 40
            or planes != 1 or bpp != 24 or compression or not 1 <= width <= 2048 or not 1 <= abs(height) <= 2048):
        raise ValueError('MEDIA_FORMAT')
    stride = (width * 3 + 3) & ~3
    rows = abs(height)
    if offset + stride * rows != size or image not in (0, stride * rows):
        raise ValueError('MEDIA_FORMAT')

    def row(y):
        return offset + stride * (rows - 1 - y if height > 0 else y)

    background = raw[row(0):row(0) + 3]
    left, top, right, bottom, count = width, rows, 0, 0, 0
    for y in range(rows):
        start = row(y)
        for x, pos in enumerate(range(start, start + width * 3, 3)):
            if raw[pos:pos + 3] != background:
                left, top, right, bottom = min(left, x), min(top, y), max(right, x + 1), y + 1
                count += 1
    return {'width': width, 'height': rows, 'changed_pixels': count,
            'left': left if count else 0, 'top': top if count else 0,
            'right_exclusive': right, 'bottom_exclusive': bottom}


STAMP = r'([0-9]{2,4}):([0-9]{2}):([0-9]{2}),([0-9]{3})'
TIMING = re.compile(r'(' + STAMP + r') --> (' + STAMP + r')')


@dataclass(frozen=True)
class Cue:
    start: int
    end: int
    end_from: int
    end_to: int
    hour_width: int


def milliseconds(parts):
    h, m, s, ms = map(int, parts)
    if m >= 60 or s >= 60:
        raise ValueError('MEDIA_FORMAT')
    return ((h * 60 + m) * 60 + s) * 1000 + ms


def srt_cues(raw):
    text = raw.decode('utf-8-sig')
    newline = '\r\n' if '\r\n' in text else '\n'
    if any(c in text.replace(newline, '') for c in '\r\n\x00'):
        raise ValueError('MEDIA_FORMAT')
    pos, line_index, cues = 0, 0, []
    for line in text.split(newline):
        if line == '':
            if line_index in (1, 2):
                raise ValueError('MEDIA_FORMAT')
            line_index = 0
        else:
            if line_index == 0 and not re.fullmatch(r'[0-9]{1,9}', line):
                raise ValueError('MEDIA_FORMAT')
            if line_index == 1:
                match = TIMING.fullmatch(line)
                if not match or len(cues) >= 4096:
                    raise ValueError('MEDIA_FORMAT')
                start, end = milliseconds(match.groups()[1:5]), milliseconds(match.groups()[6:10])
                if start >= end or (cues and start <= cues[-1].start):
                    raise ValueError('MEDIA_TIMELINE_UNSUPPORTED')
                cues.append(Cue(start, end, pos + match.start(6), pos + match.end(6), len(match[7])))
            line_index += 1
        pos += len(line) + len(newline)
    if not cues or line_index in (1, 2):
        raise ValueError('MEDIA_FORMAT')
    return text, cues


def overlaps(cues):
    # Same all-pairs semantics as the approved read-only SRT Registry tool.
    active, count = [], 0
    for cue in cues:
        while active and active[0] <= cue.start:
            heapq.heappop(active)
        count += len(active)
        heapq.heappush(active, cue.end)
    return count


def terminate_at(ms, width):
    seconds, ms = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f'{hours:0{width}d}:{minutes:02d}:{seconds:02d},{ms:03d}'


def repair_srt(raw):
    text, cues = srt_cues(raw)
    before = overlaps(cues)
    pieces, cursor, changed = [], 0, 0
    for cue, following in zip(cues, cues[1:]):
        if cue.end > following.start:
            pieces.extend((text[cursor:cue.end_from], terminate_at(following.start, cue.hour_width)))
            cursor = cue.end_to
            changed += 1
    pieces.append(text[cursor:])
    result = (codecs.BOM_UTF8 if raw.startswith(codecs.BOM_UTF8) else b'') + ''.join(pieces).encode('utf-8')
    _, reread = srt_cues(result)
    if len(reread) != len(cues) or overlaps(reread) != 0:
        raise ValueError('MEDIA_OUTPUT_INVALID')
    return result, {'segments': len(cues), 'overlaps_before': before, 'overlaps_after': 0, 'changed_ends': changed}
