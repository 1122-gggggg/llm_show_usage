import select
import sys
from datetime import UTC, datetime
from io import BytesIO, StringIO, TextIOWrapper
from types import SimpleNamespace

import pytest
from rich.console import Console

from llm_usage_monitor.model import ProviderSnapshot, QuotaWindow, TokenTotals
from llm_usage_monitor.tui import (
    _plain_report,
    _provider_cell,
    _quota_cell,
    _safe_snapshot,
    _wait_key,
    build_table,
    remaining_percent,
    run_live,
    run_once,
)


def test_remaining_percent_inverts_used() -> None:
    assert remaining_percent(0) == 100
    assert remaining_percent(97) == 3
    assert remaining_percent(100) == 0
    assert remaining_percent(float("nan")) is None
    assert remaining_percent(float("inf")) is None
    assert remaining_percent(-0.1) is None
    assert remaining_percent(100.1) is None
    assert remaining_percent("bad") is None


def test_quota_cell_shows_remaining_not_used() -> None:
    cell = _quota_cell(
        [
            QuotaWindow(
                label="週",
                used_percent=97.0,
                resets_at=datetime(2026, 8, 20, 3, 31, tzinfo=UTC),
            )
        ]
    )
    plain = cell.plain
    assert "3%" in plain
    assert "97%" not in plain
    assert "週" in plain


def test_external_text_is_sanitized_in_actual_render_output() -> None:
    escape = "\x1b"
    clipboard_sequence = f"{escape}]52;c;ZmFrZQ=={escape}\\"
    snapshot = ProviderSnapshot(
        name=f"Provider{clipboard_sequence}\r\nName\u202e",
        plan=f"Pro{escape}[31mRed{escape}[0m\u2028Plan",
        quotas=[
            QuotaWindow(
                label="quota\tlabel\ue000",
                used_percent=None,
                resets_at=None,
                detail="detail\x00\r\ninjected\u0378",
            )
        ],
        notes=[f"warning{clipboard_sequence}\r\nfake footer\ud800"],
        by_model_today={
            f"model{escape}[31m red{escape}[0m\u2029name": TokenTotals(input=1)
        },
    )
    output = StringIO()
    console = Console(file=output, width=300, color_system=None, force_terminal=False)
    console.print(build_table([snapshot], None, datetime(2026, 8, 23, tzinfo=UTC)))
    rendered = output.getvalue()

    assert escape not in rendered
    assert "\r" not in rendered
    assert "\u202e" not in rendered
    assert "\ue000" not in rendered
    assert "\u0378" not in rendered
    assert "\ud800" not in rendered
    assert "Provider Name" in rendered
    assert "ProRed Plan" in rendered
    assert "quota label" in rendered
    assert "detail injected" in rendered
    assert "model red name" in rendered
    assert "warning fake footer" in rendered


def test_external_text_is_limited_in_actual_render_output() -> None:
    long_note = "x" * 1_000
    snapshot = ProviderSnapshot(name="Provider", plan=None, notes=[long_note])
    output = StringIO()
    console = Console(file=output, width=400, color_system=None, force_terminal=False)
    console.print(build_table([snapshot], None, datetime(2026, 8, 23, tzinfo=UTC)))
    rendered = output.getvalue()

    assert long_note not in rendered
    assert "x" * 239 + "…" in rendered
    assert "x" * 240 not in rendered


def test_plain_report_preserves_all_values_without_table_cropping() -> None:
    snapshot = ProviderSnapshot(
        name="Provider",
        plan="Pro",
        quotas=[QuotaWindow("週", 12.5, datetime(2026, 8, 24, tzinfo=UTC), "10/20")],
        today=TokenTotals(
            input=123_456, output=78_901, cached_input=234, cache_write=56, reasoning=7
        ),
        week=TokenTotals(
            input=987_654,
            output=321_098,
            cached_input=765,
            cache_write=43,
            reasoning=21,
        ),
        sessions_today=12,
        notes=["warning"],
    )

    report = _plain_report([snapshot], datetime(2026, 8, 23, tzinfo=UTC))

    for value in (
        "123456",
        "78901",
        "234",
        "56",
        "7",
        "987654",
        "321098",
        "765",
        "43",
        "21",
    ):
        assert value in report
    assert "remaining=87.5%" in report
    assert "warning=warning" in report


