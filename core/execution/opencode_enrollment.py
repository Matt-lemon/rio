"""Explicit operating enrollment for the existing bounded local coding pilot.

Absence disables the pilot. A protected profile enrolls only the reviewed
Python total fixture, the installed CLI's digest and one exact local model ID.
It never accepts an arbitrary command, provider URL, workspace or validator.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat

from .coding import _private_directory
from .opencode_local import OpenCodeLocalRunner
from .store import private_directory

PROFILE = Path('/etc/rio-execution/coding-pilot.json')
PILOT = 'python-total-v1'
REQUEST = ('Python 합계 프로그램을 구현하라.\n'
           '정수 목록의 합을 반환하는 total 함수를 작성하고 테스트를 제출해 줘.')
VALIDATOR = b'''import unittest
from solution import total
class Fixture(unittest.TestCase):
    def test_positive(self): self.assertEqual(total([1,2,3]),6)
    def test_empty(self): self.assertEqual(total([]),0)
    def test_negative(self): self.assertEqual(total([-3,2]),-1)
'''
MAX_PROFILE = 4096


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('CODING_PILOT_PROFILE_INVALID')
        value[key] = item
    return value


def parse_profile(raw):
    try:
        if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_PROFILE:
            raise ValueError
        value = json.loads(raw, object_pairs_hook=_unique)
        if (not isinstance(value, dict)
                or set(value) != {'schema_version', 'pilot', 'binary_sha256', 'local_model_id'}
                or type(value['schema_version']) is not int or value['schema_version'] != 1
                or value['pilot'] != PILOT
                or not isinstance(value['binary_sha256'], str)
                or not re.fullmatch('[a-f0-9]{64}', value['binary_sha256'])
                or not isinstance(value['local_model_id'], str)
                or not 1 <= len(value['local_model_id']) <= 512
                or not value['local_model_id'].isprintable()
                or value['local_model_id'] != value['local_model_id'].strip()):
            raise ValueError
        return value
    except (UnicodeError, ValueError, TypeError):
        raise ValueError('CODING_PILOT_PROFILE_INVALID') from None


def read_profile(path):
    path = Path(path)
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    for parent in path.parents:
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('CODING_PILOT_PROFILE_UNPROTECTED')
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise ValueError('CODING_PILOT_PROFILE_UNPROTECTED') from None
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or info.st_mode & 0o022 or info.st_nlink != 1 or not 0 < info.st_size <= MAX_PROFILE):
            raise ValueError('CODING_PILOT_PROFILE_UNPROTECTED')
        return parse_profile(stream.read(MAX_PROFILE + 1))


def operating_pilot(state_root, *, require_approval, home, profile_path=PROFILE):
    profile = read_profile(profile_path)
    if profile is None:
        return None, None
    if not require_approval:
        raise ValueError('OPENCODE_EXPLICIT_APPROVAL_REQUIRED')
    # This is the installed native CLI, not a configurable shell command.
    binary = Path(home) / '.local/bin/opencode'
    if binary.is_symlink() or not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError('OPENCODE_PIN_INVALID')
    runner = OpenCodeLocalRunner(binary=binary,
                                 expected_sha256=profile['binary_sha256'],
                                 approved_request=REQUEST, validator=VALIDATOR,
                                 local_model_id=profile['local_model_id'])
    # The ordinary Bridge ledger initializes this directory only inside
    # serve(); enrollment runs before serve() on a fresh installation.
    root = _private_directory(private_directory(state_root))
    jobs = root / 'opencode-pilot-jobs'
    jobs.mkdir(mode=0o700, exist_ok=True)
    return runner, _private_directory(jobs)
