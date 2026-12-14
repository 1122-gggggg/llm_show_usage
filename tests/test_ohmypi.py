import json
import subprocess

from llm_usage_monitor.model import TokenTotals
from llm_usage_monitor.ohmypi import (
    EMPTY_NOTE,
    FAILED_NOTE,
    KNOWN_FAMILIES,
    NOT_INSTALLED_NOTE,
    STALE_NOTE,
    OhmypiStore,
    build_snapshots,
    parse_omp_payload,
)
from llm_usage_monitor.omp_sessions import FamilyUsage
from llm_usage_monitor.providers.ohmypi import OhmypiProvider, build_ohmypi_providers
from llm_usage_monitor.tui import _collect_snapshots


def _limit(
    lid,
    label,
    window_id,
    window_label,
    used_fraction,
    resets_at=1789104885000,
    status="ok",
    shared=False,
):
    return {
        "id": lid,
        "label": label,
        "scope": {"provider": "x", "windowId": window_id, "shared": shared},
        "window": {"id": window_id, "label": window_label, "resetsAt": resets_at},
        "amount": {
            "unit": "percent",
            "remainingFraction": 1.0 - used_fraction,
            "usedFraction": used_fraction,
            "remaining": (1.0 - used_fraction) * 100.0,
            "used": used_fraction * 100.0,
            "limit": 100,
        },
        "status": status,
    }


def _report(provider, email, limits, plan=None, account_id=None):
    metadata = {"email": email}
    if plan:
        metadata["planType"] = plan
    if account_id:
        metadata["accountId"] = account_id
    return {
        "provider": provider,
        "fetchedAt": 1789034542538,
        "limits": limits,
        "metadata": metadata,
    }


def test_single_account_uses_plain_labels() -> None:
    payload = {
        "reports": [
            _report(
                "anthropic",
                "alice@gmail.com",
                [
                    _limit("anthropic:5h", "Claude 5 Hour", "5h", "5 Hour", 0.0),
                    _limit("anthropic:7d", "Claude 7 Day", "7d", "7 Day", 0.79),
                ],
            )
        ]
    }
    snapshots = parse_omp_payload(payload)
    assert set(snapshots) == set(KNOWN_FAMILIES)
    snap = snapshots["anthropic"]
    assert snap.name == "OMP Claude"
    assert [window.label for window in snap.quotas] == ["5h", "週"]
    assert [window.used_percent for window in snap.quotas] == [0.0, 79.0]
    assert snap.plan is None
    assert snap.notes == []


def test_multi_account_antigravity_shows_every_account() -> None:
    payload = {
        "reports": [
            _report(
                "google-antigravity",
                "alice@gmail.com",
                [
                    _limit(
                        "google-antigravity:google:default:gemini-weekly",
                        "Usage (Google)",
                        "weekly",
                        "Weekly",
                        0.93,
                    ),
                    _limit(
                        "google-antigravity:google:default:gemini-5h",
                        "Usage (Google)",
                        "5h",
                        "5 Hour",
                        0.0,
                    ),
                ],
            ),
            _report(
                "google-antigravity",
                "bob@gmail.com",
                [
                    _limit(
                        "google-antigravity:google:default:gemini-weekly",
                        "Usage (Google)",
                        "weekly",
                        "Weekly",
                        0.5,
                    ),
                ],
            ),
        ]
    }
    snap = parse_omp_payload(payload)["google-antigravity"]
    assert snap.name == "OMP Antigravity"
    assert [window.label for window in snap.quotas] == [
        "alice·Gemini 5h",
        "alice·Gemini 週",
        "bob·Gemini 週",
    ]
    assert [window.used_percent for window in snap.quotas] == [0.0, 93.0, 50.0]
    assert snap.plan == "共2帳號"


def test_empty_and_invalid_payloads() -> None:
    for bad in ({}, {"reports": []}, {"reports": "nope"}):
        snapshots = build_snapshots(bad)
        assert all(snap.notes == [EMPTY_NOTE] for snap in snapshots.values())
    snapshots = parse_omp_payload({"__error__": FAILED_NOTE})
    assert all(snap.notes == [EMPTY_NOTE] for snap in snapshots.values())
    snapshots = build_snapshots({"__error__": FAILED_NOTE})
    assert all(snap.notes == [FAILED_NOTE] for snap in snapshots.values())
    snapshots = build_snapshots(None)
    assert all(snap.notes == [NOT_INSTALLED_NOTE] for snap in snapshots.values())


