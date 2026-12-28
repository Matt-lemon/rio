"""The Core's checked state directory, SQLite file and persistent lock inode."""
from contextlib import contextmanager
import os
from pathlib import Path
import stat


def private_directory(path):
    """POSIX helper retained for the console and POSIX socket directory."""
    path = Path(path).absolute()
    if any(p.is_symlink() for p in [path, *path.parents]):
        raise ValueError('STATE_SYMLINK')
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = path.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('PRIVATE_STATE_REQUIRED')
    return path


@contextmanager
def state_root(path):
    if os.name == 'nt':
        from .windows_state import private_root
        with private_root(path) as root:
            yield root
    else:
        yield private_directory(path)


def _posix_file(path, error):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                or info.st_mode & 0o077):
            raise ValueError(error)
        return fd
    except BaseException:
        os.close(fd)
        raise


def prepare_database(root):
    if os.name == 'nt':
        from .windows_state import prepare_database as prepare_windows_database
        prepare_windows_database(root)
    else:
        os.close(_posix_file(root/'core.sqlite3', 'PRIVATE_DATABASE_REQUIRED'))


@contextmanager
def exclusive_lock(path, *, blocking=True):
    if os.name == 'nt':
        from .windows_state import exclusive_lock as windows_lock
        with windows_lock(path, blocking=blocking):
            yield
    else:
        import fcntl
        fd = _posix_file(path, 'PRIVATE_LOCK_REQUIRED')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            yield
        finally:
            os.close(fd)
