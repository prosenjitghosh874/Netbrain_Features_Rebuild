"""Helpers for running show commands over a Netmiko session so one slow or failing command does not lose the
others. No Django imports."""

import re
import time

# Only these may ever be sent to a device. Nothing here can change a device: no configure, write, copy, reload,
# clear, debug, delete or similar, and no pipe to a file.
READ_ONLY = re.compile(r"^\s*(show|ping|traceroute)\s", re.I)
_BLOCKED_IN_COMMAND = re.compile(r"[;\n\r]|\|\s*(redirect|tee|append)\b|>\s*\S", re.I)


def is_read_only(command):
    """True when the command is a show, ping or traceroute with no redirect to a file."""
    return bool(READ_ONLY.match(command or "")) and not _BLOCKED_IN_COMMAND.search(command or "")


def error_summary(err, limit=300):
    """'ReadTimeout: Pattern not detected: ...' from an exception.

    Netmiko messages start with blank lines, so taking the first line of str(err) gives an empty string.
    """
    lines = [line.strip() for line in str(err).splitlines() if line.strip()]
    text = f"{type(err).__name__}: {lines[0]}" if lines else type(err).__name__
    return text[:limit]


def send(conn, command, read_timeout, platform=""):
    """Run one command. Returns (output, None) or (None, error message naming the command, platform and time)."""
    if not is_read_only(command):
        return None, f"'{command}' was not sent: only show, ping and traceroute commands are allowed."
    started = time.monotonic()
    try:
        return conn.send_command(command, read_timeout=read_timeout), None
    except Exception as err:  # pylint: disable=broad-except
        elapsed = time.monotonic() - started
        where = f" on {platform}" if platform else ""
        return None, f"'{command}'{where} failed after {elapsed:.0f}s (read timeout {read_timeout}s): {error_summary(err)}"


def resync(conn):
    """After a failed command, drain the session and check the prompt comes back. False if the session is dead."""
    try:
        conn.write_channel(conn.RETURN)
        time.sleep(1)
        conn.clear_buffer()
        conn.find_prompt()
        return True
    except Exception:  # pylint: disable=broad-except
        return False


def first_line(text):
    """First non-blank line of text, for one-line log messages."""
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()
    return ""
