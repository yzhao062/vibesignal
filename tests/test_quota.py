import json
from types import SimpleNamespace

from vibesignal import quota


def isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBECODING_SIGNAL_DIR", str(tmp_path))
    monkeypatch.setattr(quota.helper, "CLAUDE_RL_CACHE", str(tmp_path / "claude.json"))
    monkeypatch.setattr(quota.helper, "AGY_QUOTA_CACHE", str(tmp_path / "agy.json"))
    monkeypatch.setenv("GROK_PLAN_CACHE", str(tmp_path / "grok.json"))
    monkeypatch.setattr(quota.helper, "_codex_rollouts", lambda: [])


def test_bundled_reader(tmp_path, monkeypatch):
    isolate(tmp_path, monkeypatch)
    assert quota.read() == ""
    (tmp_path / "claude.json").write_text("bad cache")
    monkeypatch.setattr(quota.helper, "codex_row", lambda: "Codex    [Spark]  7d 0% left (resets 4d)  [just now]")
    groups = [{"name": "Gemini Models", "buckets": [
        {"window": "5h", "remaining_fraction": 0.2}, {"window": "weekly", "remaining_fraction": 0.3}]},
        {"name": "Claude and GPT models", "buckets": [{"window": "5h", "remaining_fraction": 0.1}]}]
    (tmp_path / "agy.json").write_text(json.dumps({"usage": {"groups": groups}, "cached_at": quota.time.time()-120}))
    assert quota.read() == "gpt [Spark] 7d0% (4d) @now | agy 5h20% 7d30% @2m"


def test_statusline_format():
    assert quota.compact("Claude   Opus  7d 15% left (resets 7h18m)  [1m ago]") == "cc 7d15% (7h18m) @1m"
    assert quota.compact("Grok   Plus  7d 17% left (resetting)  [2h3m ago]") == "gk 7d17% (reset) @2h"


def test_live_refresh_shared_across_panels(tmp_path, monkeypatch):
    isolate(tmp_path, monkeypatch)
    monkeypatch.setattr(quota.helper, "_agy_binary", lambda: "agy")
    monkeypatch.setattr(quota.helper, "_grok_binary", lambda: "grok")
    monkeypatch.setattr(quota.shutil, "which", lambda name, **kwargs: name)
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd)
        if "--refresh-agy" in cmd:
            raise quota.subprocess.TimeoutExpired(cmd, 60)
        limits = [{"kind": "weekly_all", "percent": 86, "resets_at": "2026-12-22T14:00:00Z"},
                  {"kind": "weekly_scoped", "percent": 12, "scope": {"model": "other"}}]
        event = {"type": "assistant", "usage_report": {"rate_limits": {"limits": limits}}}
        return SimpleNamespace(stdout=json.dumps(event))

    monkeypatch.setattr(quota.subprocess, "run", run)
    assert quota.read() == ""
    assert not calls
    meter = quota.Quota()
    meter.poll()
    meter._worker.join(timeout=2)
    assert meter.text.startswith("cc 7d14% (") and meter.text.endswith(" @now")
    assert [cmd[-1] for cmd in calls[:2]] == ["--refresh-agy", "--refresh-grok"]
    assert calls[2][1:3] == ["-p", "/usage"]
    assert calls[2][calls[2].index("--max-turns") + 1] == "0"
    marker = tmp_path / "quota.last-attempt"
    then = marker.stat().st_mtime
    monkeypatch.setattr(quota.time, "time", lambda: then + 299)
    quota.Quota()._refresh()
    assert len(calls) == 3
    monkeypatch.setattr(quota.time, "time", lambda: then + 300)
    meter._refresh()
    assert len(calls) == 6


def test_warning_boundaries_and_reset():
    text = "cc 7d20% | gpt 7d5% | agy 5h0% (reset) 7d4% | gk 7d0%"
    parts = list(quota.warning_parts(text))
    assert "".join(part for part, _ in parts) == text
    assert [(p, level) for p, level in parts if level] == [
        ("5%", "low"), ("4%", "critical"), ("0%", "critical")]
    assert list(quota.warning_parts("7d100%")) == [("7d100%", None)]