def test_invalid_quota_value_renders_unknown_instead_of_full() -> None:
    cell = _quota_cell([QuotaWindow("週", float("nan"), None)])

    assert "unknown" in cell.plain

    missing = _quota_cell([QuotaWindow("5h", None, None)])
    assert "unknown" in missing.plain
    assert "100%" not in cell.plain


def test_snapshot_exception_does_not_expose_message() -> None:
    class BrokenProvider:
        name = "Broken"
        key = "broken"

        def snapshot(self) -> ProviderSnapshot:
            raise ValueError("sentinel-secret")

    snapshot = _safe_snapshot(BrokenProvider())

    assert snapshot.notes == ["ValueError: snapshot failed"]
    assert "sentinel-secret" not in "".join(snapshot.notes)


def test_unknown_quota_is_not_reported_as_ok() -> None:
    snapshot = ProviderSnapshot(
        name="Provider",
        plan=None,
        quotas=[QuotaWindow("配額", None, None)],
    )

    assert "[UNKNOWN]" in _provider_cell(snapshot).plain
    assert "[OK]" not in _provider_cell(snapshot).plain


def test_mixed_unknown_quota_takes_precedence_over_ok() -> None:
    snapshot = ProviderSnapshot(
        name="Provider",
        plan=None,
        quotas=[
            QuotaWindow("known", 50, None),
            QuotaWindow("unknown", None, None),
        ],
    )

    assert "[UNKNOWN]" in _provider_cell(snapshot).plain
    assert "[OK]" not in _provider_cell(snapshot).plain


def test_low_quota_takes_precedence_over_mixed_unknown() -> None:
    snapshot = ProviderSnapshot(
        name="Provider",
        plan=None,
        quotas=[
            QuotaWindow("low", 95, None),
            QuotaWindow("unknown", None, None),
        ],
    )

    assert "[LOW]" in _provider_cell(snapshot).plain
    assert "[UNKNOWN]" not in _provider_cell(snapshot).plain


@pytest.mark.parametrize("width", [32, 40, 72, 119, 120, 180])
def test_responsive_dashboard_preserves_quota_and_usage_values(width: int) -> None:
    snapshots = [
        ProviderSnapshot(
            name="OMP Codex",
            plan="Plus",
            quotas=[
                QuotaWindow("alice·5 小時", 97, None),
                QuotaWindow("bob·本週", 0, datetime(2026, 8, 24, 3, 31, tzinfo=UTC)),
                QuotaWindow("unknown-window", None, None, "awaiting quota"),
            ],
            today=TokenTotals(input=123_456, output=789),
            week=TokenTotals(input=654_321, output=987),
            cost_today=1.25,
            by_model_today={"gpt-5-codex": TokenTotals(input=111, output=222)},
        ),
        ProviderSnapshot(name="OMP Copilot", plan=None, notes=["login required"]),
    ]
    output = StringIO()
    Console(file=output, width=width, color_system=None, force_terminal=False).print(
        build_table(snapshots, None, datetime(2026, 8, 23, tzinfo=UTC))
    )

    rendered = "".join(
        char for char in output.getvalue() if not char.isspace() and char != "│"
    )
    for value in (
        "OMPCodex",
        "OMPCopilot",
        "alice·5小時",
        "bob·本週",
        "3%",
        "100%",
        "unknown-window",
        "awaitingquota",
        "↑123.5k",
        "↓789",
        "↑654.3k",
        "↓987",
        "$1.2500",
        "gpt-5-codex",
        "↑111",
        "↓222",
        "loginrequired",
        datetime(2026, 8, 24, 3, 31, tzinfo=UTC).astimezone().strftime("%m-%d%H:%M"),
    ):
        assert value in rendered


