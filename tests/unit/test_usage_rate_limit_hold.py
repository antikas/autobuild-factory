"""A rate-limited meter is left alone for longer than the sharing window, and
the two-provider meter answers a probe without reading a provider."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from autobuild.adapters.claude_usage import CLAUDE_SUBSCRIPTION_METER, rate_limited_reading
from autobuild.adapters.codex_subscription import CompositeUsageMeterAdapter
from autobuild.adapters.usage_cache import (
    CACHE_SECONDS,
    RATE_LIMIT_HOLD_SECONDS,
    SharedUsageMeterCache,
)
from autobuild.domain import AdapterIdentity, UsageFailure, UsageLimit, UsageLimitKind, UsageReading
from autobuild.testing import FakeUsageMeter

METER = "meter-a"
FETCHED = datetime(2026, 11, 23, 8, 0, tzinfo=UTC)
RESET = "2026-11-30T06:00:00+00:00"


class Clock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment


def good(fetched: datetime) -> UsageReading:
    return UsageReading(
        METER, True, (UsageLimit(UsageLimitKind.WEEKLY_ALL, 3, RESET),), "", False, fetched.isoformat()
    )


def failed(error: str) -> UsageReading:
    return UsageReading.failed(METER, error, FETCHED.isoformat())


def fake_meter(*script: UsageReading) -> FakeUsageMeter:
    return FakeUsageMeter(AdapterIdentity("meter", "1", frozenset({"test"})), readings={METER: list(script)})


def second_read(tmp_path: Path, first: UsageReading, age: float) -> tuple[FakeUsageMeter, UsageReading]:
    later = FETCHED + timedelta(seconds=age)
    inner = fake_meter(first, good(later))
    clock = Clock(FETCHED)
    SharedUsageMeterCache(inner, tmp_path, now=clock).read(METER)
    clock.moment = later
    return inner, SharedUsageMeterCache(inner, tmp_path, now=clock).read(METER)


def test_the_hold_is_longer_than_the_sharing_window() -> None:
    assert RATE_LIMIT_HOLD_SECONDS > CACHE_SECONDS


@pytest.mark.parametrize("age", [CACHE_SECONDS + 1, RATE_LIMIT_HOLD_SECONDS - 1])
def test_a_rate_limited_meter_is_not_asked_again_during_the_hold(tmp_path: Path, age: float) -> None:
    inner, reading = second_read(tmp_path, failed("meter returned error rate_limit_error"), age)

    assert inner.reads == [METER]
    assert not reading.ok and "rate_limit" in reading.error


def test_a_rate_limited_meter_is_asked_again_once_the_hold_has_passed(tmp_path: Path) -> None:
    inner, reading = second_read(
        tmp_path, failed("meter returned error rate_limit_error"), RATE_LIMIT_HOLD_SECONDS + 1
    )

    assert inner.reads == [METER, METER]
    assert reading.ok


def test_another_failure_keeps_the_ordinary_sharing_window(tmp_path: Path) -> None:
    inner, reading = second_read(tmp_path, failed("meter transport failed (exit 28)"), CACHE_SECONDS + 1)

    assert inner.reads == [METER, METER]
    assert reading.ok


def test_zero_retry_is_shared_until_due_then_one_fresh_read_is_shared(tmp_path: Path) -> None:
    limited = rate_limited_reading(CLAUDE_SUBSCRIPTION_METER, "0", FETCHED.isoformat())
    assert limited.failure is UsageFailure.RATE_LIMITED
    assert limited.retry_at == (FETCHED + timedelta(seconds=120)).isoformat()

    earlier = UsageReading(
        CLAUDE_SUBSCRIPTION_METER, True, (), "", False, (FETCHED - timedelta(seconds=60)).isoformat()
    )
    fresh = UsageReading(
        CLAUDE_SUBSCRIPTION_METER, True, (), "", False, (FETCHED + timedelta(seconds=120)).isoformat()
    )
    inner = FakeUsageMeter(AdapterIdentity("meter", "1"), readings={
        CLAUDE_SUBSCRIPTION_METER: [earlier, limited, fresh],
    })
    clock = Clock(FETCHED - timedelta(seconds=60))
    first = SharedUsageMeterCache(inner, tmp_path, now=clock)
    second = SharedUsageMeterCache(inner, tmp_path, now=clock)
    assert first.read(CLAUDE_SUBSCRIPTION_METER) == earlier
    clock.moment = FETCHED
    assert first.read(CLAUDE_SUBSCRIPTION_METER) == limited
    assert second.last_good(CLAUDE_SUBSCRIPTION_METER) == earlier
    for age in (0, 61, 119):
        clock.moment = FETCHED + timedelta(seconds=age)
        assert first.read(CLAUDE_SUBSCRIPTION_METER) == limited
        assert second.read(CLAUDE_SUBSCRIPTION_METER) == limited
        assert inner.reads == [CLAUDE_SUBSCRIPTION_METER] * 2
    clock.moment = FETCHED + timedelta(seconds=120)
    assert first.read(CLAUDE_SUBSCRIPTION_METER) == fresh
    assert second.read(CLAUDE_SUBSCRIPTION_METER) == fresh
    assert inner.reads == [CLAUDE_SUBSCRIPTION_METER] * 3


def test_another_meter_keeps_its_own_sharing_window(tmp_path: Path) -> None:
    limited = UsageReading.rate_limited(METER, (FETCHED + timedelta(seconds=120)).isoformat(), FETCHED.isoformat())
    other = "meter-b"
    first_other = UsageReading(other, True, (), "", False, FETCHED.isoformat())
    next_other = UsageReading(other, True, (), "", False, (FETCHED + timedelta(seconds=60)).isoformat())
    inner = FakeUsageMeter(AdapterIdentity("meter", "1"), readings={METER: [limited], other: [first_other, next_other]})
    clock = Clock(FETCHED)
    cache = SharedUsageMeterCache(inner, tmp_path, now=clock)
    assert cache.read(METER) == limited
    assert cache.read(other) == first_other
    clock.moment += timedelta(seconds=60)
    assert cache.read(METER) == limited
    assert cache.read(other) == next_other
    assert inner.reads == [METER, other, other]


class ProviderMeter:
    """A provider meter that counts its reads and has no probe of its own."""

    def __init__(self, meter_id: str) -> None:
        self.meter_ids = frozenset({meter_id})
        self.reads: list[str] = []

    def read(self, meter_id: str) -> UsageReading:
        self.reads.append(meter_id)
        return good(FETCHED)


def test_the_two_provider_meter_answers_a_probe_without_reading_a_provider(tmp_path: Path) -> None:
    first, second = ProviderMeter(METER), ProviderMeter("meter-b")
    composite = CompositeUsageMeterAdapter(first, second)

    probe = SharedUsageMeterCache(composite, tmp_path).probe()

    assert probe.available is True
    assert first.reads == [] and second.reads == []


def test_a_two_provider_meter_with_no_meter_is_unavailable() -> None:
    assert CompositeUsageMeterAdapter().probe().available is False
