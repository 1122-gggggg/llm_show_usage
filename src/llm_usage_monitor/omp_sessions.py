"""Live token totals from Oh My Pi's own session transcripts.

``omp usage --json`` reports quota windows but no token counts. The OMP
agent itself logs every assistant turn (with per-call ``usage``) to
``~/.omp/agent/sessions/*/*.jsonl``, so those transcripts are the live
source for 今日/本週 tokens. This module incrementally aggregates them
per OMP family using the same reader/bucket machinery as the standalone
CLI providers.

Only depth-1 transcript files (``sessions/*/*.jsonl``) are scanned:
deeper files are per-task artifacts whose message ids never overlap the
transcript, and the transcript is the authoritative turn log.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from llm_usage_monitor.aggregate import (
    add_to_buckets,
    local_period,
    parse_iso,
    period_requires_replay,
)
from llm_usage_monitor.model import TokenTotals
from llm_usage_monitor.scan import CachedGlob, IncrementalJsonlReader

#: OMP session ``message.provider`` values mapped to quota families.
#: ``opencode-zen`` is the same GO backend under a different gateway id.
SESSION_PROVIDER_FAMILY = {
    "anthropic": "anthropic",
    "openai-codex": "openai-codex",
    "google-antigravity": "google-antigravity",
    "xai-oauth": "xai-oauth",
    "opencode-go": "opencode-go",
    "opencode-zen": "opencode-go",
}

_MAX_TOKEN_COUNT = 2**63 - 1


def default_sessions_root() -> Path:
    """Return the OMP session transcript directory honouring env override."""
    override = os.environ.get("OMP_SESSIONS_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".omp" / "agent" / "sessions"


def _token_count(value: Any) -> int | None:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        count = int(value)
    except (OverflowError, ValueError):
        return None
    return count if 0 <= count <= _MAX_TOKEN_COUNT and count == value else None


def _cost_total(value: Any) -> float | None:
    if not isinstance(value, dict):
        return None
    total = value.get("total")
    if isinstance(total, bool) or not isinstance(total, (int, float)):
        return None
    total = float(total)
    return total if math.isfinite(total) and total >= 0 else None


def parse_session_line(
    line: str,
) -> tuple[str, datetime, str, TokenTotals, str, float | None] | None:
    """Parse one OMP transcript line into an attributable token delta."""
    if '"assistant"' not in line:
        return None
    try:
        rec = json.loads(line)
    except (RecursionError, ValueError):
        return None
    if not isinstance(rec, dict) or rec.get("type") != "message":
        return None
    message = rec.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return None
    provider = message.get("provider")
    family = SESSION_PROVIDER_FAMILY.get(provider) if isinstance(provider, str) else None
    if family is None:
        return None
    usage = message.get("usage")
    if not isinstance(usage, dict) or not usage:
        return None
    msg_id = rec.get("id")
    if not isinstance(msg_id, str) or not msg_id:
        return None
    raw_ts = rec.get("timestamp")
    if not isinstance(raw_ts, str) or not raw_ts:
        return None
    try:
        ts = parse_iso(raw_ts)
    except (OverflowError, ValueError):
        return None
    counts = [
        _token_count(usage.get(key))
        for key in ("input", "output", "cacheRead", "cacheWrite")
    ]
    if any(count is None for count in counts):
        return None
    reasoning = _token_count(usage.get("reasoningTokens"))
    if reasoning is None:
        return None
    input_tokens, output_tokens, cached_input, cache_write = counts
    assert input_tokens is not None
    assert output_tokens is not None
    assert cached_input is not None
    assert cache_write is not None
    assert reasoning is not None
    model = message.get("model")
    if model is None or model == "":
        model = "unknown"
    elif not isinstance(model, str):
        return None
    # ``output`` is kept as reported; ``reasoningTokens`` is tracked
    # separately because OMP does not document whether it is included.
    delta = TokenTotals(
        input=input_tokens,
        output=output_tokens,
        cached_input=cached_input,
        cache_write=cache_write,
        reasoning=reasoning,
    )
    return msg_id, ts, family, delta, model, _cost_total(usage.get("cost"))


@dataclass
class FamilyUsage:
    today: TokenTotals = field(default_factory=TokenTotals)
    week: TokenTotals = field(default_factory=TokenTotals)
    by_model_today: dict[str, TokenTotals] = field(default_factory=dict)
    sessions_today: set[str] = field(default_factory=set)
    last_event: datetime | None = None
    cost_today: float | None = None


class OmpSessionUsage:
    """Incremental per-family token aggregator over OMP transcripts."""

    def __init__(
        self,
        root: Path | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.root = root if root is not None else default_sessions_root()
        self._clock = clock or (lambda: datetime.now(UTC))
        self._reader = IncrementalJsonlReader()
        self._files = CachedGlob("*/*.jsonl")
        self._seen_ids: set[str] = set()
        self._families: dict[str, FamilyUsage] = {}
        self._day = None
        self._iso_week = None
        self._period = None
        self.available = False

    def refresh(self) -> None:
        """Consume newly written transcript bytes into per-family buckets."""
        now = self._clock()
        period = local_period(now)
        if self._period is not None and period_requires_replay(self._period, period):
            self._reset()
        self._period = period
        self._roll(now)
        if not self.root.exists():
            self.available = False
            return
        self.available = True
        cutoff = _week_start_timestamp(now)
        paths = [path for path in self._files.list(self.root) if _fresh(path, cutoff)]
        self._reader.prune(set(paths))
        for path in paths:
            for line in self._reader.iter_new(path):
                parsed = parse_session_line(line)
                if parsed is None:
                    continue
                msg_id, ts, family, delta, model, cost = parsed
                now = self._clock()
                self._roll(now)
                try:
                    local_ts = ts.astimezone()
                    local_now = now.astimezone()
                except (OSError, OverflowError, ValueError):
                    continue
                track = local_ts.isocalendar()[:2] == local_now.isocalendar()[:2]
                if track and msg_id in self._seen_ids:
                    continue
                buckets = self._families.setdefault(family, FamilyUsage())
                add_to_buckets(buckets.today, buckets.week, ts, delta, now)
                if local_ts.date() == local_now.date():
                    bucket = buckets.by_model_today.setdefault(model, TokenTotals())
                    bucket.add(delta)
                    buckets.sessions_today.add(path.stem)
                    if cost is not None:
                        buckets.cost_today = (buckets.cost_today or 0.0) + cost
                if track:
                    if buckets.last_event is None or ts > buckets.last_event:
                        buckets.last_event = ts
                    self._seen_ids.add(msg_id)

    def usage_for(self, family: str) -> FamilyUsage:
        """Return a detached copy of one family's current usage buckets."""
        buckets = self._families.get(family)
        if buckets is None:
            return FamilyUsage()
        return FamilyUsage(
            today=replace(buckets.today),
            week=replace(buckets.week),
            by_model_today={
                model: replace(totals)
                for model, totals in buckets.by_model_today.items()
            },
            sessions_today=set(buckets.sessions_today),
            last_event=buckets.last_event,
            cost_today=buckets.cost_today,
        )

    def _reset(self) -> None:
        self._reader = IncrementalJsonlReader()
        self._seen_ids = set()
        self._families = {}
        self._day = None
        self._iso_week = None

    def _roll(self, now: datetime) -> None:
        local = now.astimezone()
        day = local.date()
        week = local.isocalendar()[:2]
        if self._day != day:
            for buckets in self._families.values():
                buckets.today = TokenTotals()
                buckets.by_model_today = {}
                buckets.sessions_today = set()
                buckets.cost_today = None
            self._day = day
        if self._iso_week != week:
            for buckets in self._families.values():
                buckets.week = TokenTotals()
            self._seen_ids.clear()
            self._iso_week = week


def _week_start_timestamp(now: datetime) -> float:
    """Epoch of the local Monday 00:00 covering ``now``."""
    local = now.astimezone()
    monday = (local - timedelta(days=local.weekday())).date()
    start = datetime(monday.year, monday.month, monday.day).astimezone()
    return start.timestamp()


def _fresh(path: Path, cutoff: float) -> bool:
    """Whether a transcript may hold events from the current week."""
    try:
        return path.stat().st_mtime >= cutoff
    except OSError:
        return True
