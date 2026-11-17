"""Time phrases from the classifier, turned into calendar dates (app/llm/time_window.py)."""

import re
from datetime import date

import pytest

from app.llm.llm_output_schemas import QueryPlan
from app.llm.prompts.user_query_classifier import EXAMPLES
from app.llm.time_window import TimeWindow, parse_time_range

TODAY = date(2026, 11, 11)  # a Wednesday; fixed so the expected dates never change
D = date


@pytest.mark.parametrize("phrase, since, until", [
    # last / past / previous N units, counted back from today
    ("last 3 months", D(2026, 8, 11), None),
    ("past 6 months", D(2026, 5, 11), None),
    ("previous 2 weeks", D(2026, 10, 28), None),
    ("last 10 days", D(2026, 11, 1), None),
    ("last month", D(2026, 10, 11), None),           # no number means 1
    ("last year", D(2025, 11, 11), None),
    ("last 1 year", D(2025, 11, 11), None),          # singular and plural both work
    ("last three months", D(2026, 8, 11), None),     # number words
    ("past a couple of years", D(2024, 11, 11), None),
    ("over the past couple of years", D(2024, 11, 11), None),
    ("In the last 3 months.", D(2026, 8, 11), None),  # capitals, filler words, punctuation
    ("within the last 2 weeks", D(2026, 10, 28), None),
    ("since 3 months ago", D(2026, 8, 11), None),
    ("since a month ago", D(2026, 10, 11), None),
    # this week / month / year, today, yesterday
    ("this week", D(2026, 11, 9), None),             # since Monday
    ("this month", D(2026, 11, 1), None),
    ("this year", D(2026, 1, 1), None),
    ("today", D(2026, 11, 11), None),
    ("yesterday", D(2026, 11, 10), D(2026, 11, 11)),
    # since last week / month / year: from the start of it
    ("since last week", D(2026, 11, 2), None),
    ("since last month", D(2026, 10, 1), None),
    ("since last year", D(2025, 1, 1), None),
    # since / from / after / before a point
    ("since August", D(2026, 8, 1), None),
    ("since December", D(2025, 12, 1), None),        # December 2026 hasn't started yet
    ("since Sept 2025", D(2025, 9, 1), None),
    ("since March 2021", D(2021, 3, 1), None),
    ("from 2024", D(2024, 1, 1), None),
    ("since 2024-03-15", D(2024, 3, 15), None),
    ("after 2023", D(2024, 1, 1), None),             # after 2023 ends
    ("after March 2024", D(2024, 4, 1), None),
    ("before 2023", None, D(2023, 1, 1)),
    ("before June", None, D(2026, 6, 1)),
    # in / during / on a point, or the point alone
    ("in 2022", D(2022, 1, 1), D(2023, 1, 1)),
    ("during 2022", D(2022, 1, 1), D(2023, 1, 1)),
    ("2022", D(2022, 1, 1), D(2023, 1, 1)),
    ("in March 2021", D(2021, 3, 1), D(2021, 4, 1)),
    ("in December 2024", D(2024, 12, 1), D(2025, 1, 1)),
    ("in February 2024", D(2024, 2, 1), D(2024, 3, 1)),
    ("on 2024-03-15", D(2024, 3, 15), D(2024, 3, 16)),
    # between two points, both included
    ("between 2021 and 2022", D(2021, 1, 1), D(2023, 1, 1)),
    ("between July 2025 and September 2025", D(2025, 7, 1), D(2025, 10, 1)),
    ("between July and September 2025", D(2025, 7, 1), D(2025, 10, 1)),  # the year applies to both
    ("from March to May 2024", D(2024, 3, 1), D(2024, 6, 1)),
    ("between 2023 and 2021", D(2021, 1, 1), D(2024, 1, 1)),             # written backwards
])
def test_phrases_become_dates(phrase, since, until):
    window = parse_time_range(phrase, TODAY)
    assert window is not None, f"{phrase!r} wasn't read"
    assert (window.since, window.until) == (since, until)
    assert window.phrase == phrase  # kept as the plan gave it, for the step log and the answer


@pytest.mark.parametrize("phrase", [
    "recently", "a while ago", "next week", "last quarter",  # vague, the future, or not a form it reads
    "3 months ago",                                           # a moment, not a window
    "since Smarch", "in 2024-02-30", "since 1066",             # no such month, day, or repository history
    "last 0 months", "last 5000 years",
    "", "   ", None,
])
def test_phrases_it_cannot_read_give_none(phrase):
    assert parse_time_range(phrase, TODAY) is None


def test_month_ends_and_leap_days():
    # Subtracting months keeps the day where the month has it, else the month's last day,
    # as Neo4j's duration() does, so written queries and lookups agree.
    assert parse_time_range("last 3 months", D(2026, 5, 31)).since == D(2026, 2, 28)
    assert parse_time_range("last month", D(2026, 3, 31)).since == D(2026, 2, 28)
    assert parse_time_range("last year", D(2028, 2, 29)).since == D(2027, 2, 28)
    assert parse_time_range("last 4 years", D(2028, 2, 29)).since == D(2024, 2, 29)


def test_a_month_without_a_year_is_the_most_recent_one_started():
    assert parse_time_range("in November", TODAY).since == D(2026, 11, 1)  # this month counts
    assert parse_time_range("in December", TODAY).since == D(2025, 12, 1)
    assert parse_time_range("since January", D(2026, 1, 1)).since == D(2026, 1, 1)


@pytest.mark.parametrize("phrase, text", [
    ("last 3 months", "2026-08-11 to today"),
    ("in 2022", "2022-01-01 to 2022-12-31"),          # the last day included, not the day after
    ("before 2023", "up to 2022-12-31"),
    ("yesterday", "2026-11-10 to 2026-11-10"),
])
def test_describe_for_the_step_log(phrase, text):
    assert parse_time_range(phrase, TODAY).describe() == text


def test_a_window_is_a_plain_value():
    assert parse_time_range("in 2022", TODAY) == TimeWindow("in 2022", D(2022, 1, 1), D(2023, 1, 1))


def test_the_classifier_is_taught_only_forms_the_parser_reads():
    # The classifier writes time_range; this module reads it. Its examples and its field
    # description (sent to the LLM) must only ever show forms that parse.
    taught = [plan.time_range for _, plan in EXAMPLES if plan.time_range]
    rewrites = re.findall(r"-> '([^']+)'", QueryPlan.model_fields["time_range"].description)
    assert taught and rewrites
    for phrase in taught + rewrites:
        assert parse_time_range(phrase, TODAY) is not None, phrase