def test_shared_3p_limits_merge_into_one_label() -> None:
    payload = {
        "reports": [
            _report(
                "google-antigravity",
                "alice@gmail.com",
                [
                    _limit(
                        "google-antigravity:anthropic:default:3p-weekly",
                        "Usage (Anthropic)",
                        "weekly",
                        "Weekly",
                        0.0,
                        shared=True,
                    ),
                    _limit(
                        "google-antigravity:openai:default:3p-weekly",
                        "Usage (OpenAI)",
                        "weekly",
                        "Weekly",
                        0.0,
                        shared=True,
                    ),
                ],
            )
        ]
    }
    snap = parse_omp_payload(payload)["google-antigravity"]
    assert [window.label for window in snap.quotas] == ["Claude/GPT 週"]


def test_exhausted_note_carries_account_tag() -> None:
    payload = {
        "reports": [
            _report(
                "openai-codex",
                "alice@gmail.com",
                [
                    _limit(
                        "openai-codex:primary",
                        "30 days",
                        "30d",
                        "30 days",
                        1.0,
                        status="exhausted",
                    )
                ],
                plan="free",
            )
        ]
    }
    snap = parse_omp_payload(payload)["openai-codex"]
    assert [window.label for window in snap.quotas] == ["30天"]
    assert snap.plan == "free"
    assert snap.notes == ["alice·30天 已耗盡"]


def test_grok_build_and_credits_labels() -> None:
    payload = {
        "reports": [
            _report(
                "xai-oauth",
                "alice@gmail.com",
                [
                    _limit(
                        "xai-oauth:credits:1w",
                        "SuperGrok Weekly Credits",
                        "1w",
                        "Weekly",
                        0.77,
                    ),
                    _limit(
                        "xai-oauth:product:grokbuild:1w",
                        "Grok Build (Weekly)",
                        "1w",
                        "Weekly",
                        0.77,
                    ),
                ],
            )
        ]
    }
    snap = parse_omp_payload(payload)["xai-oauth"]
    assert [window.label for window in snap.quotas] == ["Build 週", "點數 週"]


def test_used_fallback_without_fraction() -> None:
    report = _report(
        "opencode-go",
        "alice@gmail.com",
        [
            {
                "id": "monthly",
                "label": "Monthly limit",
                "window": {"id": "monthly", "label": "Monthly", "resetsAt": None},
                "amount": {"unit": "percent", "used": 89},
                "status": "warning",
            }
        ],
        plan="OpenCode Go",
    )
    snap = parse_omp_payload({"reports": [report]})["opencode-go"]
    assert [(window.label, window.used_percent) for window in snap.quotas] == [
        ("月", 89.0)
    ]
    assert snap.plan == "OpenCode Go"


def test_unknown_family_surfaced_on_carrier() -> None:
    payload = {
        "reports": [{"provider": "future-provider", "limits": [], "metadata": {}}]
    }
    snapshots = parse_omp_payload(payload)
    assert snapshots["anthropic"].notes == [
        EMPTY_NOTE,
        "omp 另有未收錄來源（future-provider），請更新 llm-usage",
    ]


def test_store_caches_within_ttl() -> None:
    calls: list[list[str]] = []

    def runner(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"reports": []}), "")

    store = OhmypiStore(runner=runner, ttl=60.0, binary="/fake/omp")
    first = store.snapshots()
    second = store.snapshots()
    assert first is second
    assert [cmd[:3] for cmd in calls] == [["/fake/omp", "usage", "--json"]]


def test_store_refetches_after_ttl() -> None:
    def runner(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"reports": []}), "")

    store = OhmypiStore(runner=runner, ttl=0.0, binary="/fake/omp")
    store.snapshots()
    store.snapshots()
    # ttl=0 forces a refetch; both calls still return well-formed snapshots.
    assert set(store.snapshots()) == set(KNOWN_FAMILIES)


