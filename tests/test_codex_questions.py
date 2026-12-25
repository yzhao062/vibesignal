import json

import pytest

from vibesignal import codex_questions, resolve, store

SESSION = "00000000-0000-0000-0000-000000000001"
ASYNC = "request_user_input_async"


@pytest.fixture
def log(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("VIBECODING_SIGNAL_DIR", str(tmp_path / "signal"))
    store.record("codex", SESSION, "working", now=1000)
    path = tmp_path / "sessions" / "2026" / "12" / "22" / f"rollout-date-{SESSION}.jsonl"
    path.parent.mkdir(parents=True)
    return path


def emit(path, payload, kind="response_item"):
    with path.open("a") as stream:
        print(json.dumps({"timestamp": "1970-01-01T00:16:41Z", "type": kind,
                          "payload": payload}), file=stream)


def ask(path, key="a", count=1, tool=ASYNC):
    emit(path, {"type": "function_call", "name": tool, "call_id": key,
                "arguments": json.dumps({"questions": [{"title": "?"}] * count})})


def reply(path, key, index, prefix=""):
    data = [{"questionItemId": json.dumps([ASYNC, key, index]), "answer": "ok"}]
    text = f"{prefix}<send_user_message_question_reply>\n{json.dumps(data)}\n</send_user_message_question_reply>"
    emit(path, {"type": "message", "role": "user",
                "content": [{"type": "input_text", "text": text}]})


def test_queued_questions(log):
    ask(log, count=2)
    emit(log, {"type": "function_call_output", "call_id": "a", "output": '{"accepted":true}'})
    ask(log, "b")
    store.record("codex", SESSION, "working", now=1010)
    store.record("claude", SESSION, "working", now=1010)
    rows = resolve.resolve_per_session(now=1011)
    assert [(r["agent"], r["state"], r["ts"]) for r in rows] == [
        ("codex", "blocked", 1001), ("claude", "working", 1010)]
    reply(log, "a", 1)
    reply(log, "a", 1)
    reply(log, "b", 0)
    emit(log, {"type": "function_call_output", "call_id": "other", "output": "ok"})
    assert resolve.resolve_color(now=1800) == ("blocked", [220, 38, 38])
    reply(log, "a", 0)
    store.record("codex", SESSION, "working", now=1801)
    assert resolve.resolve_color(now=1802)[0] == "working"


@pytest.mark.parametrize("kind", ["turn_aborted", "task_started"])
def test_turn_boundary(log, kind):
    ask(log)
    assert resolve.resolve_color(now=1002)[0] == "blocked"
    emit(log, {"type": kind}, "event_msg")
    assert resolve.resolve_color(now=1003)[0] == "working"


@pytest.mark.parametrize("tool", [ASYNC, "request_user_input"])
def test_interrupted_write_and_tool_return(log, tool):
    ask(log, tool=tool)
    line = log.read_bytes()
    log.write_bytes(b"invalid\n" + line[:-3])
    assert resolve.resolve_color(now=1002)[0] == "working"
    with log.open("ab") as stream:
        stream.write(line[-3:])
    assert resolve.resolve_color(now=1003)[0] == "blocked"
    emit(log, {"type": "function_call_output", "call_id": "a", "output": json.dumps({"accepted": tool != ASYNC})})
    assert resolve.resolve_color(now=1004)[0] == "working"


def test_permission_and_session_end(log):
    ask(log)
    store.record("codex", SESSION, "blocked", now=1005)
    reply(log, "a", 0)
    assert resolve.resolve_per_session(now=1006)[0]["state"] == "blocked"
    ask(log, "b")
    store.clear(agent="codex", session=SESSION)
    assert resolve.resolve_per_session(now=1007) == []


def test_stop_preserves_waiting_question(log):
    ask(log)
    emit(log, {"type": "task_complete"}, "event_msg")
    store.record("codex", SESSION, "done", now=1003)
    assert resolve.resolve_color(now=1200)[0] == "blocked"
    emit(log, {"type": "task_started"}, "event_msg")
    store.record("codex", SESSION, "working", now=1201)
    assert resolve.resolve_color(now=1202)[0] == "working"


def test_cold_start_and_replaced_log(log):
    ask(log)
    emit(log, {"type": "message", "role": "assistant", "text": "x" * (3 * 1024 * 1024)})
    assert resolve.resolve_color(now=1002)[0] == "blocked"
    log.write_bytes(b"")
    assert resolve.resolve_color(now=1003)[0] == "working"
    ask(log)
    assert resolve.resolve_color(now=1004)[0] == "blocked"
    log.rename(log.with_suffix(".old"))
    ask(log, "b")
    reply(log, "b", 0)
    assert resolve.resolve_color(now=1005)[0] == "working"


def test_read_tail_and_reuse_path(log, monkeypatch):
    emit(log, {"type": "message", "text": "x" * 1000})
    ask(log)
    monkeypatch.setattr(codex_questions, "_INITIAL_BYTES", 512)
    assert resolve.resolve_color(now=1002)[0] == "blocked"
    monkeypatch.setattr(codex_questions.os, "walk", lambda root: pytest.fail("rescanned"))
    assert resolve.resolve_color(now=1003)[0] == "blocked"


@pytest.mark.parametrize("origin, expected", [("codex-tui", "done"), ("Codex Desktop", "blocked")])
def test_turn_end_by_client_after_cold_start(log, monkeypatch, origin, expected):
    emit(log, {"originator": origin}, "session_meta")
    emit(log, {"type": "message", "text": "x" * 1000})
    ask(log)
    emit(log, {"type": "task_complete"}, "event_msg")
    monkeypatch.setattr(codex_questions, "_INITIAL_BYTES", 512)
    store.record("codex", SESSION, "done", now=1003)
    assert resolve.resolve_color(now=1004)[0] == expected


def test_ide_answer(log):
    ask(log)
    reply(log, "a", 0, "# Context from my IDE setup:\n\n## My request for Codex:\n")
    assert resolve.resolve_color(now=1002)[0] == "working"


def completed_message(path, content):
    emit(path, {"type": "item_completed", "item": {"type": "UserMessage", "content": content}},
         "event_msg")


@pytest.mark.parametrize("origin, expected", [("codex-tui", "working"), ("Codex Desktop", "blocked")])
def test_ordinary_follow_up(log, origin, expected):
    emit(log, {"originator": origin}, "session_meta")
    ask(log)
    assert resolve.resolve_color(now=1002)[0] == "blocked"
    completed_message(log, [{"type": "local_image"}, {"type": "text", "text": "see screenshot"}])
    assert resolve.resolve_color(now=1003)[0] == expected


def test_terminal_partial_answer_then_follow_up(log):
    emit(log, {"originator": "codex-tui"}, "session_meta")
    ask(log, count=2)
    reply(log, "a", 0)
    text = json.loads(log.read_text().splitlines()[-1])["payload"]["content"][0]["text"]
    completed_message(log, [{"type": "text", "text": text}])
    assert resolve.resolve_color(now=1002)[0] == "blocked"
    completed_message(log, [{"type": "text", "text": "continue"}])
    assert resolve.resolve_color(now=1003)[0] == "working"


def test_dismiss_only_one_skipped_question(log):
    ask(log, count=2)
    first = resolve.resolve_per_session(now=1002)[0]["question_token"]
    codex_questions.dismiss(first)
    codex_questions._trackers.clear()
    second = resolve.resolve_per_session(now=1003)[0]
    assert second["state"] == "blocked"
    assert second["question_token"] != first
    codex_questions.dismiss(second["question_token"])
    assert resolve.resolve_color(now=1004)[0] == "working"
    ask(log, "new")
    assert resolve.resolve_color(now=1005)[0] == "blocked"
    store.record("codex", SESSION, "blocked", now=1006)
    row = resolve.resolve_per_session(now=1007)[0]
    assert row["state"] == "blocked" and "question_token" not in row


def test_sync_question_cannot_be_dismissed(log):
    ask(log, tool="request_user_input")
    row = resolve.resolve_per_session(now=1002)[0]
    assert row["state"] == "blocked" and "question_token" not in row


def test_expired_question_does_not_hide_new_alert(log):
    ask(log)
    ask(log, "fresh")
    lines = log.read_text().splitlines()
    item = json.loads(lines[1])
    item["timestamp"] = "1970-01-01T10:00:00Z"
    log.write_text(lines[0] + "\n" + json.dumps(item) + "\n")
    store.record("codex", SESSION, "working", now=36000)
    row = resolve.resolve_per_session(now=36001)[0]
    assert row["state"] == "blocked" and row["ts"] == 36000
    codex_questions.dismiss(row["question_token"])
    assert resolve.resolve_color(now=36002)[0] == "working"
