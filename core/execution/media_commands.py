"""Strict local-only command vocabulary; no host paths in Core/Bridge inputs."""
import re

TOOLS = {
    'audio': 'plugin.media.wav_levels',
    'screen': 'plugin.media.bmp_bounds',
    'repair': 'plugin.media.srt_repair',
    'verify': 'plugin.media.srt_verify',
}
NAMES = frozenset(TOOLS.values())
KEY = r'[a-f0-9]{32}_[0-9]{1,12}_[0-9]{1,4}'
TOKEN = r'[a-f0-9]{32}'
DIGEST = r'[a-f0-9]{64}'
HELP = '로컬 미디어는 한 줄에 /local-media audio|screen|repair 입력ID SHA256 또는 /local-media verify 복구요청ID로 지정해. 경로와 내용은 보내지 마.'
DISABLED = '이 실행 경로에는 승인된 로컬 미디어 플러그인이 연결되지 않았어.'
NEW_REQUEST = '기존 로컬 미디어 요청은 바꾸거나 다시 실행하지 않아. 필요하면 기존 상태를 확인하고 새 명령으로 요청해.'


def intent(text):
    # Catch malformed commands and command lines in a paste before storing or
    # planning them. Also detect controls that safe_text might otherwise strip
    # into an executable command. Only parse() can admit the unmodified line.
    if not isinstance(text, str):
        return False
    visible = ''.join(c for c in text if c.isprintable() or c in '\r\n\t')
    return '/local-media' in visible.lower()


def parse(text):
    if not isinstance(text, str):
        return None
    match = re.fullmatch(r'/local-media (audio|screen|repair) (' + TOKEN + r') (' + DIGEST + r')', text)
    if match:
        action, slot, digest = match.groups()
        return TOOLS[action], {'slot': slot, 'input_sha256': digest}
    match = re.fullmatch(r'/local-media verify (' + KEY + r')', text)
    if match:
        return TOOLS['verify'], {'repair_id': match[1]}
    return None


def resolve(catalog, text):
    parsed = parse(text)
    if parsed is None:
        return {'kind': 'clarify', 'question': HELP}
    name, args = parsed
    if catalog.describe(name) is None:
        return {'kind': 'clarify', 'question': DISABLED}
    return {'kind': 'tool', 'name': name, 'arguments': args, 'explicit': True}
