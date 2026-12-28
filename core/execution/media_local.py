"""Bridge-owned private file access for explicitly reviewed local media calls."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import struct
import wave

from . import media_commands as commands, media_formats as formats
from .types import ToolResult, encoded, fingerprint, spec


MAX_WAV = 12 * 1024**2
MAX_BMP = 13 * 1024**2
MAX_SRT = 1024**2
DIR = 'local-media'
NUM = {'type': 'integer', 'minimum': 0}
TOKEN, DIGEST, KEY = ({'type': 'string', 'minLength': low, 'maxLength': high}
                      for low, high in ((32, 32), (64, 64), (36, 50)))
MESSAGES = {
    'MEDIA_INPUT_CHANGED': '승인한 입력의 내용이 달라 처리하지 않았어.',
    'MEDIA_FORMAT': '지원하지 않거나 손상된 로컬 미디어 형식이야.',
    'MEDIA_TIMELINE_UNSUPPORTED': '시작 시간이 같거나 역순이거나, 유효하지 않은 자막 구간이라 고치지 않았어.',
    'MEDIA_OUTPUT_INVALID': '사본과 승인된 결과가 일치하는지 확인하지 못했어.',
    'MEDIA_NOT_AVAILABLE': '이 세션에 허용된 로컬 파일 또는 결과를 확인하지 못했어.',
    'MEDIA_NOT_APPROVED': '이 실행에 일치하는 일회 승인 기록이 없어.',
}


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


@contextmanager
def directory(root, project, session):
    if not re.fullmatch(commands.TOKEN, session):
        raise ValueError('MEDIA_NOT_AVAILABLE')
    # Project is already validated by Store; hashing it also avoids case
    # aliases/colons and keeps human identifiers out of filenames.
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in (None, DIR, fingerprint(project), session):
            if part is not None:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError('MEDIA_NOT_AVAILABLE')
        yield fd
    finally:
        os.close(fd)


def read_at(fd, name, limit):
    def allowed(info):
        return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid()
                and not info.st_mode & 0o077 and 1 <= info.st_size <= limit)

    def identity(info):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    named = os.stat(name, dir_fd=fd, follow_symlinks=False)
    if not allowed(named):
        raise ValueError('MEDIA_NOT_AVAILABLE')
    file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(file, 'rb') as stream:
        before = os.fstat(stream.fileno())
        if not allowed(before) or identity(named) != identity(before):
            raise ValueError('MEDIA_NOT_AVAILABLE')
        raw = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
        selected = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if len(raw) != before.st_size or identity(before) != identity(after) or identity(after) != identity(selected):
            raise ValueError('MEDIA_INPUT_CHANGED')
        return raw


def output_name(key):
    if not re.fullmatch(commands.KEY, key):
        raise ValueError('MEDIA_NOT_AVAILABLE')
    return 'out-' + key + '.srt'


def published(fd, name, raw, recheck):
    """Publish once, without replacing a destination, only after rechecking input."""
    stage = '.stage-' + secrets.token_hex(16)
    file = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    try:
        with os.fdopen(file, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        recheck()
        os.link(stage, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
    finally:
        os.unlink(stage, dir_fd=fd)
    os.fsync(fd)


class Media:
    def __init__(self, store):
        self.store = store

    def admitted(self, name, args, key, claim):
        # The generic plugin dispatch isn't an authority. Bind the currently
        # attempted Bridge call to a consumed, exact approval in this project.
        row = self.store.row('''SELECT b.args,b.revision,i.request,i.canonical,i.digest,i.source
            FROM bridge_calls b JOIN themis_intents i ON i.id=b.request_id AND i.session=b.session_id
            JOIN tasks t ON t.id=b.task_id AND t.session_id=b.session_id
            JOIN calls c ON c.id=b.request_id AND c.task_id=t.id AND c.args=b.args AND c.revision=b.revision AND c.name=b.name
            WHERE b.request_id=? AND b.name=? AND b.session_id=? AND t.id=? AND t.project=?
              AND i.state='CONSUMED' AND c.phase='ATTEMPTED' AND c.state='IN_FLIGHT' ''',
            (key, name, claim['session_id'], claim['id'], self.store.project))
        if row is None or row['args'] != encoded(args):
            return False
        request, scope = json.loads(row['request']), json.loads(row['canonical'])
        return (request == {'op': 'call', 'request_id': key, 'name': name, 'args': args,
                            'session': claim['session_id'], 'revision': row['revision'],
                            'original_request': request.get('original_request')}
                and commands.parse(request.get('original_request')) == (name, args)
                and scope.get('media_project') == fingerprint(self.store.project)
                and scope.get('media_session') == claim['session_id']
                and scope.get('name') == name and scope.get('arguments') == args
                and scope.get('revision') == row['revision'] and scope.get('code_revision') == row['source']
                and scope.get('risk') == 'once' and scope.get('effect') == 'compute'
                and scope.get('origin') == {'path': 'core-bridge', 'user_uid': None}
                and row['digest'] == fingerprint({'request': request, 'canonical': scope}))

    def verify(self, fd, session, key):
        row = self.store.row('''SELECT c.result FROM bridge_calls b JOIN tasks t ON t.id=b.task_id
            JOIN calls c ON c.id=b.request_id AND c.task_id=t.id AND c.args=b.args AND c.name=b.name AND c.revision=b.revision
            WHERE b.session_id=? AND b.request_id=? AND b.name=? AND t.session_id=b.session_id AND t.project=?
                AND c.state='SUCCEEDED' AND c.phase='RESULT_CONFIRMED' ''',
            (session, key, commands.TOOLS['repair'], self.store.project))
        if not row:
            raise ValueError('MEDIA_NOT_AVAILABLE')
        result = json.loads(row['result'])
        evidence = result['evidence']
        if (result['request_id'] != key or result['status'] != 'SUCCEEDED'
                or result['confirmation'] != 'LOCAL_COPY_REREAD' or evidence['copy_id'] != key):
            raise ValueError('MEDIA_OUTPUT_INVALID')
        raw = read_at(fd, output_name(key), MAX_SRT)
        _, cues = formats.srt_cues(raw)
        if sha(raw) != evidence['output_sha256'] or len(cues) != evidence['segments'] or formats.overlaps(cues):
            raise ValueError('MEDIA_OUTPUT_INVALID')
        return {'copy_id': key, 'output_sha256': sha(raw), 'segments': len(cues), 'overlaps_after': 0}

    def run(self, action, args, key, claim):
        session = claim['session_id']
        published_or_uncertain = False
        try:
            if not self.admitted(commands.TOOLS[action], args, key, claim):
                raise ValueError('MEDIA_NOT_APPROVED')
            with directory(self.store.root, self.store.project, session) as fd:
                if action == 'verify':
                    evidence = self.verify(fd, session, args['repair_id'])
                    return ToolResult('OBSERVED', '같은 자막 사본을 다시 읽어 확인했어. 겹침 0개.',
                                      evidence, key, 'LOCAL_COPY_REREAD')
                ext, limit = {'audio': ('.wav', MAX_WAV), 'screen': ('.bmp', MAX_BMP), 'repair': ('.srt', MAX_SRT)}[action]
                filename = args['slot'] + ext

                def approved_bytes():
                    raw = read_at(fd, filename, limit)
                    if sha(raw) != args['input_sha256']:
                        raise ValueError('MEDIA_INPUT_CHANGED')
                    return raw

                raw = approved_bytes()
                if action == 'audio':
                    e = formats.wav_levels(raw)
                    message = (f"WAV {e['duration_ms']}ms, {e['channels']}채널. 최대 진폭 {e['peak_pcm']}, "
                               f"RMS {e['rms_pcm']}, 최대치에 닿은 샘플 {e['clipped_samples']}개.")
                elif action == 'screen':
                    e = formats.bmp_bounds(raw)
                    message = (f"BMP {e['width']}×{e['height']}, 배경과 다른 픽셀 {e['changed_pixels']}개. "
                               f"경계 ({e['left']}, {e['top']})–({e['right_exclusive']}, {e['bottom_exclusive']}, 끝 제외).")
                else:
                    output, e = formats.repair_srt(raw)
                    name = output_name(key)
                    def checked_publish():
                        nonlocal published_or_uncertain
                        approved_bytes()
                        # From here on, even an I/O error may follow publication.
                        published_or_uncertain = True
                    published(fd, name, output, checked_publish)
                    reread = read_at(fd, name, MAX_SRT)
                    if reread != output or formats.overlaps(formats.srt_cues(reread)[1]):
                        raise ValueError('MEDIA_OUTPUT_INVALID')
                    e.update(copy_id=key, output_sha256=sha(reread), input_sha256=args['input_sha256'])
                    return ToolResult('SUCCEEDED', f"자막 {e['segments']}개, 겹침 {e['overlaps_before']}→0개. 사본을 다시 읽어 확인했어. 사본 ID {key}.",
                                      e, key, 'LOCAL_COPY_REREAD')
                return ToolResult('OBSERVED', message, {**e, 'input_sha256': args['input_sha256']}, key, 'LOCAL_BYTES_OBSERVED')
        except (OSError, ValueError, struct.error, EOFError, wave.Error, OverflowError) as error:
            code = str(error) if type(error) is ValueError and str(error) in MESSAGES else (
                'MEDIA_NOT_AVAILABLE' if isinstance(error, OSError) else 'MEDIA_FORMAT')
            if isinstance(error, FileExistsError) and published_or_uncertain:
                return ToolResult('FAILED', '같은 사본 ID가 이미 있어 덮어쓰지 않았어.', request_id=key, code='MEDIA_OUTPUT_EXISTS')
            if published_or_uncertain:
                return ToolResult('UNKNOWN', '사본 생성 뒤 검증이 미확정이야. 같은 작업을 다시 실행하지 않을게.',
                                  request_id=key, code='MEDIA_OUTPUT_UNCONFIRMED')
            return ToolResult('FAILED', MESSAGES[code], request_id=key, code=code)


def registrations(store):
    from functools import partial
    media = Media(store)
    artifact = fingerprint({p.name: sha(p.read_bytes()) for p in
                            (Path(__file__), Path(formats.__file__), Path(commands.__file__))})
    definitions = {
        'audio': ('로컬 WAV의 음량·피크·클리핑 샘플을 분석한다.', dict.fromkeys(
            ('sample_rate_hz', 'channels', 'frames', 'duration_ms', 'peak_pcm', 'rms_pcm', 'clipped_samples', 'zero_samples'), NUM)),
        'screen': ('로컬 BMP의 크기와 배경 이외 픽셀 영역을 확인한다.', dict.fromkeys(
            ('width', 'height', 'changed_pixels', 'left', 'top', 'right_exclusive', 'bottom_exclusive'), NUM)),
        'repair': ('로컬 SRT의 겹치는 끝 시각만 줄이고 사본 하나를 검증한다.',
                   {**dict.fromkeys(('segments', 'overlaps_before', 'overlaps_after', 'changed_ends'), NUM),
                    'copy_id': KEY, 'output_sha256': DIGEST}),
        'verify': ('같은 세션의 확인된 자막 사본을 다시 읽고 원장과 대조한다.',
                   {'segments': NUM, 'overlaps_after': NUM, 'copy_id': KEY, 'output_sha256': DIGEST}),
    }
    for action, (description, evidence) in definitions.items():
        args = {'repair_id': KEY} if action == 'verify' else {'slot': TOKEN, 'input_sha256': DIGEST}
        if action != 'verify':
            evidence['input_sha256'] = DIGEST
        yield ({**spec(commands.TOOLS[action], description, 'compute', **args), 'version': '1.0.0',
                'artifact_sha256': artifact, 'result_evidence_schema': spec('', '', '', **evidence)['parameters']},
               partial(media.run, action))