@pytest.mark.parametrize("width", [32, 120])
def test_quota_only_source_does_not_claim_zero_token_usage(width: int) -> None:
    snapshot = ProviderSnapshot(
        name="Quota source",
        plan=None,
        quotas=[QuotaWindow("weekly", 25, None)],
        token_usage_available=False,
    )
    output = StringIO()
    Console(file=output, width=width, color_system=None).print(
        build_table([snapshot], None, datetime(2026, 8, 23, tzinfo=UTC))
    )
    assert "75%" in output.getvalue()
    assert "↑0" not in output.getvalue()
    assert "↓0" not in output.getvalue()
    assert "tokens" not in output.getvalue()


def test_mixed_sources_preserve_real_zero_and_unknown_token_usage() -> None:
    snapshots = [
        ProviderSnapshot(name="Quota only", plan=None, token_usage_available=False),
        ProviderSnapshot(
            name="Local logs",
            plan=None,
            today=TokenTotals(input=1234),
            week=TokenTotals(input=9876),
        ),
    ]
    output = StringIO()
    Console(file=output, width=160, color_system=None).print(
        build_table(snapshots, None, datetime(2026, 8, 23, tzinfo=UTC))
    )
    rows = output.getvalue().splitlines()
    quota_row = next(row for row in rows if "Quota only" in row)
    log_row = next(row for row in rows if "Local logs" in row)
    assert quota_row.count("—") == 2
    assert "↑1.2k" in log_row
    assert "↑9.9k" in log_row
    assert "↓0" in log_row


@pytest.mark.parametrize(
    ("used", "expected"),
    [(0, "100%"), (0.01, ">99%"), (99.99, "<1%"), (100, "0%")],
)
def test_quota_display_distinguishes_near_endpoints(used: float, expected: str) -> None:
    assert _quota_cell([QuotaWindow("weekly", used, None)]).plain.split()[0] == expected


def test_decode_key_maps_single_keys_and_arrows() -> None:
    from llm_usage_monitor.tui import _decode_key

    assert _decode_key(b"j") == "j"
    assert _decode_key(b"K") == "k"
    assert _decode_key(b"q") == "q"
    assert _decode_key(b"l") == "l"
    assert _decode_key(b"G") == "G"
    assert _decode_key(b"\x1b[A") == "k"
    assert _decode_key(b"\x1b[B") == "j"
    assert _decode_key(b"\x1b[5~") == "pageup"
    assert _decode_key(b"\x1b[6~") == "pagedown"
    assert _decode_key(b"\x1b[H") == "home"
    assert _decode_key(b"\x1b[F") == "end"
    assert _decode_key(b"x") is None
    assert _decode_key(b"") is None


def test_quota_only_plain_report_marks_usage_unavailable() -> None:
    snapshot = ProviderSnapshot(
        name="Quota source",
        plan=None,
        quotas=[QuotaWindow("weekly", 25, None)],
        token_usage_available=False,
    )
    report = _plain_report([snapshot], datetime(2026, 8, 23, tzinfo=UTC))
    assert "token_usage=unavailable" in report
    assert "today" not in report
    assert "sessions_today" not in report


def test_pinned_header_stays_visible_with_scrolled_body() -> None:
    snapshots = [
        ProviderSnapshot(
            name=f"Provider {index}",
            plan=None,
            quotas=[QuotaWindow("weekly", 25, None)],
        )
        for index in range(6)
    ]
    snapshots[-1].notes = ["last-source-warning"]
    dashboard = build_table(
        snapshots, 10, datetime(2026, 8, 23, tzinfo=UTC), key_hint=True
    )
    dashboard.scroll = 10_000
    output = StringIO()
    Console(file=output, width=60, height=12, color_system=None).print(dashboard)
    rendered = output.getvalue()
    assert "LLM LIMITS" in rendered
    assert "last-source-warning" in rendered
    assert "Provider 0" not in rendered
    assert len(rendered.splitlines()) <= 12


