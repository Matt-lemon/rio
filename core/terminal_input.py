"""Read a terminal paste as a single input without reinterpreting its lines."""
from __future__ import annotations

import sys

_START = "\x1b[200~"
_END = "\x1b[201~"
_readline_configured = False
_raw_terminal_input = False

# Shared with the console and the service; keep one authorization vocabulary.
APPROVAL_COMMANDS = frozenset({
    '/approvals', '/approve', '/confirm', '/deny', '/approval-status',
    '/approval-rules', '/revoke-approval',
})


def multiline_slash_commands(text: str) -> frozenset[str]:
    """Slash-prefixed lines in a multiline paste are data, not commands."""
    if "\n" not in text and "\r" not in text:
        return frozenset()
    return frozenset(
        line.split(None, 1)[0].lower() for line in text.splitlines()
        if line.lstrip().startswith('/')
    )


def normalize_user_input(text: str) -> str:
    """Trim single commands, but preserve whitespace in multiline code/text."""
    return text if "\n" in text or "\r" in text else text.strip()


def _configure_line_editing() -> bool:
    """Return whether a POSIX terminal needs the raw line-reader fallback."""
    global _readline_configured, _raw_terminal_input
    if (sys.platform == "win32" or not sys.stdin.isatty()
            or not sys.stdout.isatty()):
        return False
    if _readline_configured:
        return _raw_terminal_input
    try:
        import readline
        backend = getattr(readline, "backend", None)
        # Python <3.13 has no backend attribute. Its libedit wrapper
        # interprets GNU's binding differently and can discard paste markers.
        gnu = backend == "readline" or (
            backend is None and "gnu readline" in (readline.__doc__ or "").lower()
        )
        if gnu:
            readline.parse_and_bind("set enable-bracketed-paste on")
            if hasattr(readline, "set_auto_history"):
                readline.set_auto_history(False)
        else:
            _raw_terminal_input = True
    except (ImportError, OSError):
        _raw_terminal_input = True
    _readline_configured = True
    return _raw_terminal_input


def _read_raw_line(prompt: str) -> str:
    # Avoid the libedit input() hook. The terminal still provides canonical
    # line editing, and framed pastes remain literal input data.
    sys.stdout.write(prompt)
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        raise EOFError
    return line.removesuffix("\n")


def read_user_input(prompt: str = "You: ") -> str:
    raw = _configure_line_editing()
    if not raw:
        return _read_framed_input(input, prompt)
    # Request bracketed paste only during the input window and restore the
    # terminal even on EOF, KeyboardInterrupt or another read failure.
    sys.stdout.write("\x1b[?2004h")
    sys.stdout.flush()
    try:
        return _read_framed_input(_read_raw_line, prompt)
    finally:
        sys.stdout.write("\x1b[?2004l")
        sys.stdout.flush()


def _read_framed_input(reader, prompt: str) -> str:
    line = reader(prompt)
    # GNU readline returns the complete pasted buffer, without the markers.
    # A terminal without line editing can deliver a marker and individual
    # physical lines through input(). Collect the framed paste as one value.
    chunks: list[str] = []
    while _START in line:
        before, _, pasted = line.partition(_START)
        chunks.append(before)
        while _END not in pasted:
            # EOF or interrupt aborts the entire incomplete paste rather than
            # returning a partial user request. Accumulate in linear space.
            chunks.extend((pasted, "\n"))
            pasted = reader("")
        body, _, line = pasted.partition(_END)
        chunks.append(body)
    chunks.append(line)
    return "".join(chunks)
