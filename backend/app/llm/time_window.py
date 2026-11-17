"""Time limits in questions: turn "last 3 months" or "since August" into calendar dates.

The classifier finds the time words in a question and writes them in one of the forms
below (QueryPlan.time_range). This module turns them into dates. It is plain code, not an
LLM call, so the dates are always right, cost nothing, and the tests can prove them.

    Form                                       Example               since          until (not included)
    last|past|previous [N] day|week|month|year last 3 months         today - 3 mo   -
    this week|month|year                       this year             1 January      -
    today, yesterday                           yesterday             yesterday      today
    since|from N days|weeks|... ago            since 2 weeks ago     today - 2 wk   -
    since|from last week|month|year            since last year       1 Jan last yr  -
    since|from <point>                         since August          1 August       -
    after <point>                              after 2023            1 Jan 2024     -
    before <point>                             before 2023           -              1 Jan 2023
    in|on|during <point>, or <point> alone     in March 2021         1 Mar 2021     1 Apr 2021
    between|from <point> and|to <point>        between 2021 and 2022 1 Jan 2021     1 Jan 2023

A <point> is a year (2024), a month with or without a year (March 2021, Sept, August) or a
date (2024-03-15). A month without a year is the most recent one that has started: in
November 2026, "August" is August 2026 and "December" is December 2025.

N is digits or a word ("three", "a couple of"). Without N it is 1, so "last month" is the
last 1 month counted back from today, the way Neo4j's `datetime() - duration({months: 1})`
reads it, so written queries (Route C) and lookups agree. Subtracting months keeps the day
when the month has it and otherwise uses the month's last day: 3 months before 31 May is
28 February.

Dates are calendar days, read as midnight UTC like the dates Neo4j stores. `until` is the
first day NOT included, so "in 2022" is since 2022-01-01 until 2023-01-01, and a search
checks `since <= date < until` with no end-of-day edge cases.

A phrase it can't read ("recently", "a while ago", "next week") gives None, and the answer
says the time limit couldn't be applied, rather than guessing a window.
"""

import calendar
import re
from dataclasses import dataclass
from datetime import date, timedelta

FIRST_YEAR = 1970  # no repository history before this; "since 1066" is a misreading
LAST_YEAR = 2100


@dataclass(frozen=True)
class TimeWindow:
    """The dates a time limit covers: since (included) up to until (not included)."""

    phrase: str              # as the plan gave it, e.g. "last 3 months"
    since: date | None       # first day included; None means from the beginning
    until: date | None       # first day NOT included; None means up to today and on

    def describe(self) -> str:
        """For the step log: '2026-08-11 to today', '2022-01-01 to 2022-12-31', 'up to 2022-12-31'."""
        if self.until is None:
            return f"{self.since.isoformat() if self.since else 'the beginning'} to today"
        last_day = (self.until - timedelta(days=1)).isoformat()
        if self.since is None:
            return f"up to {last_day}"
        return f"{self.since.isoformat()} to {last_day}"


# --- Tidying the phrase -------------------------------------------------------------------

_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "eighteen": 18, "twenty": 20, "thirty": 30,
}
_UNITS = ("day", "week", "month", "year")
# Words that only lead into the real phrase: "in the last 3 months", "over the past year".
_LEAD_INS = {"in", "within", "over", "during", "for", "of", "from"}
_RELATIVE = {"last", "past", "previous", "this"}


def _tidy(phrase: str) -> str:
    """Lower-case, drop punctuation and filler, and write numbers as digits.

    "In the last three months." -> "last 3 months"; "over the past couple of years" -> "past 2 years".
    """
    text = re.sub(r"[^\w\s-]", " ", phrase.lower())        # keeps the "-" of 2024-03-15
    text = re.sub(r"\b(?:a )?couple(?: of)?\b", "2", text)
    words = [w for w in text.split() if w != "the"]
    words = [str(_NUMBER_WORDS[w]) if w in _NUMBER_WORDS else w for w in words]
    # "a month ago", "a year": "a" or "an" counts as 1 only before a unit.
    words = ["1" if w in ("a", "an") and i + 1 < len(words) and _unit(words[i + 1]) else w
             for i, w in enumerate(words)]
    if len(words) > 1 and words[0] in _LEAD_INS and words[1] in _RELATIVE:
        words = words[1:]
    return " ".join(words)


def _unit(word: str) -> str | None:
    """'months' -> 'month'; None if it isn't a unit."""
    word = word[:-1] if word.endswith("s") else word
    return word if word in _UNITS else None


# --- Date maths ---------------------------------------------------------------------------

def _minus_months(day: date, months: int) -> date:
    """`day` moved back `months` months, keeping the day of the month where it exists (May 31 - 3 -> Feb 28)."""
    total = day.year * 12 + (day.month - 1) - months
    year, month0 = divmod(total, 12)
    month = month0 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def _back(today: date, n: int, unit: str) -> date:
    """today minus n units."""
    if unit == "day":
        return today - timedelta(days=n)
    if unit == "week":
        return today - timedelta(weeks=n)
    return _minus_months(today, n if unit == "month" else 12 * n)