def test_navigation_extra_keys_do_not_requery_providers(monkeypatch) -> None:
    keys = iter(["pagedown", "pageup", "home", "end", "g", "G", "x", "q"])
    monkeypatch.setattr("llm_usage_monitor.tui._wait_key", lambda _timeout: next(keys))
    renders = []

    def fake_render(_providers, _interval, **_kwargs):
        renders.append(1)
        return SimpleNamespace(scroll=0)

    monkeypatch.setattr("llm_usage_monitor.tui.render_once", fake_render)
    monkeypatch.setattr("rich.live.Live", _fake_live_class([]))

    run_live([], 10.0)

    assert renders == [1]


def test_scroll_reaches_last_source_and_clamps_after_resize() -> None:
    snapshots = [
        ProviderSnapshot(
            name=f"Provider {index}",
            plan=None,
            quotas=[QuotaWindow("weekly", 25, None)],
        )
        for index in range(6)
    ]
    snapshots[-1].notes = ["last-source-warning"]
    dashboard = build_table(
        snapshots, 10, datetime(2026, 8, 23, tzinfo=UTC), key_hint=True
    )
    output = StringIO()
    console = Console(file=output, width=40, height=12, color_system=None)
    console.print(dashboard)
    assert "Provider 0" in output.getvalue()
    assert "last-source-warning" not in output.getvalue()
    assert len(output.getvalue().splitlines()) <= 12

    output.seek(0)
    output.truncate()
    dashboard.scroll = 10_000
    console.print(dashboard)
    assert "last-source-warning" in output.getvalue()
    assert len(output.getvalue().splitlines()) <= 12
    assert 0 < dashboard.scroll < 10_000

    output.seek(0)
    output.truncate()
    Console(file=output, width=120, height=200, color_system=None).print(dashboard)
    assert dashboard.scroll == 0
    assert "Provider 0" in output.getvalue()
    assert "Provider 5" in output.getvalue()
    assert "last-source-warning" in output.getvalue()


def test_extreme_provider_timestamps_do_not_crash_rendering() -> None:
    extreme = datetime.max.replace(tzinfo=UTC)
    snapshot = ProviderSnapshot(
        name="Provider",
        plan=None,
        quotas=[QuotaWindow("週", 50, extreme)],
        last_event=extreme,
    )

    report = _plain_report([snapshot], datetime(2026, 8, 23, tzinfo=UTC))
    output = StringIO()
    Console(file=output, width=120, force_terminal=False).print(
        build_table([snapshot], None, datetime(2026, 8, 23, tzinfo=UTC))
    )

    assert "Provider" in report
    assert "Provider" in output.getvalue()


def test_run_once_uses_plain_output_when_force_color_marks_pipe_terminal(
    monkeypatch,
) -> None:
    output = StringIO()
    output.isatty = lambda: False
    console = SimpleNamespace(
        file=output,
        is_terminal=True,
        is_dumb_terminal=False,
        print=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("Rich table should not be used for a pipe")
        ),
    )
    monkeypatch.setattr("llm_usage_monitor.tui.Console", lambda: console)

    run_once([])

    assert output.getvalue().startswith("LLM LIMITS")


def test_run_once_silences_non_tty_broken_pipe(monkeypatch) -> None:
    class BrokenPipe:
        def __init__(self, fail_on: str) -> None:
            self.fail_on = fail_on

        def isatty(self) -> bool:
            return False

        def write(self, _text: str) -> None:
            if self.fail_on == "write":
                raise BrokenPipeError

        def flush(self) -> None:
            if self.fail_on == "flush":
                raise BrokenPipeError

    for fail_on in ("write", "flush"):
        output = BrokenPipe(fail_on)
        console = SimpleNamespace(
            file=output,
            is_terminal=False,
            is_dumb_terminal=False,
            print=lambda *_args, **_kwargs: None,
        )
        monkeypatch.setattr(
            "llm_usage_monitor.tui.Console", lambda console=console: console
        )

        run_once([])


