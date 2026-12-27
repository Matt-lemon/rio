"""Read a terminal paste as a single input without reinterpreting its lines."""
from __future__ import annotations

import sys

_START = "\x1b[200~"
_END = "\x1b[201~"
_readline_configured = False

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


def _configure_line_editing() -> None:
    global _readline_configured
    if (_readline_configured or sys.platform == "win32"
            or not sys.stdin.isatty() or not sys.stdout.isatty()):
        return
    try:
        import readline
        if getattr(readline, "backend", "readline") == "readline":
            readline.parse_and_bind("set enable-bracketed-paste on")
            if hasattr(readline, "set_auto_history"):
                readline.set_auto_history(False)
    except (ImportError, OSError):
        # Raw bracketed-paste markers are handled below when line editing is
        # unavailable. Do not require a new dependency or change PC settings.
        pass
    _readline_configured = True


def read_user_input(prompt: str = "You: ") -> str:
    _configure_line_editing()
    line = input(prompt)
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
            pasted = input("")
        body, _, line = pasted.partition(_END)
        chunks.append(body)
    chunks.append(line)
    return "".join(chunks)
