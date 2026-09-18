"""Shared line-parsing for the antenna switch wire protocol. See README.md.

Used by both NetworkClient (TCP) and SerialClient (USB serial) so the two
transports can never drift on how a given protocol line is interpreted --
this is code reuse within one of CLAUDE.md's three independent protocol
implementations (the client), not a duplicate implementation of it.
"""

from __future__ import annotations

from typing import Optional


def parse_line(line: str) -> Optional[dict]:
    """Parses one already-stripped protocol line into a ui_queue message
    dict, or None if the line isn't recognized. PONG is deliberately not
    handled here -- callers consume it themselves as part of their
    transport's keepalive bookkeeping before reaching this function."""
    sep = line.find(" ")
    verb = (line[:sep] if sep != -1 else line).upper()
    rest = line[sep + 1 :] if sep != -1 else ""

    if verb == "STATE" and rest:
        try:
            antenna = int(rest)
        except ValueError:
            return None
        return {"type": "state", "antenna": antenna}
    elif verb == "LABELS":
        # Rest of the line is "|"-separated label text, which may itself
        # contain spaces, so it must not be split on whitespace.
        labels = {i + 1: text for i, text in enumerate(rest.split("|")[:6])}
        return {"type": "labels", "labels": labels}
    elif verb == "ACTIVE":
        active = {i + 1: flag == "1" for i, flag in enumerate(rest.split("|")[:6])}
        return {"type": "active", "active": active}
    elif verb == "NAME":
        return {"type": "name", "name": rest}
    elif verb == "SERIAL":
        return {"type": "serial", "serial": rest}
    elif verb == "VERSION":
        return {"type": "firmware", "firmware": rest}
    elif verb == "AUTHOK":
        return {"type": "auth", "success": True, "message": "Logged in"}
    elif verb == "AUTHERR":
        return {"type": "auth", "success": False, "message": rest or "authentication failed"}
    elif verb == "PWOK":
        return {"type": "pwchange", "success": True}
    elif verb == "ERR":
        message = line[4:] if len(line) > 4 else "unknown error"
        return {"type": "error", "message": message}
    return None
