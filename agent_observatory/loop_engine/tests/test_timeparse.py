from datetime import datetime, timedelta, timezone

from loop_engine import timeparse as tp


def test_parse_duration_units():
    assert tp.parse_duration("30s") == 30
    assert tp.parse_duration("2m") == 120
    assert tp.parse_duration("1h30m") == 5400
    assert tp.parse_duration("118h22m23s") == 118 * 3600 + 22 * 60 + 23
    assert tp.parse_duration("3h") == 10800


def test_parse_duration_no_unit_is_none():
    assert tp.parse_duration("soon") is None
    assert tp.parse_duration("42") is None
    assert tp.parse_duration("") is None


def test_parse_relative_reset_template():
    assert tp.parse_relative_reset("Individual quota reached. Resets in 4h13m",
                                   ("Resets in {duration}",)) == 4 * 3600 + 13 * 60


def test_parse_relative_reset_freeform():
    assert tp.parse_relative_reset("try again in 45m please") == 2700


def test_parse_clock_reset_future_same_day():
    now = datetime(2026, 6, 27, 16, 0, tzinfo=timezone.utc)
    assert tp.parse_clock_reset("limit resets at 17:10 UTC", now=now) == 70 * 60


def test_parse_clock_reset_rolls_to_tomorrow():
    now = datetime(2026, 6, 27, 18, 0, tzinfo=timezone.utc)
    secs = tp.parse_clock_reset("resets at 17:10", now=now)
    assert secs == (24 * 3600) - (50 * 60)


def test_parse_clock_pm():
    now = datetime(2026, 6, 27, 16, 0, tzinfo=timezone.utc)
    assert tp.parse_clock_reset("resets at 5:30pm", now=now) == 90 * 60


def test_parse_clock_with_negative_offset():
    # 22:57 in GMT-3, with now=22:00 UTC (=19:00 -03) → 3h57m, NOT 57m
    now = datetime(2026, 6, 27, 22, 0, tzinfo=timezone.utc)
    assert tp.parse_clock_reset("Access resets at 10:57 PM GMT-3", now=now) == 3 * 3600 + 57 * 60


def test_parse_clock_with_paren_offset():
    now = datetime(2026, 6, 27, 22, 0, tzinfo=timezone.utc)
    assert tp.parse_clock_reset("limit resets at 10:57 PM (GMT-3)", now=now) == 3 * 3600 + 57 * 60


def test_clock_uses_pattern_region_not_unrelated_timestamp():
    now = datetime(2026, 6, 27, 16, 0, tzinfo=timezone.utc)
    text = "Started at 09:00 UTC. limit resets at 17:10 UTC."
    secs = tp.parse_clock_reset(text, ("limit resets at {time} ({timezone})", "resets at {time}"), now=now)
    assert secs == 70 * 60          # 17:10, not the unrelated 09:00


def test_parse_clock_with_date_placeholder():
    now = datetime(2026, 6, 27, 16, 0, tzinfo=timezone.utc)
    text = "You've hit your usage limit (resets 17:41 on 1 Jul)"
    secs = tp.parse_clock_reset(text, ("(resets {time})", "(resets {time} on {date})"), now=now)
    assert secs == 4 * 86400 + 1 * 3600 + 41 * 60


def test_parse_clock_with_long_date_before_time():
    now = datetime(2026, 7, 18, 9, 0, tzinfo=timezone.utc)
    text = "try again at Jul 19, 2026 10:27 AM"
    secs = tp.parse_clock_reset(text, ("try again at {long_date} {time}",), now=now)
    assert secs == 25 * 3600 + 27 * 60


def test_parse_clock_with_weekday_placeholder():
    now = datetime(2026, 6, 27, 16, 0, tzinfo=timezone.utc)  # Saturday
    secs = tp.parse_clock_reset("resets Mon 12:00am", ("resets {day} {time}",), now=now)
    assert secs == 32 * 3600


def test_safety_buffer_is_added_never_subtracted():
    assert tp.add_safety_buffer(4 * 3600 + 13 * 60, 3) == 4 * 3600 + 16 * 60
    assert tp.add_safety_buffer(100, 0) == 100
    assert tp.add_safety_buffer(-5, 3) == 180


def test_offset_out_of_range_degrades_instead_of_raising():
    """A digit-run that only LOOKS like a UTC offset must not kill the tick.

    Live: two loop_engine ticks died on 2026-07-29 with 'offset must be a timedelta strictly between
    -24h and +24h' out of timezone(). _offset_tz now degrades to None and the caller falls back.
    """
    assert tp._offset_tz("-28") is None
    assert tp._offset_tz("+9900") is None
    assert tp._offset_tz("-3") == timezone(-timedelta(hours=3))
    assert tp._offset_tz("+5:30") == timezone(timedelta(hours=5, minutes=30))
    assert tp._offset_tz("+0530") == timezone(timedelta(hours=5, minutes=30))


def test_clock_reset_with_absurd_offset_falls_back_and_never_raises():
    now = datetime(2026, 7, 29, 10, 0, tzinfo=timezone.utc)
    # must not raise; the absurd offset is ignored and the clock is read in now's zone
    got = tp.parse_clock_reset("limit resets at 11:30 -28", ("resets at {time}",), now=now)
    assert got is None or got > 0
