"""Live multi-session panel: a foreground TUI over the vibesignal store.

Renders one row per active session so the user can see which of several
concurrent agent sessions needs attention. Reads the same store the light uses,
so it covers Claude and Codex together and stays in sync with the light.
"""

from __future__ import annotations

import sys
import time

from . import quota, resolve

_RESET = "\033[0m"
_ANSI = {
    "working": "\033[32m",
    "blocked": "\033[33m",
    "done": "\033[34m",
    "error": "\033[31m",
    "idle": "\033[90m",
}
_GLYPH = {"working": ".", "blocked": "*", "done": "o", "error": "x", "idle": "-"}


def _fmt_age(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m{secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def render(rows: list[dict], now: float, color: bool = True) -> str:
    def paint(text: str, state: str) -> str:
        if not color:
            return text
        return f"{_ANSI.get(state, '')}{text}{_RESET}"

    lines = [f"  {'PROJECT':<16} {'AGENT':<7} {'STATE':<9} LAST"]
    if not rows:
        lines.append("  (no active sessions)")
        return "\n".join(lines)
    for r in rows:
        st = r.get("state", "idle")
        glyph = _GLYPH.get(st, " ")
        project = str(r.get("project") or "?")[:16]
        agent = str(r.get("agent") or "?")[:7]
        age = _fmt_age(now - r.get("ts", now))
        body = f"{glyph} {project:<16} {agent:<7} {glyph} {st:<7} {age}"
        lines.append(paint(body, st))
    return "\n".join(lines)


def quota_line(text: str) -> str:
    colors = {"low": "\033[38;5;208m", "critical": "\033[31m"}
    return "".join(f"{colors[level]}{part}{_RESET}" if level else part
                   for part, level in quota.warning_parts(text))


def watch(interval: float = 1.0, once: bool = False) -> int:
    meter = quota.Quota()
    try:
        while True:
            rows = resolve.resolve_per_session()
            now = time.time()
            sys.stdout.write("\033[2J\033[H")  # clear screen, home cursor
            sys.stdout.write(render(rows, now) + "\n")
            footer = quota.read() if once else meter.poll()
            if footer:
                if sys.stdout.isatty():
                    footer = quota_line(footer)
                sys.stdout.write("\n" + footer + "\n")
            sys.stdout.flush()
            if once:
                return 0
            time.sleep(interval)
    except KeyboardInterrupt:
        sys.stdout.write(_RESET + "\n")
        sys.stdout.flush()
        return 0