def test_plain_output_falls_back_for_non_utf8_stream(monkeypatch) -> None:
    raw = BytesIO()
    output = TextIOWrapper(raw, encoding="cp1252", errors="strict")
    console = SimpleNamespace(
        file=output,
        is_terminal=False,
        is_dumb_terminal=False,
        print=lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr("llm_usage_monitor.tui.Console", lambda: console)

    run_once(
        [
            SimpleNamespace(
                name="來源",
                key="source",
                snapshot=lambda: ProviderSnapshot(name="來源", plan=None),
            )
        ]
    )
    output.flush()

    assert b"\\u" in raw.getvalue()


def test_live_refresh_uses_fixed_deadlines(monkeypatch) -> None:
    class StopLoop(Exception):
        pass

    now = [0.0]
    starts: list[float] = []

    def fake_render(_providers, _interval, **_kwargs):
        starts.append(now[0])
        if len(starts) == 4:
            raise StopLoop
        now[0] += 2.0
        return SimpleNamespace(scroll=0)

    class FakeLive:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            pass

        def update(self, *_args, **_kwargs) -> None:
            pass

    monkeypatch.setattr("llm_usage_monitor.tui.render_once", fake_render)
    monkeypatch.setattr("rich.live.Live", FakeLive)
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    monkeypatch.setattr(
        "llm_usage_monitor.tui._wait_key",
        lambda seconds: now.__setitem__(0, now[0] + seconds),
    )

    with pytest.raises(StopLoop):
        run_live([], 10.0)

    assert starts == [0.0, 10.0, 20.0, 30.0]


def test_wait_key_sleeps_through_timeout_without_tty(monkeypatch) -> None:
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    sleeps: list[float] = []
    monkeypatch.setattr("time.sleep", lambda seconds: sleeps.append(seconds))

    assert _wait_key(5.0) is None
    assert sleeps == [5.0]


def test_live_enters_and_restores_cbreak_terminal(monkeypatch) -> None:
    events: list[str] = []

    class FakeCbreak:
        def __enter__(self):
            events.append("cbreak-enter")
            return self

        def __exit__(self, *args):
            events.append("cbreak-exit")

        def disable(self):
            events.append("disable")

        def enable(self):
            events.append("enable")

    keys = iter(["k", "q"])
    monkeypatch.setattr("llm_usage_monitor.tui._wait_key", lambda _timeout: next(keys))
    monkeypatch.setattr(
        "llm_usage_monitor.tui.render_once",
        lambda *_args, **_kwargs: SimpleNamespace(scroll=0),
    )
    monkeypatch.setattr("llm_usage_monitor.tui._Cbreak", FakeCbreak)
    monkeypatch.setattr("rich.live.Live", _fake_live_class(events))

    run_live([], 10.0)

    assert events[:2] == ["cbreak-enter", "enter"]
    assert events[-2:] == ["exit", "cbreak-exit"]


def test_wait_key_reads_raw_single_key_without_enter(monkeypatch) -> None:
    monkeypatch.setattr("llm_usage_monitor.tui.os", SimpleNamespace(name="posix"))
    fake_stdin = SimpleNamespace(isatty=lambda: True, fileno=lambda: 7)
    monkeypatch.setattr(sys, "stdin", fake_stdin)
    monkeypatch.setattr(select, "select", lambda *_args, **_kwargs: ([7], [], []))
    monkeypatch.setattr("llm_usage_monitor.tui._read_posix_key", lambda _fd: b"l")

    assert _wait_key(5.0) == "l"


def test_wait_key_ignores_unknown_key_without_refresh(monkeypatch) -> None:
    monkeypatch.setattr("llm_usage_monitor.tui.os", SimpleNamespace(name="posix"))
    fake_stdin = SimpleNamespace(isatty=lambda: True, fileno=lambda: 7)
    monkeypatch.setattr(sys, "stdin", fake_stdin)
    monkeypatch.setattr(select, "select", lambda *_args, **_kwargs: ([7], [], []))
    monkeypatch.setattr("llm_usage_monitor.tui._read_posix_key", lambda _fd: b"x")

    assert _wait_key(5.0) is None


def _fake_live_class(events: list[str]):
    class FakeLive:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def __enter__(self):
            events.append("enter")
            return self

        def __exit__(self, *_args) -> None:
            events.append("exit")

        def update(self, *_args, **_kwargs) -> None:
            events.append("update")

        def stop(self) -> None:
            events.append("stop")

        def start(self) -> None:
            events.append("start")

    return FakeLive


def test_live_quits_on_q_key(monkeypatch) -> None:
    keys = iter(["q"])
    monkeypatch.setattr("llm_usage_monitor.tui._wait_key", lambda _timeout: next(keys))
    monkeypatch.setattr(
        "llm_usage_monitor.tui.render_once", lambda *_args, **_kwargs: "rendered"
    )
    events: list[str] = []
    monkeypatch.setattr("rich.live.Live", _fake_live_class(events))

    run_live([], 10.0)

    assert events == ["enter", "exit"]


def test_live_ignores_early_keys_without_delaying_refresh(monkeypatch) -> None:
    now = [0.0]
    starts: list[float] = []
    keys = iter([(1.0, "x"), (2.0, None), (10.0, None), (11.0, "q")])

    def wait_key(_timeout):
        now[0], key = next(keys)
        return key

    def render(_providers, _interval, **_kwargs):
        starts.append(now[0])
        return SimpleNamespace(scroll=0)

    monkeypatch.setattr("time.monotonic", lambda: now[0])
    monkeypatch.setattr("llm_usage_monitor.tui._wait_key", wait_key)
    monkeypatch.setattr("llm_usage_monitor.tui.render_once", render)
    monkeypatch.setattr("rich.live.Live", _fake_live_class([]))

    run_live([], 10.0)

    assert starts == [0.0, 10.0]


def test_live_login_runs_menu_and_resumes_on_l_key(monkeypatch) -> None:
    keys = iter(["l", "q"])
    monkeypatch.setattr("llm_usage_monitor.tui._wait_key", lambda _timeout: next(keys))
    monkeypatch.setattr(
        "llm_usage_monitor.tui.render_once",
        lambda *_args, **_kwargs: SimpleNamespace(scroll=0),
    )
    events: list[str] = []
    monkeypatch.setattr("rich.live.Live", _fake_live_class(events))
    terminals = []

    class FakeCbreak:
        def __init__(self) -> None:
            self.active = False
            terminals.append(self)

        def __enter__(self):
            self.active = True
            return self

        def __exit__(self, *_args) -> None:
            self.active = False

        def disable(self) -> None:
            self.active = False

        def enable(self) -> None:
            self.active = True

    monkeypatch.setattr("llm_usage_monitor.tui._Cbreak", FakeCbreak)
    calls: dict[str, object] = {}

    def fake_sessions(wanted, *, select, printer, sources):
        calls["wanted"] = wanted
        calls["terminal_active"] = terminals[0].active
        events.append("login-menu")
        return []

    monkeypatch.setattr("llm_usage_monitor.tui.ensure_sessions", fake_sessions)

    run_live([SimpleNamespace(key="codex", name="Codex")], 10.0)

    assert events == ["enter", "stop", "login-menu", "start", "update", "exit"]
    assert calls["wanted"] == {"codex"}
    assert calls["terminal_active"] is False
    assert len(terminals) == 1
    assert terminals[0].active is False
