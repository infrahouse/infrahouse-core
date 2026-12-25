"""The clock a lease is counted on goes on while the host is suspended, on Linux and on macOS."""

import sys
import time

import pytest

from infrahouse_core.aws import s3_lock
from infrahouse_core.aws.s3_lock import HostClock


def test_lock_counts_on_the_host_clock():
    """The lock module's clock is HostClock, not ``time.monotonic()``, which stands still while the host sleeps."""
    assert s3_lock.monotonic == HostClock.seconds
    assert s3_lock.monotonic != time.monotonic


def test_this_platform_has_a_clock_that_counts_suspension():
    """On the platform the tests run on, Linux or macOS, the clock is the one that goes on while the host sleeps."""
    expected = {"linux": "CLOCK_BOOTTIME", "darwin": "CLOCK_MONOTONIC_RAW"}[sys.platform]
    assert HostClock.clock_id() == getattr(time, expected)
    first, second = HostClock.seconds(), HostClock.seconds()
    assert 0 < first <= second
    assert second == pytest.approx(time.clock_gettime(getattr(time, expected)), abs=1)


@pytest.mark.parametrize(
    "platform, clock_name, clock_id",
    [("linux", "CLOCK_BOOTTIME", 7), ("darwin", "CLOCK_MONOTONIC_RAW", 4)],
)
def test_each_platform_reads_its_clock_that_counts_suspension(monkeypatch, platform, clock_name, clock_id):
    """Linux reads CLOCK_BOOTTIME and macOS CLOCK_MONOTONIC_RAW: both count the time the host was suspended."""
    asked = []

    def clock_gettime(asked_id: int) -> float:
        asked.append(asked_id)
        return 532754.7

    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(time, clock_name, clock_id, raising=False)
    monkeypatch.setattr(time, "clock_gettime", clock_gettime)
    assert HostClock.seconds() == 532754.7
    assert asked == [clock_id]


def test_unknown_platform_falls_back_to_the_monotonic_clock(monkeypatch):
    """Where no clock is known to count suspension, the lock counts on ``time.monotonic()``."""
    monkeypatch.setattr(sys, "platform", "sunos5")
    monkeypatch.setattr(time, "monotonic", lambda: 1234.5)
    assert HostClock.clock_id() is None
    assert HostClock.seconds() == 1234.5
