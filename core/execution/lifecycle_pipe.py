"""Bounded, single-flight transport for a Store's private lifecycle child."""
from contextlib import ExitStack
from queue import Empty, Queue, SimpleQueue
import struct
import subprocess
import threading
import time


_FLAG = '--lifecycle-stream-v1'
_HEADER = struct.Struct('<QI')
_RESPONSE_MAX = 1023  # one-shot 1024 less its newline


def _read(stream, size):
    data = bytearray()
    while len(data) < size:
        part = stream.read(size - len(data))
        if not part:
            raise ValueError('truncated lifecycle frame')
        data += part
    return data


def _exchange(process, work):
    # Blocking anonymous Windows pipes have no select(); the owning caller
    # waits with a deadline covering both the write and the read.
    with process.stdin, process.stdout:
        while (item := work.get()) is not None:
            sequence, wire, reply = item
            try:
                frame = memoryview(_HEADER.pack(sequence, len(wire)) + wire)
                while frame:
                    written = process.stdin.write(frame)
                    if not written:
                        raise ValueError('short lifecycle write')
                    frame = frame[written:]
                number, size = _HEADER.unpack(_read(process.stdout, _HEADER.size))
                if number != sequence or not 0 < size <= _RESPONSE_MAX:
                    raise ValueError('invalid lifecycle frame')
                reply.put(bytes(_read(process.stdout, size)))
            except (OSError, ValueError) as exc:
                reply.put(exc)
                return
            del item, wire, frame, reply


class LifecyclePipe:
    def __init__(self, command, job, *, timeout=3):
        self._command = command  # validates and pins the image on every launch
        self._job = job          # kills the helper even if the Core dies
        self._timeout = timeout
        self._lock = threading.Lock()
        self._closed = False
        self._process = None
        self._thread = None
        self._work = None
        self._resources = ExitStack()
        self._sequence = 0

    def _start(self):
        binary, cwd, env = self._resources.enter_context(self._command())
        attach = self._resources.enter_context(self._job())
        self._process = subprocess.Popen([str(binary), _FLAG], cwd=cwd, env=env,
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, close_fds=True, bufsize=0)
        # No frame is sent before assignment. If Core dies before assignment,
        # stdin closes and the reviewed helper exits without any work.
        attach(self._process.pid)
        self._work = SimpleQueue()  # at most one exchange, plus a stop marker
        self._thread = threading.Thread(target=_exchange, args=(self._process, self._work), daemon=True)
        try:
            self._thread.start()
        except RuntimeError as exc:
            self._thread = None
            raise OSError('lifecycle I/O could not start') from exc
        self._sequence = 0

    def _discard(self):
        try:
            try:
                if self._process is not None:
                    # Terminate the pure planner (also on normal Store close).
                    # No helper or stale pipe may carry into a new generation.
                    if self._work is not None:
                        self._work.put(None)
                    self._process.kill()
                    self._process.wait(timeout=3)
                    if self._thread is not None and self._thread.ident is not None:
                        self._thread.join(timeout=3)
                        if self._thread.is_alive():
                            raise ValueError('lifecycle I/O did not stop')
            finally:
                try:
                    # Do not close a pipe from under a blocked I/O thread. If
                    # termination failed, closing the job below also kills the
                    # assigned child and lets the thread release its streams.
                    if self._process is not None and self._thread is None:
                        try:
                            self._process.stdin.close()
                        finally:
                            self._process.stdout.close()
                finally:
                    self._process = self._thread = self._work = None
                    self._resources.close()
        except BaseException:
            self._closed = True  # cleanup unconfirmed: never launch another child
            raise

    def request(self, wire, decode):
        if not 0 < len(wire) <= 16384:
            raise ValueError('invalid lifecycle request size')
        deadline = time.monotonic() + self._timeout
        timeout = subprocess.TimeoutExpired(_FLAG, self._timeout)
        if not self._lock.acquire(timeout=self._timeout):
            raise timeout  # do not disturb the request that owns the pipe
        try:
            if self._closed:
                raise ValueError('lifecycle transport closed')
            try:
                if self._process is None:
                    self._start()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise timeout
                self._sequence += 1
                reply = Queue(maxsize=1)
                self._work.put((self._sequence, wire, reply))
                try:
                    raw = reply.get(timeout=remaining)
                except Empty:
                    raise timeout from None
                if isinstance(raw, Exception):
                    raise raw
                result = decode(raw)  # validate the response before reusing the pipe
                if time.monotonic() >= deadline:
                    raise timeout
                return result
            except BaseException:
                self._discard()
                raise  # never replay: only a later caller may launch a fresh child
        finally:
            self._lock.release()

    def close(self):
        with self._lock:
            self._closed = True
            self._discard()
