"""Live quota display using the bundled agent quota reader."""

from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time

from . import _agent_quota as helper
from . import lock, store

REFRESH_SECONDS = 300


def warning_parts(text: str):
    """Yield text and severity for each low window, ignoring expired readings."""
    start = 0
    for match in re.finditer(r"(?:[0-9]+[mhdw]|mo|primary|secondary)([0-9]+)%", text):
        left = int(match[1])
        if left >= 20 or text.startswith(" (reset)", match.end()):
            continue
        yield text[start:match.start(1)], None
        yield text[match.start(1):match.end()], "critical" if left < 5 else "low"
        start = match.end()
    if start < len(text):
        yield text[start:], None


def compact(row: str) -> str:
    windows = re.findall(
        r"([0-9]+[mhdw]|mo|primary|secondary) (\d+%) left(?: \(([^)]+)\))?", row
    )
    if not windows:
        return ""
    agent, model, *_ = row.split()
    if agent == "Agy" and not model.startswith("Gemini"):
        return ""
    label = {"Claude": "cc", "Codex": "gpt", "Agy": "agy", "Grok": "gk"}[agent]
    if agent == "Codex" and model.startswith("["):
        label += " " + model
    parts = [label]
    for period, left, reset in windows:
        parts.append(period + left)
        if reset:
            remaining = reset.removeprefix("resets ").replace("resetting", "reset")
            parts.append(f"({remaining})")
    age = row.rpartition("  [")[2].rstrip("]").removesuffix(" ago")
    age = re.sub(r"h\d+m$", "h", age.replace("just now", "now"))
    parts.append("@" + (age or "?"))
    return " ".join(parts)


def _claude_limits(output: str) -> dict:
    windows = {}
    for line in output.splitlines():
        event = json.loads(line)
        if event.get("type") != "assistant":
            continue
        report = event.get("usage_report") or {}
        for entry in (report.get("rate_limits") or {}).get("limits", []):
            if entry.get("scope"):
                continue
            key = {"weekly_all": "seven_day", "session": "five_hour"}.get(entry.get("kind"))
            used = entry.get("percent")
            if key and isinstance(used, (int, float)) and 0 <= used <= 100:
                reset = datetime.fromisoformat(entry["resets_at"]).timestamp()
                windows[key] = {"used_percentage": used, "resets_at": reset}
    return windows


def _query(name: str, env: dict) -> None:
    if name == "claude":
        command = ["claude", "-p", "/usage", "--output-format", "stream-json", "--verbose",
                   "--max-turns", "0", "--no-session-persistence", "--setting-sources", "",
                   "--settings", '{"disableAllHooks":true}', "--strict-mcp-config", "--tools", ""]
    else:
        command = [sys.executable, helper.__file__, "--refresh-" + name]
    result = subprocess.run(command, env=env, cwd=Path.home(), stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8",
                            timeout=60, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if name == "claude":
        limits = _claude_limits(result.stdout)
        if limits:
            store._atomic_write(store.base_dir() / "claude-quota.json",
                                json.dumps({"ts": time.time(), "rate_limits": limits}))


def _refresh_caches() -> bool:
    env = os.environ.copy()
    if sys.platform == "darwin":
        env["PATH"] = env.get("PATH", os.defpath) + os.pathsep + str(Path.home() / ".local/bin")
    with lock.file_lock(store.base_dir() / "quota.lock", timeout=0) as acquired:
        if not acquired:
            return False
        marker = store.base_dir() / "quota.last-attempt"
        if marker.exists() and 0 <= time.time() - marker.stat().st_mtime < REFRESH_SECONDS:
            return False
        providers = []
        if helper._agy_binary() or shutil.which(os.getenv("ANTIGRAVITY_BIN") or "agy", path=env.get("PATH")):
            providers.append("agy")
        if helper._grok_binary():
            providers.append("grok")
        if shutil.which("claude", path=env.get("PATH")):
            providers.append("claude")
        if not providers:
            return False
        for name in providers:
            try:
                _query(name, env)
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
                continue
        marker.touch()
        return True


def read() -> str:
    lines = []
    for name in ("claude", "codex", "agy", "grok"):
        try:
            if name == "claude":
                local = store.base_dir() / "claude-quota.json"
                shared = Path(helper.CLAUDE_RL_CACHE)
                if shared.is_file() and (not local.exists() or shared.stat().st_mtime > local.stat().st_mtime):
                    local = shared
                rows = helper.claude_row(local).splitlines()
            else:
                rows = getattr(helper, name + "_row")().splitlines()
            lines.extend(filter(None, map(compact, rows)))
        except Exception:
            continue
    return " | ".join(lines)


class Quota:
    def __init__(self):
        self.text = ""
        self._next = 0
        self._worker = None

    def _refresh(self):
        self.text = read()
        try:
            if _refresh_caches():
                self.text = read()
        except OSError:
            pass
        self._next = time.monotonic() + 60

    def poll(self):
        now = time.monotonic()
        if now >= self._next and not (self._worker and self._worker.is_alive()):
            self._worker = threading.Thread(target=self._refresh, daemon=True)
            self._worker.start()
        return self.text
