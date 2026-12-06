"""The ranged-family cap and the fetch window clip.

The stress cap is MEASURED, not guessed: against the live Personal API on
2026-12-06 a 28-day stress window answers 200 while 29 and 30 answer an
empty-body HTTP 400, on purely past windows. The 30 that shipped first cost a
month of silently rejected chunks, so the number is pinned here.
"""
import datetime as dt

from garmin_mcp.ranges import (
    GARMIN_CAP_STRESS_DAYS,
    fetch_window,
)

D = dt.date


def test_stress_cap_is_the_measured_28_days():
    assert GARMIN_CAP_STRESS_DAYS == 28


def test_fetch_window_keeps_a_fully_past_chunk_intact():
    assert fetch_window(D(2026, 11, 4), D(2026, 11, 30), D(2026, 12, 20)) == \
        (D(2026, 11, 4), D(2026, 11, 30))


def test_fetch_window_clips_an_end_in_the_future():
    # the canonical chunk holding today always ends after today
    assert fetch_window(D(2026, 12, 4), D(2026, 12, 31), D(2026, 12, 6)) == \
        (D(2026, 12, 4), D(2026, 12, 6))


def test_fetch_window_is_none_for_a_wholly_future_chunk():
    assert fetch_window(D(2027, 1, 2), D(2027, 1, 29), D(2026, 12, 6)) is None


def test_fetch_window_keeps_a_single_day_chunk_ending_today():
    assert fetch_window(D(2026, 12, 6), D(2026, 12, 6), D(2026, 12, 6)) == \
        (D(2026, 12, 6), D(2026, 12, 6))
