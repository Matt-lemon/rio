"""Windows local Core storage: private NTFS directory, pinned paths, byte locks.

Only imported on Windows. POSIX mode bits are not an ACL check on Windows.
"""
from contextlib import ExitStack, contextmanager
import ctypes as C
from ctypes import wintypes as W
import hashlib
from pathlib import Path
import re


kernel = C.WinDLL('kernel32', use_last_error=True)
security = C.WinDLL('advapi32', use_last_error=True)
P = C.POINTER
VP = C.c_void_p
DWORD = W.DWORD
HANDLE = W.HANDLE


def api(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.restype = result
    fn.argtypes = args
    return fn


class SecurityAttributes(C.Structure):
    _fields_ = [('size', DWORD), ('descriptor', VP), ('inherit', W.BOOL)]


class FileInfo(C.Structure):
    _fields_ = [('attributes', DWORD), ('created', W.FILETIME), ('accessed', W.FILETIME),
                ('written', W.FILETIME), ('volume', DWORD), ('size_high', DWORD),
                ('size_low', DWORD), ('links', DWORD), ('index_high', DWORD), ('index_low', DWORD)]


class Overlapped(C.Structure):
    _fields_ = [('internal', C.c_size_t), ('internal_high', C.c_size_t), ('offset', DWORD),
                ('offset_high', DWORD), ('event', HANDLE)]


class JobBasicLimits(C.Structure):
    _fields_ = [('process_time', C.c_int64), ('job_time', C.c_int64), ('flags', DWORD),
                ('min_working_set', C.c_size_t), ('max_working_set', C.c_size_t),
                ('active_processes', DWORD), ('affinity', C.c_size_t),
                ('priority', DWORD), ('scheduling', DWORD)]


class JobExtendedLimits(C.Structure):
    _fields_ = [('basic', JobBasicLimits), ('io_counters', C.c_uint64 * 6),
                ('process_memory', C.c_size_t), ('job_memory', C.c_size_t),
                ('peak_process_memory', C.c_size_t), ('peak_job_memory', C.c_size_t)]


close_handle = api(kernel, 'CloseHandle', W.BOOL, HANDLE)
local_free = api(kernel, 'LocalFree', VP, VP)
process_handle = api(kernel, 'GetCurrentProcess', HANDLE)
open_token = api(security, 'OpenProcessToken', W.BOOL, HANDLE, DWORD, P(HANDLE))
token_information = api(security, 'GetTokenInformation', W.BOOL, HANDLE, C.c_int, VP, DWORD, P(DWORD))
sid_string = api(security, 'ConvertSidToStringSidW', W.BOOL, VP, P(VP))
make_descriptor = api(security, 'ConvertStringSecurityDescriptorToSecurityDescriptorW', W.BOOL,
                      W.LPCWSTR, DWORD, P(VP), P(DWORD))
security_info = api(security, 'GetSecurityInfo', DWORD, HANDLE, C.c_int, DWORD,
                    P(VP), P(VP), P(VP), P(VP), P(VP))
descriptor_control = api(security, 'GetSecurityDescriptorControl', W.BOOL, VP, P(W.WORD), P(DWORD))
get_ace = api(security, 'GetAce', W.BOOL, VP, DWORD, P(VP))
create_directory = api(kernel, 'CreateDirectoryW', W.BOOL, W.LPCWSTR, P(SecurityAttributes))
create_file = api(kernel, 'CreateFileW', HANDLE, W.LPCWSTR, DWORD, DWORD, P(SecurityAttributes), DWORD, DWORD, HANDLE)
file_information = api(kernel, 'GetFileInformationByHandle', W.BOOL, HANDLE, P(FileInfo))
final_path = api(kernel, 'GetFinalPathNameByHandleW', DWORD, HANDLE, W.LPWSTR, DWORD, DWORD)
file_type = api(kernel, 'GetFileType', DWORD, HANDLE)
get_console_mode = api(kernel, 'GetConsoleMode', W.BOOL, HANDLE, P(DWORD))
drive_type = api(kernel, 'GetDriveTypeW', W.UINT, W.LPCWSTR)
volume_information = api(kernel, 'GetVolumeInformationW', W.BOOL, W.LPCWSTR, W.LPWSTR, DWORD,
                         P(DWORD), P(DWORD), P(DWORD), W.LPWSTR, DWORD)
lock_file = api(kernel, 'LockFileEx', W.BOOL, HANDLE, DWORD, DWORD, DWORD, DWORD, P(Overlapped))
unlock_file = api(kernel, 'UnlockFileEx', W.BOOL, HANDLE, DWORD, DWORD, DWORD, P(Overlapped))
system_directory = api(kernel, 'GetSystemDirectoryW', W.UINT, W.LPWSTR, W.UINT)
windows_directory = api(kernel, 'GetWindowsDirectoryW', W.UINT, W.LPWSTR, W.UINT)
create_job = api(kernel, 'CreateJobObjectW', HANDLE, P(SecurityAttributes), W.LPCWSTR)
set_job_info = api(kernel, 'SetInformationJobObject', W.BOOL, HANDLE, C.c_int, VP, DWORD)
open_process = api(kernel, 'OpenProcess', HANDLE, DWORD, W.BOOL, DWORD)
assign_job = api(kernel, 'AssignProcessToJobObject', W.BOOL, HANDLE, HANDLE)

INVALID_HANDLE = VP(-1).value
READ_CONTROL = 0x20000
READ_ATTRIBUTES = 0x80
GENERIC_RW = 0xC0000000
GENERIC_READ = 0x80000000
SHARE_READ_WRITE = 3  # Do not share deletion while validating or pinning.
OPEN_EXISTING = 3
OPEN_ALWAYS = 4
OPEN_NO_REPARSE = 0x02200000  # BACKUP_SEMANTICS | OPEN_REPARSE_POINT
DIRECTORY = 0x10
REPARSE_POINT = 0x400
SYSTEM = 'S-1-5-18'


def _check(ok):
    if not ok:
        raise C.WinError(C.get_last_error())


def _sid(pointer):
    text = VP()
    _check(sid_string(pointer, C.byref(text)))
    try:
        return C.wstring_at(text)
    finally:
        local_free(text)


def _user_sid():
    token, length = HANDLE(), DWORD()
    _check(open_token(process_handle(), 8, C.byref(token)))  # TOKEN_QUERY
    try:
        token_information(token, 1, None, 0, C.byref(length))  # TokenUser
        if not length.value or length.value > 65536:
            raise ValueError('WINDOWS_TOKEN_REQUIRED')
        data = C.create_string_buffer(length.value)
        _check(token_information(token, 1, data, length, C.byref(length)))
        return _sid(VP.from_buffer(data).value)  # first field of TOKEN_USER
    finally:
        close_handle(token)


def _private_acl(handle, user, *, protected=False):
    owner, dacl, descriptor = VP(), VP(), VP()
    result = security_info(handle, 1, 5, C.byref(owner), None, C.byref(dacl), None, C.byref(descriptor))
    if result:
        raise C.WinError(result)
    try:
        if not owner or not dacl or _sid(owner) != user:
            raise ValueError('PRIVATE_STATE_REQUIRED')
        control, revision = W.WORD(), DWORD()
        _check(descriptor_control(descriptor, C.byref(control), C.byref(revision)))
        if protected and not control.value & 0x1000:  # SE_DACL_PROTECTED
            raise ValueError('PRIVATE_STATE_REQUIRED')
        # ACL header: revision/reserved, size, ACE count, reserved.
        count = W.WORD.from_address(dacl.value + 4).value
        for idx in range(count):
            ace = VP()
            _check(get_ace(dacl, idx, C.byref(ace)))
            # Accept only simple ALLOW ACEs for the process user or SYSTEM.
            # Unknown object/callback/deny ACEs are never interpreted as safe.
            if C.c_ubyte.from_address(ace.value).value != 0 or _sid(ace.value + 8) not in {user, SYSTEM}:
                raise ValueError('PRIVATE_STATE_REQUIRED')
    finally:
        local_free(descriptor)


@contextmanager
def _opened(path, access, *, directory=False, create=False, share=SHARE_READ_WRITE):
    handle = create_file(str(path), access, share, None,
                         OPEN_ALWAYS if create else OPEN_EXISTING, OPEN_NO_REPARSE, None)
    if handle == INVALID_HANDLE:
        _check(False)
    try:
        info = FileInfo()
        _check(file_information(handle, C.byref(info)))
        if (info.attributes & REPARSE_POINT or bool(info.attributes & DIRECTORY) != directory
                or (not directory and info.links != 1)):
            raise ValueError('PRIVATE_STATE_REQUIRED')
        resolved = C.create_unicode_buffer(32768)
        length = final_path(handle, resolved, len(resolved), 0)
        if not 0 < length < len(resolved) or resolved.value.casefold() != ('\\\\?\\' + str(path)).casefold():
            raise ValueError('PRIVATE_STATE_REQUIRED')
        yield handle
    finally:
        close_handle(handle)


@contextmanager
def private_root(path, *, create=True):
    path = Path(path)
    if (not path.is_absolute() or not re.fullmatch(r'[A-Za-z]:\\', path.anchor) or path == Path(path.anchor)
            or any(part == '..' or part.endswith((' ', '.')) or ':' in part or Path(part).is_reserved()
                   for part in path.parts[1:])):
        raise ValueError('WINDOWS_LOCAL_STATE_PATH_REQUIRED')
    fs, flags = C.create_unicode_buffer(32), DWORD()
    if drive_type(path.anchor) != 3:  # DRIVE_FIXED, never UNC or mapped drives
        raise ValueError('WINDOWS_LOCAL_NTFS_REQUIRED')
    _check(volume_information(path.anchor, None, 0, None, None, C.byref(flags), fs, len(fs)))
    if fs.value != 'NTFS' or not flags.value & 8:  # FS_PERSISTENT_ACLS
        raise ValueError('WINDOWS_LOCAL_NTFS_REQUIRED')
    user = _user_sid()
    with ExitStack() as pinned:
        for parent in reversed(path.parents):
            pinned.enter_context(_opened(parent, READ_ATTRIBUTES, directory=True, share=1))
        if create:
            descriptor = VP()
            _check(make_descriptor(f'O:{user}D:P(A;OICI;FA;;;{user})(A;OICI;FA;;;SY)',
                                   1, C.byref(descriptor), None))
            try:
                attrs = SecurityAttributes(C.sizeof(SecurityAttributes), descriptor, False)
                if not create_directory(str(path), C.byref(attrs)) and C.get_last_error() != 183:
                    _check(False)  # ERROR_ALREADY_EXISTS still requires validation below
            finally:
                local_free(descriptor)
        handle = pinned.enter_context(_opened(path, READ_ATTRIBUTES | READ_CONTROL, directory=True, share=1))
        _private_acl(handle, user, protected=True)
        yield path


def require_stdio_handles(reader, writer):
    import msvcrt
    for stream in (reader, writer):
        handle = msvcrt.get_osfhandle(stream.fileno())
        mode = DWORD()
        if file_type(handle) != 3 and not get_console_mode(handle, C.byref(mode)):
            raise ValueError('WINDOWS_CORE_REQUIRES_PIPE_OR_CONSOLE')


@contextmanager
def lifecycle_executable(path, digest):
    path = Path(path)
    if (not path.is_absolute() or path.suffix.lower() != '.exe' or ':' in path.name
            or path.is_reserved() or not re.fullmatch(r'[a-f0-9]{64}', digest)):
        raise ValueError('WINDOWS_NATIVE_PIN_REQUIRED')
    # Lock out replacement AND writes until subprocess creation/execution ends.
    with private_root(path.parent, create=False), _opened(
            path, READ_CONTROL | GENERIC_READ, share=1) as handle:
        _private_acl(handle, _user_sid())
        with path.open('rb') as stream:
            raw = stream.read(8*1024*1024 + 1)
        if not 0 < len(raw) <= 8*1024*1024 or not raw.startswith(b'MZ') or hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError('WINDOWS_NATIVE_PIN_REQUIRED')
        system, windows = C.create_unicode_buffer(32768), C.create_unicode_buffer(32768)
        if not (0 < system_directory(system, len(system)) < len(system)
                and 0 < windows_directory(windows, len(windows)) < len(windows)):
            raise ValueError('WINDOWS_SYSTEM_DIRECTORY_REQUIRED')
        yield path, system.value, {'SystemRoot': windows.value, 'PATH': system.value}


@contextmanager
def lifecycle_job():
    # Unnamed, non-inheritable. Closing the Core's handle kills its helper,
    # including on a forced Core exit. A job assignment failure is fatal to
    # that generation; never allow an uncontained planner or child processes.
    job = create_job(None, None)
    _check(job)
    try:
        limits = JobExtendedLimits()
        limits.basic.flags = 0x2000 | 0x8  # KILL_ON_JOB_CLOSE | ACTIVE_PROCESS
        limits.basic.active_processes = 1
        _check(set_job_info(job, 9, C.byref(limits), C.sizeof(limits)))  # ExtendedLimitInformation

        def attach(pid):
            process = open_process(0x100 | 0x1, False, pid)  # SET_QUOTA | TERMINATE
            _check(process)
            try:
                _check(assign_job(job, process))
            finally:
                close_handle(process)

        yield attach
    finally:
        _check(close_handle(job))


def prepare_database(root):
    user = _user_sid()
    for suffix in ('', '-wal', '-shm', '-journal'):
        try:
            with _opened(root / ('core.sqlite3' + suffix), READ_ATTRIBUTES | READ_CONTROL | GENERIC_RW,
                         create=not suffix) as handle:
                _private_acl(handle, user)
        except FileNotFoundError:
            if not suffix:
                raise


@contextmanager
def exclusive_lock(path, *, blocking):
    with _opened(path, READ_ATTRIBUTES | READ_CONTROL | GENERIC_RW, create=True) as handle:
        _private_acl(handle, _user_sid())
        position = Overlapped()
        # Lock an exclusive byte at offset zero (also valid beyond EOF). No
        # truncation, no replacement, and the OS releases it on process death.
        ok = lock_file(handle, 2 if blocking else 3, 0, 1, 0, C.byref(position))
        if not ok and C.get_last_error() == 33:  # ERROR_LOCK_VIOLATION
            raise BlockingIOError('CORE_LOCK_HELD')
        _check(ok)
        try:
            yield
        finally:
            _check(unlock_file(handle, 0, 1, 0, C.byref(position)))
