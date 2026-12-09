"""Compute recurring wall-calendar dates without owning schedule execution.

Cron uses standard five-field syntax. When both day-of-month and day-of-week
are restricted, croniter's usual OR interpretation applies. Each occurrence is
resolved in the saved IANA timezone and returned as an aware UTC datetime.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from croniter import CroniterBadDateError, croniter


_LOCAL_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]\Z")
_CRON_CHARS = re.compile(r"[0-9A-Za-z*/,-]+\Z")
_WORD = re.compile(r"[A-Za-z]+")
_MONTH_NAMES = frozenset("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split())
_WEEKDAY_NAMES = frozenset("SUN MON TUE WED THU FRI SAT".split())
_UTC = timezone.utc
_MAX_WALL_RESOLUTION_MINUTES = 48 * 60
_MAX_CANDIDATES = 4096


@lru_cache(maxsize=1)
def _iana_timezone_names() -> frozenset[str]:
    return frozenset(available_timezones())


def _cron_expression_valid(expression: str) -> bool:
    """Exclude croniter extensions, then let croniter parse standard fields."""
    if len(expression) > 256 or any(char in expression for char in "\r\n\x00"):
        return False
    fields = expression.split()
    if len(fields) != 5 or any(len(part) > 64 for part in fields):
        return False
    for index, part in enumerate(fields):
        if not _CRON_CHARS.fullmatch(part):
            return False
        names = _MONTH_NAMES if index == 3 else _WEEKDAY_NAMES if index == 4 else frozenset()
        if any(word.upper() not in names for word in _WORD.findall(part)):
            return False
    # With both day fields restricted, strict validation can reject a valid OR
    # expression such as "31 FEB MON". Runtime matching still belongs to croniter.
    strict = fields[2] == "*" or fields[4] == "*"
    return croniter.is_valid(expression, strict=strict)


def _cron_branches(expression: str) -> tuple[str, ...]:
    """Work around croniter's impossible DOM branch while preserving OR."""
    if croniter.is_valid(expression, strict=True):
        return (expression,)
    parts = expression.split()
    alternatives = []
    for wildcard_index in (2, 4):
        branch = parts.copy()
        branch[wildcard_index] = "*"
        candidate = " ".join(branch)
        if croniter.is_valid(candidate, strict=True):
            alternatives.append(candidate)
    return tuple(alternatives)


def _resolve_wall_time(wall: datetime, zone: ZoneInfo) -> datetime:
    """Select earlier fold instant, or the first real local minute after a gap."""
    cursor = wall.replace(second=0, microsecond=0)
    for _ in range(_MAX_WALL_RESOLUTION_MINUTES + 1):
        instants = []
        for fold in (0, 1):
            instant = cursor.replace(tzinfo=zone, fold=fold).astimezone(_UTC)
            if instant.astimezone(zone).replace(tzinfo=None) == cursor:
                instants.append(instant)
        if instants:
            return min(instants)
        cursor += timedelta(minutes=1)
    raise ValueError("Local occurrence cannot be resolved within 48 hours")


@dataclass(frozen=True, slots=True)
class ScheduleRecurrence:
    """A single recurring date rule; Monday is weekday 0 and Sunday is 6."""

    mode: str
    timezone: str = "Asia/Taipei"
    local_time: str | None = None
    weekday: int | None = None
    monthday: int | None = None
    cron_expression: str | None = None
    _zone: ZoneInfo = field(init=False, repr=False, compare=False)
    _expressions: tuple[str, ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.timezone, str) or self.timezone not in _iana_timezone_names():
            raise ValueError("timezone must be an IANA timezone name")
        try:
            zone = ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError, KeyError) as error:
            raise ValueError("timezone must be an IANA timezone name") from error

        if self.mode == "CRON":
            if any(value is not None for value in (self.local_time, self.weekday, self.monthday)):
                raise ValueError("CRON does not accept local-time fields")
            expression = self.cron_expression
            if not isinstance(expression, str) or not _cron_expression_valid(expression):
                raise ValueError("cron_expression must be a valid standard five-field cron")
            expressions = _cron_branches(expression)
            if not expressions:
                raise ValueError("cron_expression has no possible occurrence")
        elif self.mode in ("DAILY", "WEEKLY", "MONTHLY"):
            if self.cron_expression is not None:
                raise ValueError("Named recurrence modes do not accept cron_expression")
            if not isinstance(self.local_time, str) or not _LOCAL_TIME.fullmatch(self.local_time):
                raise ValueError("local_time must be HH:MM")
            hour, minute = (int(part) for part in self.local_time.split(":"))
            if self.mode == "DAILY":
                if self.weekday is not None or self.monthday is not None:
                    raise ValueError("DAILY does not accept weekday or monthday")
                expression = f"{minute} {hour} * * *"
            elif self.mode == "WEEKLY":
                if type(self.weekday) is not int or not 0 <= self.weekday <= 6 or self.monthday is not None:
                    raise ValueError("WEEKLY requires weekday 0..6 only")
                expression = f"{minute} {hour} * * {(self.weekday + 1) % 7}"
            else:
                if type(self.monthday) is not int or not 1 <= self.monthday <= 31 or self.weekday is not None:
                    raise ValueError("MONTHLY requires monthday 1..31 only")
                expression = f"{minute} {hour} {self.monthday} * *"
        else:
            raise ValueError("mode must be DAILY, WEEKLY, MONTHLY, or CRON")

        if self.mode != "CRON":
            expressions = (expression,)
        object.__setattr__(self, "_zone", zone)
        object.__setattr__(self, "_expressions", expressions)

    def next_occurrence(self, after: datetime) -> datetime:
        """Return the next aware UTC occurrence strictly after an aware instant."""
        if not isinstance(after, datetime) or after.tzinfo is None or after.utcoffset() is None:
            raise ValueError("after must be an aware datetime")
        after_utc = after.astimezone(_UTC)
        wall_after = after_utc.astimezone(self._zone).replace(tzinfo=None)
        results = []
        for expression in self._expressions:
            iterator = croniter(expression, wall_after, day_or=True)
            for _ in range(_MAX_CANDIDATES):
                try:
                    candidate = iterator.get_next(datetime)
                except CroniterBadDateError:
                    break
                result = _resolve_wall_time(candidate, self._zone)
                if result > after_utc:
                    results.append(result)
                    break
        if results:
            return min(results)
        raise ValueError("No future occurrence within adapter search bound")