def _next_month(year: int, month: int) -> date:
    return date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)


# --- Points: a year, a month or a day -------------------------------------------------------

_MONTHS = {name.lower(): i for i, name in enumerate(calendar.month_name) if name}
_MONTHS |= {name.lower(): i for i, name in enumerate(calendar.month_abbr) if name}
_MONTHS["sept"] = 9


def _year(text: str) -> int | None:
    if re.fullmatch(r"\d{4}", text) and FIRST_YEAR <= int(text) <= LAST_YEAR:
        return int(text)
    return None


def _point(text: str, today: date) -> tuple[date, date] | None:
    """The days a point covers, as (first day, first day after): '2024' -> (2024-01-01, 2025-01-01)."""
    text = text.strip()
    if match := re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", text):
        if _year(match[1]) is None:
            return None
        try:
            day = date(int(match[1]), int(match[2]), int(match[3]))
        except ValueError:  # 2024-02-30
            return None
        return day, day + timedelta(days=1)
    if (year := _year(text)) is not None:
        return date(year, 1, 1), date(year + 1, 1, 1)
    if match := re.fullmatch(r"([a-z]+)(?: (\d{4}))?", text):
        month = _MONTHS.get(match[1])
        if month is None:
            return None
        if match[2] is not None:
            year = _year(match[2])
            if year is None:
                return None
        else:  # the most recent such month that has started
            year = today.year if month <= today.month else today.year - 1
        return date(year, month, 1), _next_month(year, month)
    return None


# --- Reading a phrase ---------------------------------------------------------------------

_LAST_N = re.compile(r"(?:last|past|previous)(?: (\d+))? ([a-z]+)")
_AGO = re.compile(r"(?:since|from) (\d+) ([a-z]+) ago")
_THIS = re.compile(r"this (week|month|year)")
_SINCE_LAST = re.compile(r"(?:since|from) (?:last|previous) (week|month|year)")
_RANGE = re.compile(r"(?:between|from) (.+?) (?:and|to|until|through) (.+)")
_SINCE = re.compile(r"(?:since|from|starting) (.+)")
_AFTER = re.compile(r"after (.+)")
_BEFORE = re.compile(r"before (.+)")
_IN = re.compile(r"(?:(?:in|on|during) )?(.+)")


def parse_time_range(phrase: str | None, today: date) -> TimeWindow | None:
    """The dates `phrase` covers, counted from `today`; None if it isn't a phrase this module reads.

    `today` is passed in rather than read here, so the pipeline passes the real date and the
    tests a fixed one.
    """
    if not phrase or not phrase.strip():
        return None
    phrase = phrase.strip()
    try:
        dates = _read(_tidy(phrase), today)
    except (ValueError, OverflowError):  # a window reaching past year 1, e.g. "last 5000 years"
        return None
    if dates is None:
        return None
    return TimeWindow(phrase, *dates)


def _read(text: str, today: date) -> tuple[date | None, date | None] | None:
    """(since, until) for a tidied phrase, or None."""
    if text == "today":
        return today, None
    if text == "yesterday":
        return today - timedelta(days=1), today
    if (match := _LAST_N.fullmatch(text)) or (match := _AGO.fullmatch(text)):
        n = int(match[1]) if match[1] else 1
        unit = _unit(match[2])
        if unit is None or n < 1:
            return None
        return _back(today, n, unit), None
    if match := _THIS.fullmatch(text):
        if match[1] == "week":
            return today - timedelta(days=today.weekday()), None  # since Monday
        if match[1] == "month":
            return today.replace(day=1), None
        return date(today.year, 1, 1), None
    if match := _SINCE_LAST.fullmatch(text):
        unit = match[1]
        if unit == "week":
            return today - timedelta(days=today.weekday() + 7), None  # since last week's Monday
        if unit == "month":
            return _minus_months(today.replace(day=1), 1), None
        return date(today.year - 1, 1, 1), None
    if match := _RANGE.fullmatch(text):
        start, end = match[1], match[2]
        # "between July and September 2025": the year written once applies to both months.
        if re.fullmatch(r"[a-z]+", start) and (year := re.search(r" (\d{4})$", end)):
            start = f"{start} {year[1]}"
        first, last = _point(start, today), _point(end, today)
        if first is None or last is None:
            return None
        if first[0] > last[0]:  # "between 2023 and 2021" means 2021 to 2023
            first, last = last, first
        return first[0], last[1]
    for pattern, pick in ((_SINCE, lambda p: (p[0], None)),
                          (_AFTER, lambda p: (p[1], None)),
                          (_BEFORE, lambda p: (None, p[0])),
                          (_IN, lambda p: p)):
        if match := pattern.fullmatch(text):
            point = _point(match[1], today)
            return pick(point) if point is not None else None
    return None
