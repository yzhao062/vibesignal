"""Read pending Codex questions without storing prompt or answer text."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path

from . import lock, store

_ASYNC = "request_user_input_async"
_SYNC = "request_user_input"
_REPLY = "send_user_message_question_reply"
_BOUNDARIES = ("task_started", "turn_aborted")
_MARKERS = tuple(s.encode() for s in (_SYNC, _REPLY, "task_complete", "session_meta", *_BOUNDARIES))
_INITIAL_BYTES = 32 * 1024 * 1024


class _Rollout:
    def __init__(self):
        self.pending: dict[str, tuple[str, float, set[int]]] = {}
        self.offset = 0
        self.identity = None
        self.terminal = False

    def _reply(self, text):
        if not isinstance(text, str):
            return
        text = text.strip()
        if text.startswith("# Context from my IDE setup:"):
            text = text.partition("## My request for Codex:")[2].strip()
        if not text.startswith(f"<{_REPLY}>") or not text.endswith(f"</{_REPLY}>"):
            return
        replies = json.loads(text.removeprefix(f"<{_REPLY}>").removesuffix(f"</{_REPLY}>"))
        for reply in replies:
            tool, key, index = json.loads(reply["questionItemId"])
            if tool != _ASYNC or type(index) is not int or key not in self.pending:
                continue
            name, _, remaining = self.pending[key]
            if name == tool:
                remaining.discard(index)
                if not remaining:
                    del self.pending[key]

    def _event(self, event):
        item = event["payload"]
        if event["type"] == "session_meta":
            self.terminal = isinstance(item, dict) and item.get("originator") == "codex-tui"
            return
        kind = item["type"]
        if event["type"] == "event_msg" and (
            kind in _BOUNDARIES or (self.terminal and kind == "task_complete")
        ):
            self.pending.clear()
        if event["type"] == "event_msg" and kind == "item_completed" and self.terminal and self.pending:
            message = item["item"]
            # The TUI dismisses async prompts on ordinary follow-ups. A structured
            # answer has already been matched by index in the response item.
            if message["type"] == "UserMessage" and not any(
                f"<{_REPLY}>" in part.get("text", "") for part in message["content"]
            ):
                self.pending = {key: value for key, value in self.pending.items() if value[0] != _ASYNC}
        if event["type"] != "response_item":
            return
        if kind == "message" and item.get("role") == "user":
            for part in item["content"]:
                if part["type"] == "input_text":
                    self._reply(part["text"])
        elif kind == "function_call" and item["name"] in (_SYNC, _ASYNC):
            questions = json.loads(item["arguments"])["questions"]
            if isinstance(questions, list) and questions and isinstance(item["call_id"], str):
                ts = datetime.fromisoformat(event["timestamp"]).timestamp()
                self.pending[item["call_id"]] = item["name"], ts, set(range(len(questions)))
        elif kind == "function_call_output" and item["call_id"] in self.pending:
            key = item["call_id"]
            # Async delivery is acknowledged before the user answers.
            if self.pending[key][0] == _ASYNC:
                try:
                    result = json.loads(item["output"])
                except (ValueError, TypeError):
                    result = None
                if isinstance(result, dict) and result.get("accepted") is True:
                    return
            del self.pending[key]

    def read(self, path):
        with path.open("rb") as stream:
            stat = os.fstat(stream.fileno())
            identity = stat.st_dev, stat.st_ino
            if identity != self.identity or stat.st_size < self.offset:
                self.pending.clear()
                self.identity = identity
                self.terminal = False
                self.offset = max(0, stat.st_size - _INITIAL_BYTES)
                if self.offset:
                    header = stream.readline(1024 * 1024)
                    if b"session_meta" in header:
                        self._consume(header)
            stream.seek(self.offset)
            for line in stream:
                if not line.endswith(b"\n"):
                    break
                self.offset += len(line)
                self._consume(line)

    def oldest(self, session, dismissed, cutoff):
        candidates = []
        for key, (tool, ts, remaining) in self.pending.items():
            if ts < cutoff:
                continue
            if tool == _SYNC:
                candidates.append((ts, None))
                continue
            for index in sorted(remaining):
                token = hashlib.sha256(json.dumps([session, key, index]).encode()).hexdigest()
                if token not in dismissed:
                    candidates.append((ts, token))
        return min(candidates, key=lambda pair: pair[0], default=None)

    def _consume(self, line):
        relevant = self.pending and (
            b"function_call_output" in line or (self.terminal and b"UserMessage" in line)
        )
        if not relevant and not any(
            marker in line for marker in _MARKERS
        ):
            return
        try:
            self._event(json.loads(line))
        except (KeyError, ValueError, TypeError, OverflowError, RecursionError):
            pass


_trackers: dict[Path, _Rollout] = {}
_paths: dict[str, Path] = {}


def _session_paths(root: Path, sessions: set[str]) -> dict[str, Path]:
    found = {key: path for key, path in _paths.items()
             if key in sessions and root in path.parents and path.is_file()}
    missing = sessions.difference(found)
    if missing:
        for directory, dirs, files in os.walk(root):
            dirs.sort(reverse=True)
            for filename in files:
                if not filename.startswith("rollout-") or not filename.endswith(".jsonl"):
                    continue
                session = Path(filename).stem[-36:]
                if session in missing:
                    found[session] = Path(directory) / filename
                    missing.remove(session)
            if not missing:
                break
    _paths.clear()
    _paths.update(found)
    return found


def _dismissed():
    try:
        data = json.loads((store.base_dir() / "dismissed_questions.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def dismiss(token: str):
    """Acknowledge only this question locally, even across widget restarts."""
    with lock.file_lock(store.lock_path()):
        recent = [t for t in _dismissed() if t != token][-255:] + [token]
        store._atomic_write(store.base_dir() / "dismissed_questions.json", json.dumps(recent))


def pending_since(sessions: set[str], cutoff: float) -> dict[str, tuple[float, str | None]]:
    root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    result = {}
    paths = _session_paths(root, sessions)
    for stale in _trackers.keys() - set(paths.values()):
        del _trackers[stale]
    dismissed = _dismissed() if paths else []
    for session, path in paths.items():
        try:
            if path not in _trackers:
                _trackers[path] = _Rollout()
            _trackers[path].read(path)
            question = _trackers[path].oldest(session, dismissed, cutoff)
        except OSError:
            continue
        if question is not None:
            result[session] = question
    return result
