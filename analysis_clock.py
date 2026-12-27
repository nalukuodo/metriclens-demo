"""Point-in-time cutoffs for Shanghai daily-bar analysis."""

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone as fixed_timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SHANGHAI = "Asia/Shanghai"
OPEN = time(9, 30)
CLOSE = time(15)
EDITION_TIMES = {"legacy_day": time.max, "close": CLOSE, "evening": time(21)}


def _zone(name):
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        if name == SHANGHAI:
            return fixed_timezone(timedelta(hours=8), SHANGHAI)
        raise


def normalize_timezone(value, timezone=SHANGHAI):
    zone = _zone(timezone)
    return value.replace(tzinfo=zone) if value.tzinfo is None else value.astimezone(zone)


def parse_timestamp(value, timezone=SHANGHAI):
    """Return a local datetime and its original precision."""
    if isinstance(value, datetime):
        return normalize_timezone(value, timezone), "EXACT"
    if isinstance(value, date):
        return normalize_timezone(datetime.combine(value, time.min), timezone), "DAY_ONLY"
    if value is None or not str(value).strip():
        return None, "UNKNOWN"
    source = str(value).strip()
    if re.fullmatch(r"\d{8}", source):
        source = datetime.strptime(source, "%Y%m%d").date().isoformat()
    if re.fullmatch(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}", source):
        return parse_timestamp(datetime.strptime(source.replace("/", "-"), "%Y-%m-%d").date(), timezone)
    return normalize_timezone(datetime.fromisoformat(source.replace("/", "-")), timezone), "EXACT"


def trading_session(published_at, time_precision=None):
    stamp, precision = parse_timestamp(published_at)
    if stamp is None or (time_precision or precision).upper() != "EXACT":
        return "TIME_UNKNOWN"
    if stamp.weekday() >= 5:
        return "NON_TRADING_DAY"
    if stamp.time() < OPEN:
        return "PRE_OPEN"
    if stamp.time() >= CLOSE:
        return "POST_CLOSE"
    if time(11, 30) < stamp.time() < time(13):
        return "MIDDAY_BREAK"
    return "IN_SESSION"


@dataclass(frozen=True)
class AnalysisCutoff:
    requested_date: str
    as_of: datetime
    edition: str
    market_bar_date: str | None
    timezone: str = SHANGHAI

    def to_dict(self):
        return {
            "requested_date": self.requested_date,
            "as_of": self.as_of.isoformat(),
            "edition": self.edition,
            "market_bar_date": self.market_bar_date,
            "timezone": self.timezone,
        }


def resolve_analysis_cutoff(target_date=None, as_of=None, edition=None):
    stamp, precision = parse_timestamp(as_of)
    target, _ = parse_timestamp(target_date)
    if target and stamp and target.date() != stamp.date():
        raise ValueError("target_date 与 as_of 的上海本地日期不一致")
    day = (target or stamp or datetime.now(_zone(SHANGHAI))).date()
    edition = edition or ("evening" if stamp is not None else "legacy_day")
    if edition not in EDITION_TIMES:
        raise ValueError(f"未知分析版次 {edition!r}")
    if stamp is None or precision == "DAY_ONLY":
        stamp = normalize_timezone(datetime.combine(day, EDITION_TIMES[edition]))
    bar_day = day if stamp.time() >= CLOSE else day - timedelta(days=1)
    while bar_day.weekday() >= 5:
        bar_day -= timedelta(days=1)
    return AnalysisCutoff(day.isoformat(), stamp, edition, bar_day.isoformat())
