"""Resolve per-session states into light colors and panel rows, by priority."""

from __future__ import annotations

import time

from . import codex_questions, store


class State:
    WORKING = "working"
    BLOCKED = "blocked"
    DONE = "done"
    ERROR = "error"
    IDLE = "idle"
    NEEDS_INPUT = "needs_input"  # deprecated alias for BLOCKED


_ALIASES = {State.NEEDS_INPUT: State.BLOCKED}


def normalize(state: object) -> str:
    # Tolerate corrupt session files: a non-string state (e.g. a list from a
    # truncated or hand-edited file) must not crash resolution. _ALIASES.get on
    # an unhashable key would raise TypeError, so guard the type first.
    if not isinstance(state, str):
        return State.IDLE
    return _ALIASES.get(state, state)


# Higher index = higher priority when several sessions are active at once.
PRIORITY = [State.IDLE, State.WORKING, State.DONE, State.ERROR, State.BLOCKED]

# Solid RGB per state. None means "off".
COLORS: dict[str, list | None] = {
    State.WORKING: [0, 200, 60],   # green
    State.BLOCKED: [220, 38, 38],  # red (needs you now)
    State.DONE: [0, 90, 255],      # blue
    State.ERROR: [147, 51, 234],   # violet (manual failure, distinct from blocked)
    State.IDLE: None,              # off
}

# Each state has its own lifetime, because the hooks only refresh a session's
# timestamp when something happens. `working` refreshes on every tool call, so a
# working session silent past its TTL is treated as dead. `done` is a transient
# "your move" pulse that fades quickly. `blocked` and `error` are the opposite:
# nothing refreshes them while they wait on you, so a short TTL would make a
# long-pending prompt vanish exactly when it is most overdue. They persist for a
# long backstop instead, cleared sooner when you act (state changes), when
# SessionEnd fires, or by a manual clear; the backstop only self-cleans a
# hard-crashed session that left no final event.
WORKING_TTL_SECONDS = store.DEFAULT_TTL_SECONDS  # 600 (10 min): silent working is stale
DONE_TTL_SECONDS = 90.0                          # transient "your move" pulse
BLOCKED_TTL_SECONDS = 8 * 60 * 60.0              # 28800 (8 h): needs-you spans a workday

_STATE_TTL_SECONDS: dict[str, float] = {
    State.WORKING: WORKING_TTL_SECONDS,
    State.DONE: DONE_TTL_SECONDS,
    State.BLOCKED: BLOCKED_TTL_SECONDS,
    State.ERROR: BLOCKED_TTL_SECONDS,
}

# Load every file that could still be live under the longest per-state TTL, then
# let _expired apply the per-state rule. Loading only DEFAULT_TTL (the working
# TTL) would drop a long-blocked session before the resolver could keep it.
_LOAD_HORIZON_SECONDS = max(_STATE_TTL_SECONDS.values())


def _expired(state: str, ts: object, now: float) -> bool:
    """True if a state has outlived its lifetime and should drop off the panel."""
    ttl = _STATE_TTL_SECONDS.get(state, WORKING_TTL_SECONDS)
    age = now - ts if isinstance(ts, (int, float)) else 0.0
    return age > ttl


def aggregate(states: list[object]) -> str:
    best = State.IDLE
    best_rank = PRIORITY.index(State.IDLE)
    for s in states:
        s = normalize(s)
        if s not in PRIORITY:
            continue
        rank = PRIORITY.index(s)
        if rank > best_rank:
            best, best_rank = s, rank
    return best


def resolve_color(ttl: float = _LOAD_HORIZON_SECONDS,
                  now: float | None = None) -> tuple[str, list | None]:
    state = aggregate([row["state"] for row in resolve_per_session(ttl, now)])
    return state, COLORS[state]


def resolve_per_session(ttl: float = _LOAD_HORIZON_SECONDS,
                        now: float | None = None) -> list[dict]:
    if now is None:
        now = time.time()
    rows = []
    records = store.load_active(ttl=ttl, now=now)
    pending = codex_questions.pending_since({
        d["session"] for d in records
        if d.get("agent") == "codex" and d.get("state") in (State.WORKING, State.DONE)
        and isinstance(d.get("session"), str) and len(d["session"]) == 36
    }, now - BLOCKED_TTL_SECONDS)
    for d in records:
        st = normalize(d.get("state", State.IDLE))
        if st not in COLORS:
            st = State.IDLE
        ts = d.get("ts", 0)
        session = d.get("session")
        token = None
        if (st in (State.WORKING, State.DONE) and d.get("agent") == "codex"
                and isinstance(session, str) and session in pending):
            st = State.BLOCKED
            ts, token = pending[session]
        if _expired(st, ts, now):
            continue
        rows.append({
            "agent": d.get("agent", "?"),
            "project": d.get("project") or "?",
            "project_id": d.get("project_id"),
            "session": d.get("session", "?"),
            "state": st,
            "color": COLORS[st],
            "ts": ts,
        })
        if token:
            rows[-1]["question_token"] = token
    # Highest priority first (blocked at top); within a state, oldest first.
    rows.sort(key=lambda r: (-PRIORITY.index(r["state"]), r["ts"]))
    return rows
