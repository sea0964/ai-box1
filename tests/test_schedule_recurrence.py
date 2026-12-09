"""The bounded recurring-date adapter contract; no scheduling or delivery side effects."""

from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
import importlib

import pytest


UTC = timezone.utc


def utc(year, month, day, hour=0, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def recurrence(**kwargs):
    try:
        module = importlib.import_module("app.schedule_recurrence")
    except ModuleNotFoundError as error:
        if error.name == "app.schedule_recurrence":
            pytest.fail("The recurring-date adapter is not implemented yet")
        raise
    return module.ScheduleRecurrence(**kwargs)


def test_daily_defaults_to_taipei_and_returns_strictly_later_utc():
    schedule = recurrence(mode="DAILY", local_time="09:00")
    assert schedule.timezone == "Asia/Taipei"
    assert schedule.next_occurrence(utc(2026, 1, 1, 0, 59)) == utc(2026, 1, 1, 1)
    assert schedule.next_occurrence(utc(2026, 1, 1, 1)) == utc(2026, 1, 2, 1)


def test_schedule_uses_saved_iana_zone_for_non_utc_input_and_is_immutable():
    schedule = recurrence(mode="DAILY", timezone="Europe/London", local_time="09:00")
    assert schedule.next_occurrence(datetime.fromisoformat("2026-07-01T08:59:00+01:00")) == utc(2026, 7, 1, 8)
    with pytest.raises(FrozenInstanceError):
        schedule.timezone = "Asia/Taipei"


def test_rejects_loadable_non_iana_zone_name():
    with pytest.raises(ValueError):
        recurrence(mode="DAILY", timezone="posixrules", local_time="09:00")


@pytest.mark.parametrize("name", ["US/Eastern", "Asia/Calcutta"])
def test_accepts_registered_iana_link_names(name):
    assert recurrence(mode="DAILY", timezone=name, local_time="09:00").timezone == name


def test_weekday_zero_is_monday():
    schedule = recurrence(mode="WEEKLY", local_time="09:00", weekday=0)
    assert schedule.next_occurrence(utc(2026, 1, 4, 2)) == utc(2026, 1, 5, 1)
    assert schedule.next_occurrence(utc(2026, 1, 5, 1)) == utc(2026, 1, 12, 1)


def test_monthday_31_skips_short_months_instead_of_using_month_end():
    schedule = recurrence(mode="MONTHLY", local_time="09:00", monthday=31)
    assert schedule.next_occurrence(utc(2026, 1, 31, 1)) == utc(2026, 3, 31, 1)
    assert schedule.next_occurrence(utc(2026, 3, 31, 1)) == utc(2026, 5, 31, 1)


def test_monthday_29_crosses_year_and_uses_leap_february():
    schedule = recurrence(mode="MONTHLY", local_time="09:00", monthday=29)
    assert schedule.next_occurrence(utc(2023, 12, 29, 1)) == utc(2024, 1, 29, 1)
    assert schedule.next_occurrence(utc(2024, 1, 29, 1)) == utc(2024, 2, 29, 1)


def test_five_field_cron_uses_local_wall_calendar():
    schedule = recurrence(mode="CRON", cron_expression="0 9 * * 1")
    assert schedule.next_occurrence(utc(2026, 1, 4, 2)) == utc(2026, 1, 5, 1)


def test_cron_accepts_standard_month_and_weekday_names_with_dom_dow_or():
    schedule = recurrence(mode="CRON", cron_expression="0 9 13 JAN MON")
    assert schedule.next_occurrence(utc(2026, 1, 12, 1)) == utc(2026, 1, 13, 1)
    assert schedule.next_occurrence(utc(2026, 1, 13, 1)) == utc(2026, 1, 19, 1)


def test_cron_or_still_uses_weekday_when_monthday_cannot_exist_in_that_month():
    schedule = recurrence(mode="CRON", cron_expression="0 9 31 FEB MON")
    assert schedule.next_occurrence(utc(2026, 2, 1)) == utc(2026, 2, 2, 1)


def test_cron_step_one_day_of_month_keeps_everyday_wildcard_semantics():
    schedule = recurrence(mode="CRON", cron_expression="0 9 */1 * MON")
    assert schedule.next_occurrence(utc(2026, 1, 6, 1)) == utc(2026, 1, 7, 1)


@pytest.mark.parametrize("mode,fields", [
    ("DAILY", {"local_time": "02:30"}),
    ("WEEKLY", {"local_time": "02:30", "weekday": 6}),
    ("MONTHLY", {"local_time": "02:30", "monthday": 8}),
    ("CRON", {"cron_expression": "30 2 * * *"}),
])
def test_new_york_spring_gap_moves_to_first_valid_local_minute(mode, fields):
    schedule = recurrence(mode=mode, timezone="America/New_York", **fields)
    assert schedule.next_occurrence(utc(2026, 3, 8, 6, 59)) == utc(2026, 3, 8, 7)


@pytest.mark.parametrize("mode,fields", [
    ("DAILY", {"local_time": "01:30"}),
    ("WEEKLY", {"local_time": "01:30", "weekday": 6}),
    ("MONTHLY", {"local_time": "01:30", "monthday": 1}),
    ("CRON", {"cron_expression": "30 1 * * *"}),
])
def test_new_york_fall_fold_chooses_first_utc_and_does_not_repeat_local_date(mode, fields):
    schedule = recurrence(mode=mode, timezone="America/New_York", **fields)
    first = utc(2026, 11, 1, 5, 30)
    assert schedule.next_occurrence(utc(2026, 11, 1, 5, 29)) == first
    following = schedule.next_occurrence(first)
    assert following > utc(2026, 11, 1, 6, 30)
    assert schedule.next_occurrence(utc(2026, 11, 1, 6, 15)) == following


def test_every_minute_cron_does_not_reemit_gap_resolution_at_same_utc():
    schedule = recurrence(mode="CRON", timezone="America/New_York", cron_expression="* * * * *")
    first = schedule.next_occurrence(utc(2026, 3, 8, 6, 59))
    assert first == utc(2026, 3, 8, 7)
    second = schedule.next_occurrence(first)
    assert second == utc(2026, 3, 8, 7, 1)
    assert second > first


def test_lord_howe_half_hour_spring_gap_resolves_to_0230_local():
    schedule = recurrence(mode="DAILY", timezone="Australia/Lord_Howe", local_time="02:15")
    assert schedule.next_occurrence(utc(2026, 10, 3, 15, 29)) == utc(2026, 10, 3, 15, 30)


def test_lord_howe_half_hour_fall_fold_only_emits_earlier_utc():
    schedule = recurrence(mode="DAILY", timezone="Australia/Lord_Howe", local_time="01:45")
    first = utc(2026, 4, 4, 14, 45)
    assert schedule.next_occurrence(utc(2026, 4, 4, 14, 44)) == first
    assert schedule.next_occurrence(first) == utc(2026, 4, 5, 15, 15)


def test_february_29_cron_skips_non_leap_years():
    schedule = recurrence(mode="CRON", cron_expression="0 9 29 2 *")
    assert schedule.next_occurrence(utc(2024, 2, 29, 1)) == utc(2028, 2, 29, 1)


def test_sparse_leap_day_cron_skips_non_leap_century_without_short_search_limit():
    schedule = recurrence(mode="CRON", cron_expression="0 9 29 2 *")
    assert schedule.next_occurrence(utc(2096, 2, 29, 1)) == utc(2104, 2, 29, 1)


@pytest.mark.parametrize("fields", [
    {"mode": "ONCE", "local_time": "09:00"},
    {"mode": "DAILY"},
    {"mode": "DAILY", "local_time": "9:00"},
    {"mode": "DAILY", "local_time": "24:00"},
    {"mode": "DAILY", "local_time": "09:00", "weekday": 0},
    {"mode": "WEEKLY", "local_time": "09:00", "weekday": True},
    {"mode": "WEEKLY", "local_time": "09:00", "weekday": 7},
    {"mode": "MONTHLY", "local_time": "09:00", "monthday": 0},
    {"mode": "MONTHLY", "local_time": "09:00", "monthday": True},
    {"mode": "CRON", "cron_expression": "0 9 * * *", "local_time": "09:00"},
    {"mode": "CRON"},
    {"mode": "CRON", "cron_expression": "@daily"},
    {"mode": "CRON", "cron_expression": "0 9 * *"},
    {"mode": "CRON", "cron_expression": "0 9 * * * *"},
    {"mode": "CRON", "cron_expression": "0 0 31 2 *"},
    {"mode": "CRON", "cron_expression": "0 9 L * *"},
    {"mode": "CRON", "cron_expression": "0 9 15W * *"},
    {"mode": "CRON", "cron_expression": "0 9 * * MON#2"},
    {"mode": "CRON", "cron_expression": "H 9 * * *"},
    {"mode": "CRON", "cron_expression": "R 9 * * *"},
    {"mode": "DAILY", "local_time": "09:00", "timezone": "Mars/Olympus_Mons"},
])
def test_rejects_invalid_or_mutually_exclusive_configuration(fields):
    with pytest.raises(ValueError):
        recurrence(**fields)


def test_rejects_naive_after_instead_of_assuming_a_timezone():
    schedule = recurrence(mode="DAILY", local_time="09:00")
    with pytest.raises(ValueError):
        schedule.next_occurrence(datetime(2026, 1, 1, 0, 59))