def test_store_reports_missing_binary(monkeypatch) -> None:
    monkeypatch.setattr("llm_usage_monitor.ohmypi.trusted_which", lambda _name: None)
    store = OhmypiStore()
    assert store.snapshot_for("anthropic").notes == [NOT_INSTALLED_NOTE]


def test_store_reports_failed_command() -> None:
    def runner(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, "", "boom")

    store = OhmypiStore(runner=runner, binary="/fake/omp")
    assert store.snapshot_for("anthropic").notes == [FAILED_NOTE]


def test_providers_share_one_store() -> None:
    providers = build_ohmypi_providers()
    assert [(provider.key, provider.name) for provider in providers] == [
        ("ohmypi", "OMP Claude"),
        ("ohmypi", "OMP Codex"),
        ("ohmypi", "OMP Antigravity"),
        ("ohmypi", "OMP Grok"),
        ("ohmypi", "OMP GO"),
    ]
    stores = {id(provider._store) for provider in providers}
    assert len(stores) == 1


def test_shared_store_refreshes_token_usage_once_per_collection() -> None:
    class CountingUsage:
        available = True

        def __init__(self) -> None:
            self.refreshes = 0

        def refresh(self) -> None:
            self.refreshes += 1

        def usage_for(self, family: str) -> FamilyUsage:
            return FamilyUsage(
                today=TokenTotals(input=KNOWN_FAMILIES.index(family) + 1)
            )

    def runner(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"reports": []}), "")

    usage = CountingUsage()
    store = OhmypiStore(
        runner=runner, ttl=60.0, binary="/fake/omp", usage=usage
    )
    providers = build_ohmypi_providers(store)

    snapshots = _collect_snapshots(providers)

    assert usage.refreshes == 1
    assert [snapshot.today.input for snapshot in snapshots] == [1, 2, 3, 4, 5]


def test_provider_snapshot_uses_store() -> None:
    store = OhmypiStore(binary="/fake/omp")
    provider = OhmypiProvider("xai-oauth", store)
    assert provider.key == "ohmypi"
    assert provider.name == "OMP Grok"


def test_truncated_local_parts_stay_distinct() -> None:
    payload = {
        "reports": [
            _report(
                "anthropic",
                "verylongusername1@gmail.com",
                [_limit("anthropic:5h", "Claude 5 Hour", "5h", "5 Hour", 0.1)],
            ),
            _report(
                "anthropic",
                "verylongusername2@gmail.com",
                [_limit("anthropic:5h", "Claude 5 Hour", "5h", "5 Hour", 0.5)],
            ),
        ]
    }
    snap = parse_omp_payload(payload)["anthropic"]
    assert snap.plan == "共2帳號"
    assert [window.used_percent for window in snap.quotas] == [10.0, 50.0]
    tags = [window.label.rsplit("·", 1)[0] for window in snap.quotas]
    assert len(set(tags)) == 2
    assert all("@" not in window.label for window in snap.quotas)


def test_repeated_same_account_report_deduplicates() -> None:
    payload = {
        "reports": [
            _report(
                "anthropic",
                "alice@gmail.com",
                [_limit("anthropic:5h", "Claude 5 Hour", "5h", "5 Hour", 0.1)],
                account_id="id-1",
            ),
            _report(
                "anthropic",
                "alice-renamed@gmail.com",
                [_limit("anthropic:7d", "Claude 7 Day", "7d", "7 Day", 0.5)],
                account_id="id-1",
            ),
        ]
    }
    snap = parse_omp_payload(payload)["anthropic"]
    assert snap.plan is None
    assert [window.label for window in snap.quotas] == ["5h", "週"]


def test_invalid_percentage_kept_as_unknown() -> None:
    bad = _limit("anthropic:5h", "Claude 5 Hour", "5h", "5 Hour", 0.1)
    bad["amount"] = {"unit": "percent", "usedFraction": 1.5, "used": 150.0}
    snap = parse_omp_payload(
        {"reports": [_report("anthropic", "alice@gmail.com", [bad])]}
    )["anthropic"]
    assert [(window.label, window.used_percent) for window in snap.quotas] == [
        ("5h", None)
    ]
    assert snap.notes == []


