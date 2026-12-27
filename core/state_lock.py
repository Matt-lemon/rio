"""Private file serialization; the lock never grants execution authority."""
from contextlib import contextmanager
import errno
import os
import stat
import time


def _private_lock_info(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0)
            or (hasattr(os, 'getuid') and (info.st_uid != os.getuid() or info.st_mode & 0o077))):
        raise ValueError('PRIVATE_LOCK_REQUIRED')


def _check_same_lock(path, info):
    other = path.lstat()
    _private_lock_info(other)
    if (info.st_dev, info.st_ino) != (other.st_dev, other.st_ino):
        raise ValueError('PRIVATE_LOCK_REQUIRED')


def private_file_lock(path, *, timeout=30):
    """Use the same non-replaced lock inode across writers."""
    @contextmanager
    def locked():
        lock_path = path
        try:
            _private_lock_info(lock_path.lstat())
        except FileNotFoundError:
            pass
        flags = (os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
                 | getattr(os, 'O_NONBLOCK', 0))
        fd = os.open(lock_path, flags, 0o600)
        try:
            info = os.fstat(fd)
            _private_lock_info(info)
            _check_same_lock(lock_path, info)
            if os.name == 'nt':
                import msvcrt
                # Lock a single byte from offset zero; no truncation or
                # unbounded retry on persistent access errors.
                if info.st_size == 0:
                    os.write(fd, b'\0')
                deadline = time.monotonic() + timeout
                while True:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        break
                    except OSError as error:
                        if error.errno not in {errno.EACCES, errno.EAGAIN, getattr(errno, 'EDEADLK', -1)}:
                            raise
                        if time.monotonic() >= deadline:
                            raise TimeoutError('SESSION_LOCK_TIMEOUT') from error
                        time.sleep(0.02)
                try:
                    _check_same_lock(lock_path, os.fstat(fd))
                    yield
                finally:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                deadline = time.monotonic() + timeout
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError as error:
                        if time.monotonic() >= deadline:
                            raise TimeoutError('SESSION_LOCK_TIMEOUT') from error
                        time.sleep(0.02)
                try:
                    _check_same_lock(lock_path, os.fstat(fd))
                    yield
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    return locked()
