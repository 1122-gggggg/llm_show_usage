import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

from llm_usage_monitor.ohmypi import OhmypiStore, parse_omp_payload
from llm_usage_monitor.omp_sessions import OmpSessionUsage, parse_session_line


def _limit(window_id="5h", label="Claude 5 Hour", remaining=100.0):
    return {
        "id": f"anthropic:{window_id}",
        "label": label,
        "scope": {"provider": "anthropic", "windowId": window_id, "shared": True},
        "window": {"id": window_id, "label": label},
        "amount": {
            "unit": "percent",
            "remainingFraction": remaining / 100.0,
            "usedFraction": 1.0 - remaining / 100.0,
            "remaining": remaining,
            "used": 100.0 - remaining,
            "limit": 100,
        },
        "status": "ok",
    }


def _report(limits):
    return {
        "provider": "anthropic",
        "fetchedAt": 1792033900957,
        "limits": limits,
        "metadata": {"email": "alice@example.com"},
    }


def _record(ts, msg_id, provider="anthropic", model="claude-sonnet-5-5",
            usage=None):
    return json.dumps({
        "type": "message",
        "id": msg_id,
        "timestamp": ts.isoformat(),
        "message": {
            "role": "assistant",
            "provider": provider,
            "model": model,
            "usage": usage
            if usage is not None
            else {
                "input": 10,
                "output": 20,
                "cacheRead": 30,
                "cacheWrite": 40,
                "reasoningTokens": 5,
                "totalTokens": 100,
                "cost": {"total": 0.01},
            },
        },
    })


def _runner(payload):
    def run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

    return run


def test_parse_session_line_shape() -> None:
    now = datetime.now(UTC)
    parsed = parse_session_line(_record(now, "m1"))
    assert parsed is not None
    msg_id, ts, family, delta, model, cost = parsed
    assert (msg_id, family, model) == ("m1", "anthropic", "claude-sonnet-5-5")
    assert (delta.input, delta.output, delta.cached_input, delta.cache_write) == (
        10,
        20,
        30,
        40,
    )
    assert delta.reasoning == 5
    assert cost == 0.01
    assert ts == now


def test_parse_session_line_rejects_non_assistant() -> None:
    now = datetime.now(UTC).isoformat()
    assert parse_session_line('{"type": "title"}') is None
    rec = json.dumps({
        "type": "message",
        "id": "m1",
        "timestamp": now,
        "message": {"role": "user", "provider": "anthropic", "usage": {"input": 1}},
    })
    assert parse_session_line(rec) is None
    rec = json.dumps({
        "type": "message",
        "id": "m1",
        "timestamp": now,
        "message": {
            "role": "assistant",
            "provider": "unknown-backend",
            "usage": {"input": 1},
        },
    })
    assert parse_session_line(rec) is None


def test_store_overlays_live_session_usage(tmp_path: Path) -> None:
    now = (
        datetime.now()
        .astimezone()
        .replace(hour=12, minute=0, second=0, microsecond=0)
        .astimezone(UTC)
    )
    session_dir = tmp_path / "proj"
    session_dir.mkdir()
    transcript = session_dir / "sess.jsonl"
    transcript.write_text(
        "\n".join([
            _record(now - timedelta(hours=1), "m1"),
            _record(now, "m2"),
        ])
        + "\n"
    )
    store = OhmypiStore(
        runner=_runner({"reports": [_report([_limit()])]}),
        ttl=60.0,
        binary="/fake/omp",
        usage=OmpSessionUsage(tmp_path, clock=lambda: now),
    )
    snap = store.snapshot_for("anthropic")
    assert snap.quotas and snap.token_usage_available is True
    assert (snap.today.input, snap.today.output) == (20, 40)
    assert snap.today.cached_input == 60
    assert snap.sessions_today == 1
    assert snap.cost_today == 0.02
    assert snap.by_model_today["claude-sonnet-5-5"].output == 40


def test_store_appends_new_bytes_without_refetch(tmp_path: Path) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    session_dir = tmp_path / "proj"
    session_dir.mkdir()
    transcript = session_dir / "sess.jsonl"
    transcript.write_text(_record(now, "m1") + "\n")
    store = OhmypiStore(
        runner=_runner({"reports": [_report([_limit()])]}),
        ttl=3600.0,
        binary="/fake/omp",
        sessions_root=tmp_path,
    )
    first = store.snapshot_for("anthropic")
    assert first.today.output == 20
    with transcript.open("a") as handle:
        handle.write(_record(now, "m2") + "\n")
    second = store.snapshot_for("anthropic")
    assert second.today.output == 40
    assert second.sessions_today == 1


def test_store_dedupes_replayed_message_ids(tmp_path: Path) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    session_dir = tmp_path / "proj"
    session_dir.mkdir()
    transcript = session_dir / "sess.jsonl"
    transcript.write_text(_record(now, "m1") + "\n")
    usage = OmpSessionUsage(tmp_path)
    usage.refresh()
    assert usage.usage_for("anthropic").today.output == 20
    # Same transcript rewritten (e.g. compaction) must not double count.
    transcript.write_text(_record(now, "m1") + "\n")
    usage2 = OmpSessionUsage(tmp_path)
    usage2.refresh()
    assert usage2.usage_for("anthropic").today.output == 20


def test_store_splits_families_and_marks_idle_unavailable(
    tmp_path: Path,
) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    session_dir = tmp_path / "proj"
    session_dir.mkdir()
    (session_dir / "sess.jsonl").write_text(
        _record(now, "m1", provider="openai-codex", model="gpt-6.1-sol") + "\n"
    )
    payload = {
        "reports": [
            _report([_limit()]),
            {
                "provider": "openai-codex",
                "fetchedAt": 1792033900957,
                "limits": [_limit("5h", "5 hours", 45.0)],
                "metadata": {"email": "alice@example.com"},
            },
        ]
    }
    store = OhmypiStore(
        runner=_runner(payload),
        ttl=60.0,
        binary="/fake/omp",
        sessions_root=tmp_path,
    )
    snapshots = store.snapshots()
    assert snapshots["openai-codex"].token_usage_available is True
    assert snapshots["openai-codex"].today.output == 20
    idle = snapshots["anthropic"]
    assert idle.token_usage_available is False
    assert idle.quotas


def test_store_without_sessions_dir_reports_unavailable(tmp_path: Path) -> None:
    store = OhmypiStore(
        runner=_runner({"reports": [_report([_limit()])]}),
        ttl=60.0,
        binary="/fake/omp",
        sessions_root=tmp_path / "missing",
    )
    snap = store.snapshot_for("anthropic")
    assert snap.token_usage_available is False
    assert snap.quotas


def test_quota_parse_leaves_usage_flag_to_overlay() -> None:
    snaps = parse_omp_payload({"reports": [_report([_limit()])]})
    assert snaps["anthropic"].token_usage_available is True