def test_duplicate_windows_keep_conservative_maximum() -> None:
    bad = _limit("anthropic:5h", "Claude 5 Hour", "5h", "5 Hour", 0.1)
    bad["amount"] = {"unit": "percent", "usedFraction": 1.5, "used": 150.0}
    payload = {
        "reports": [
            _report(
                "anthropic",
                "alice@gmail.com",
                [
                    bad,
                    _limit("anthropic:5h", "Claude 5 Hour", "5h", "5 Hour", 0.2),
                    _limit("anthropic:5h", "Claude 5 Hour", "5h", "5 Hour", 0.8),
                ],
            )
        ]
    }
    snap = parse_omp_payload(payload)["anthropic"]
    assert [(window.label, window.used_percent) for window in snap.quotas] == [
        ("5h", 80.0)
    ]


def test_antigravity_member_identified_without_google_parens() -> None:
    limit = _limit(
        "google-antigravity:google:default:gemini-weekly",
        "Gemini",
        "weekly",
        "Weekly",
        0.14,
    )
    limit["scope"] = {
        "provider": "google-antigravity",
        "projectId": "aicode-consumers",
        "windowId": "weekly",
    }
    snap = parse_omp_payload(
        {"reports": [_report("google-antigravity", "alice@gmail.com", [limit])]}
    )["google-antigravity"]
    assert [window.label for window in snap.quotas] == ["Gemini 週"]


def test_transient_failure_keeps_last_success_with_stale_note() -> None:
    good = {
        "reports": [
            _report(
                "anthropic",
                "alice@gmail.com",
                [_limit("anthropic:5h", "Claude 5 Hour", "5h", "5 Hour", 0.1)],
            )
        ]
    }
    calls = {"count": 0}

    def runner(cmd, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            return subprocess.CompletedProcess(cmd, 0, json.dumps(good), "")
        return subprocess.CompletedProcess(cmd, 1, "", "boom")

    store = OhmypiStore(runner=runner, ttl=0.0, binary="/fake/omp")
    assert store.snapshot_for("anthropic").notes == []
    stale = store.snapshot_for("anthropic")
    assert [(window.label, window.used_percent) for window in stale.quotas] == [
        ("5h", 10.0)
    ]
    assert stale.notes == [STALE_NOTE]


def test_stale_warning_clears_on_recovery() -> None:
    good = {
        "reports": [
            _report(
                "anthropic",
                "alice@gmail.com",
                [_limit("anthropic:5h", "Claude 5 Hour", "5h", "5 Hour", 0.1)],
            )
        ]
    }
    script = ["good", "fail", "good"]

    def runner(cmd, **kwargs):
        kind = script.pop(0)
        if kind == "good":
            return subprocess.CompletedProcess(cmd, 0, json.dumps(good), "")
        return subprocess.CompletedProcess(cmd, 1, "", "boom")

    store = OhmypiStore(runner=runner, ttl=0.0, binary="/fake/omp")
    store.snapshot_for("anthropic")
    assert store.snapshot_for("anthropic").notes == [STALE_NOTE]
    recovered = store.snapshot_for("anthropic")
    assert recovered.notes == []
    assert [(window.label, window.used_percent) for window in recovered.quotas] == [
        ("5h", 10.0)
    ]


def test_successful_empty_payload_clears_retained_quotas() -> None:
    good = {
        "reports": [
            _report(
                "anthropic",
                "alice@gmail.com",
                [_limit("anthropic:5h", "Claude 5 Hour", "5h", "5 Hour", 0.1)],
            )
        ]
    }
    script = ["good", "empty", "fail"]

    def runner(cmd, **kwargs):
        kind = script.pop(0)
        if kind == "good":
            return subprocess.CompletedProcess(cmd, 0, json.dumps(good), "")
        if kind == "empty":
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"reports": []}), "")
        return subprocess.CompletedProcess(cmd, 1, "", "boom")

    store = OhmypiStore(runner=runner, ttl=0.0, binary="/fake/omp")
    store.snapshot_for("anthropic")
    cleared = store.snapshot_for("anthropic")
    assert cleared.quotas == []
    assert cleared.notes == [EMPTY_NOTE]
    failed = store.snapshot_for("anthropic")
    assert failed.quotas == []
    assert failed.notes == [FAILED_NOTE]
