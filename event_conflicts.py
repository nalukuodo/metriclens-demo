"""Point-in-time technical and disclosure conflicts for daily A-share bars."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import timedelta
from hashlib import sha256
from math import isfinite
from statistics import mean

from analysis_clock import parse_timestamp, trading_session

LOOKBACK_BARS = 60
REACTION_BARS = 3
ACTIVITY_LOOKBACK = 20
LEVEL_TOLERANCE = 0.02
LOW_ACTIVITY = 0.9
HIGH_ACTIVITY = 1.2
_RESTRICTIONS = {
    "suspended": "SUSPENDED", "halted": "SUSPENDED",
    "limit_up_locked": "LIMIT_UP_LOCKED", "limit_down_locked": "LIMIT_DOWN_LOCKED",
    "limit_up": "LIMIT_UP_LOCKED", "limit_down": "LIMIT_DOWN_LOCKED",
}


@dataclass(frozen=True)
class EventWindowFeatures:
    event_id: str
    session: str
    event_date: str | None = None
    first_eligible_date: str | None = None
    baseline_date: str | None = None
    reaction_dates: tuple[str, ...] = ()
    frozen_support: float | None = None
    frozen_resistance: float | None = None
    absolute_return_pct: float | None = None
    benchmark_return_pct: float | None = None
    reaction_return_pct: float | None = None
    return_basis: str = "unavailable"
    activity_ratio: float | None = None
    activity_basis: str = "unavailable"
    first_close: float | None = None
    last_close: float | None = None
    touched_resistance: bool = False
    touched_support: bool = False
    broke_resistance: bool = False
    broke_support: bool = False
    includes_pre_event_trades: bool = False

    def to_dict(self):
        data = asdict(self)
        data["reaction_dates"] = list(self.reaction_dates)
        return data


@dataclass(frozen=True)
class ConflictItem:
    conflict_id: str
    kind: str
    direction: str
    event_ids: tuple[str, ...]
    clock_state: str
    feature_summary: dict
    confounded: bool
    required_claims: tuple[str, ...]
    forbidden_inferences: tuple[str, ...]
    watcher_guidance: str
    holder_guidance: str
    next_checks: tuple[str, ...]
    invalidation_conditions: tuple[str, ...]
    rule_refs: tuple[str, ...]

    def to_dict(self):
        return {key: list(value) if isinstance(value, tuple) else value
                for key, value in asdict(self).items()}


def _get(value, key, default=None):
    return value.get(key, default) if isinstance(value, Mapping) else getattr(value, key, default)


def _number(value):
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if isfinite(result) else None


def _date(value):
    try:
        stamp, _ = parse_timestamp(value)
    except ValueError:
        return None
    return stamp.date().isoformat() if stamp else None


def _restriction(state):
    status = str(_get(state, "status", state if isinstance(state, str) else "")).lower()
    for flag, restriction in _RESTRICTIONS.items():
        if status == flag or _get(state, flag, False):
            return restriction
    return None


def _restriction_on(trading_state, day, current_day):
    dated = _get(trading_state, "by_date", {}).get(day)
    if dated is not None:
        return _restriction(dated)
    state_day = _date(_get(trading_state, "date")) or current_day
    return _restriction(trading_state) if day == state_day else None


def _session_dates(trading_state):
    sessions = _get(trading_state, "session_dates")
    return None if sessions is None else sorted({_date(value) for value in sessions} - {None})


def _event_timing(event, trading_state):
    try:
        published = _get(event, "published_at")
        stamp, precision = parse_timestamp(published or _get(event, "date"))
    except ValueError:
        return None, "TIME_UNKNOWN", None
    if stamp is None:
        return None, "TIME_UNKNOWN", None
    day = stamp.date()
    precision = _get(event, "time_precision") or precision
    session = trading_session(stamp, precision)
    sessions = _session_dates(trading_state)
    if sessions is not None and session != "TIME_UNKNOWN" and day.isoformat() not in sessions:
        session = "NON_TRADING_DAY"
    earliest = day + timedelta(days=session in {"POST_CLOSE", "TIME_UNKNOWN", "NON_TRADING_DAY"})
    if sessions is not None:
        eligible = next((value for value in sessions if value >= earliest.isoformat()), None)
    else:
        while earliest.weekday() >= 5:
            earliest += timedelta(days=1)
        eligible = earliest.isoformat()
    return stamp, session, eligible


def classify_event_clock(event, cutoff, trading_state=None):
    """Classify daily-bar observability at an AnalysisCutoff or its dict projection.

    trading_state accepts status/flags for suspension and locked limits, dated
    overrides in by_date, session_dates, and an observed market_bar_date.
    """
    stamp, session, eligible = _event_timing(event, trading_state)
    as_of, _ = parse_timestamp(_get(cutoff, "as_of"))
    if stamp is None or as_of is None:
        return "TIME_UNKNOWN"
    if stamp > as_of:
        return "AFTER_CUTOFF"
    latest = _get(trading_state, "market_bar_date", _get(cutoff, "market_bar_date"))
    latest = _date(latest)
    current_day = as_of.date().isoformat()
    restriction = _restriction_on(trading_state, current_day, current_day)
    if restriction and (current_day == stamp.date().isoformat() or eligible == current_day):
        if session != "POST_CLOSE" or (eligible and eligible <= current_day):
            return "TRADING_RESTRICTED"
    if latest is None or eligible is None or latest < eligible:
        return "TIME_UNKNOWN" if session == "TIME_UNKNOWN" else "AWAITING_REACTION"
    if _restriction_on(trading_state, latest, current_day) == "SUSPENDED":
        return "AWAITING_REACTION"
    return "REACTION_OBSERVABLE"


def _daily_rows(rows, last_date, trading_state=None):
    result = {}
    current_day = _date(_get(_get(trading_state, "cutoff"), "as_of")) or last_date
    for row in rows if rows is not None else ():
        day = _date(row.get("date") or row.get("trade_date"))
        close = _number(row.get("close"))
        if day and close is not None and close > 0 and (last_date is None or day <= last_date):
            if _restriction(row) != "SUSPENDED":
                result[day] = row
    current_day = current_day or max(result, default=None)
    return {day: result[day] for day in sorted(result)
            if _restriction_on(trading_state, day, current_day) != "SUSPENDED"}


def _activity_ratio(history, reactions):
    rows = history[-ACTIVITY_LOOKBACK:]
    for basis, keys in (("turnover_rate", ("turnover_rate", "turnover")),
                        ("volume_pulse", ("volume", "vol"))):
        def values(bars):
            return [_number(next((bar[key] for key in keys if bar.get(key) is not None), None))
                    for bar in bars]

        before, after = values(rows), values(reactions)
        if before and after and all(value is not None and value >= 0 for value in before + after):
            baseline = mean(before)
            if baseline > 0:
                return mean(after) / baseline, basis
    return None, "unavailable"


def _level(rows, key, aggregate):
    values = [_number(row.get(key)) for row in rows]
    return aggregate(values) if values and all(value is not None and value > 0 for value in values) else None


def _return_pct(start, end):
    return (float(end["close"]) / float(start["close"]) - 1) * 100


def build_event_window_features(event, kline_rows, benchmark_rows=None, trading_state=None):
    """Use 60 pre-event daily bars for levels and up to 3 eligible bars for reaction.

    Row dates are in Shanghai local time. Supply trading_state.market_bar_date or
    trading_state.cutoff to cap observations. Otherwise rows must already be as-of.
    A post-close event may use the same day's close as the return baseline.
    """
    stamp, session, eligible = _event_timing(event, trading_state)
    event_id = str(_get(event, "event_id", ""))
    if stamp is None:
        return EventWindowFeatures(event_id, session)
    event_day = stamp.date().isoformat()
    cutoff = _get(trading_state, "cutoff")
    last_date = _date(_get(trading_state, "market_bar_date", _get(cutoff, "market_bar_date")))
    bars = _daily_rows(kline_rows, last_date, trading_state)
    prior = [bars[day] for day in bars if day < event_day][-LOOKBACK_BARS:]
    support, resistance = _level(prior, "low", min), _level(prior, "high", max)
    base_days = [day for day in bars if eligible and day < eligible]
    baseline = base_days[-1] if base_days else None
    reaction_dates = tuple(day for day in bars if eligible and day >= eligible)[:REACTION_BARS]
    common = dict(
        event_date=event_day, first_eligible_date=eligible, baseline_date=baseline,
        reaction_dates=reaction_dates, frozen_support=support, frozen_resistance=resistance,
    )
    if not reaction_dates:
        return EventWindowFeatures(event_id, session, **common)

    reactions = [bars[day] for day in reaction_dates]
    first_close, last_close = float(reactions[0]["close"]), float(reactions[-1]["close"])
    absolute = _return_pct(bars[baseline], reactions[-1]) if baseline else None
    benchmark = _daily_rows(benchmark_rows, last_date)
    benchmark_end = reaction_dates[-1]
    benchmark_return = (_return_pct(benchmark[baseline], benchmark[benchmark_end])
                        if baseline in benchmark and benchmark_end in benchmark else None)
    ratio, activity = _activity_ratio(prior, reactions)
    window_high, window_low = _level(reactions, "high", max), _level(reactions, "low", min)
    return EventWindowFeatures(
        event_id, session, **common, absolute_return_pct=absolute,
        benchmark_return_pct=benchmark_return,
        reaction_return_pct=absolute - benchmark_return if benchmark_return is not None else absolute,
        return_basis="benchmark_relative" if benchmark_return is not None else
        "absolute" if absolute is not None else "unavailable",
        activity_ratio=ratio, activity_basis=activity, first_close=first_close, last_close=last_close,
        touched_resistance=bool(resistance and window_high and window_high >= resistance * (1 - LEVEL_TOLERANCE)),
        touched_support=bool(support and window_low and window_low <= support * (1 + LEVEL_TOLERANCE)),
        broke_resistance=bool(resistance and last_close > resistance),
        broke_support=bool(support and last_close < support),
        includes_pre_event_trades=session in {"IN_SESSION", "MIDDAY_BREAK"} and reaction_dates[0] == event_day,
    )


# Each rule supplies the observed claim, follow-up evidence and invalidation.
_RULES = {
    "POSITIVE_STALL_AT_RESISTANCE": ("利好披露后接近冻结阻力，收盘仍未越过", "收盘站上冻结阻力并延续"),
    "NEGATIVE_RESILIENCE_AT_SUPPORT": ("利空披露后测试冻结支撑，收盘仍未跌破", "收盘跌破冻结支撑并延续"),
    "POSITIVE_SELL_THE_NEWS": ("利好披露后窗口收益为负", "按同一口径计算的窗口收益转正"),
    "NEGATIVE_RELIEF_REBOUND": ("利空披露后窗口收益为正", "按同一口径计算的窗口收益转负"),
    "P0_NEGATIVE_LOW_VOL_BOUNCE": ("重大利空后反弹，活动指标低于事件前基线", "反弹结束或活动指标恢复至基线"),
    "P0_POSITIVE_LOW_VOL_PULLBACK": ("重大利好后回撤，活动指标低于事件前基线", "回撤结束或活动指标恢复至基线"),
    "P0_POSITIVE_TECH_WEAKNESS": ("重大利好与技术弱势或破位并存", "技术弱势解除或收盘收复冻结支撑"),
    "P0_NEGATIVE_TECH_STRENGTH": ("重大利空与技术强势或突破并存", "技术强势消退或收盘失守冻结阻力"),
    "UNEXPLAINED_VOLUME_BREAKDOWN": ("放量破位，已查公告中无可解释该破位的已证实催化", "找到时序吻合的催化或收盘收复支撑"),
    "UNPRICED_POST_CLOSE_SHOCK": ("盘后披露重大事件，截止时尚无可观察的交易反应", "出现首个可交易时段的行情"),
    "TRADING_RESTRICTED_EVENT": ("重大事件与停牌或涨跌停封板并存", "复牌或开板后恢复可成交性"),
}


def _p0_directions(event):
    directions = _get(event, "p0_directions") or ()
    if not directions and _get(event, "priority") == "P0":
        directions = (_get(event, "direction"),)
    return tuple(direction for direction in directions if direction in {"positive", "negative"})


def _technical_signals(metrics):
    levels = _get(metrics, "support_resistance", {})
    alignment = str(_get(_get(metrics, "ma_system"), "alignment", "")).lower()
    close = _number(_get(metrics, "close"))
    support = _number(_get(levels, "p_support"))
    resistance = _number(_get(levels, "p_resistance"))
    breakdown = bool(_get(metrics, "breakdown") or (close and support and close < support))
    breakout = bool(_get(metrics, "breakout") or (close and resistance and close > resistance))
    weak = bool(_get(metrics, "weakness") or breakdown or any(term in alignment for term in ("空头", "死叉", "bearish")))
    strong = bool(_get(metrics, "strength") or breakout or any(term in alignment for term in ("多头排列", "bullish"))
                  and not weak)
    volume_ratio = _number(_get(metrics, "volume_ratio", _get(
        _get(metrics, "quant_profiles"), "volume_5d_to_20d_ratio")))
    return weak, strong, breakdown, volume_ratio


def _overlaps(left, right):
    start, end = left
    other_start, other_end = right
    return bool(start and other_start and start <= other_end and other_start <= end)


def _window_end(event_day, eligible, reaction_dates, trading_state, current_day):
    if reaction_dates:
        return reaction_dates[-1]
    if eligible is None or (current_day and eligible > current_day):
        return event_day
    sessions = _session_dates(trading_state)
    if sessions is None:
        start, _ = parse_timestamp(eligible)
        days = [start.date() + timedelta(days=offset) for offset in range(7)]
        sessions = [day.isoformat() for day in days if day.weekday() < 5]
    nominal = [day for day in sessions if day >= eligible][:REACTION_BARS]
    end = nominal[-1] if nominal else eligible
    return min(end, current_day) if current_day else end


def _conflict(kind, direction, event_ids, clock, features, confounded):
    claim, invalidation = _RULES[kind]
    forbidden = ["仅凭同窗量价变化认定公告导致涨跌"]
    watcher = "观察下一可交易时段的收盘、量能与关键价位"
    holder = "复核持仓风险和关键价位的有效性"
    checks = [invalidation]
    if kind == "TRADING_RESTRICTED_EVENT":
        forbidden.append("把封板价格或停牌前价格当作可成交价格")
        watcher = "分别核对公告影响和复牌或开板后的可成交性"
        holder = "单独评估公告影响，并核对 A 股 T+1 下的可卖数量、排队和成交情况"
        checks.append("核对复牌公告、封单变化及账户可卖数量")
    elif kind == "UNPRICED_POST_CLOSE_SHOCK":
        forbidden.append("用公告发布前的收盘价或成交量解释公告反应")
    elif kind == "UNEXPLAINED_VOLUME_BREAKDOWN" and features["catalyst_status"] == "催化未知":
        claim = "放量破位，公告覆盖不足，催化未知"
        forbidden.append("将公告覆盖不足写成没有催化")
    if features.get("includes_pre_event_trades"):
        forbidden.append("将事件日整根日线视为公告发布后的纯反应")
    if confounded:
        forbidden.append("把同窗多条重大事件的共同反应归给单篇公告")
    identity = "|".join((kind, direction, *event_ids))
    return ConflictItem(
        sha256(identity.encode()).hexdigest()[:16], kind, direction, event_ids, clock, features,
        confounded, (claim,), tuple(forbidden), watcher, holder, tuple(checks), (invalidation,),
        (f"event_conflicts.{kind}",),
    )


def _window_rules(features, positive, p0):
    result = _get(features, "reaction_return_pct")
    kinds = []
    if positive and _get(features, "touched_resistance") and not _get(features, "broke_resistance"):
        kinds.append("POSITIVE_STALL_AT_RESISTANCE")
    if not positive and _get(features, "touched_support") and not _get(features, "broke_support"):
        kinds.append("NEGATIVE_RESILIENCE_AT_SUPPORT")
    if result is not None and ((positive and result < 0) or (not positive and result > 0)):
        kinds.append("POSITIVE_SELL_THE_NEWS" if positive else "NEGATIVE_RELIEF_REBOUND")
    ratio = _get(features, "activity_ratio")
    absolute = _get(features, "absolute_return_pct")
    if p0 and ratio is not None and ratio < LOW_ACTIVITY and absolute is not None:
        if (positive and absolute < 0) or (not positive and absolute > 0):
            kinds.append("P0_POSITIVE_LOW_VOL_PULLBACK" if positive else "P0_NEGATIVE_LOW_VOL_BOUNCE")
    return kinds


def build_conflict_matrix(news_snapshot, tech_metrics, window_features_by_event=None,
                          trading_state=None, enable_clock=True, enable_window=True):
    """Return ConflictItems for a NewsSnapshot and as-of engine_metrics data."""
    events = _get(news_snapshot, "events", [])
    cutoff = _get(news_snapshot, "cutoff")
    windows = (window_features_by_event or {}) if enable_window else {}
    weak, strong, breakdown, volume_ratio = _technical_signals(tech_metrics)
    tech_day = _date(_get(tech_metrics, "analysis_date") or _get(cutoff, "market_bar_date"))
    current_day = _date(_get(cutoff, "as_of")) or tech_day
    restriction = _restriction_on(trading_state, current_day, current_day)
    as_of, _ = parse_timestamp(_get(cutoff, "as_of"))
    market_day = _date(_get(trading_state, "market_bar_date", _get(cutoff, "market_bar_date")))
    context = []
    for event in events:
        event_id = str(_get(event, "event_id", ""))
        features = windows.get(event_id)
        stamp, session, eligible = _event_timing(event, trading_state)
        day = stamp.date().isoformat() if stamp else None
        clock = classify_event_clock(event, cutoff, trading_state) if enable_clock else "DISABLED"
        if stamp and as_of and stamp > as_of:
            continue
        reaction_dates = _get(features, "reaction_dates", ())
        if market_day and any(date > market_day for date in reaction_dates):
            features, reaction_dates = None, ()
        if reaction_dates and clock == "TIME_UNKNOWN" and eligible and reaction_dates[0] >= eligible:
            clock = "REACTION_OBSERVABLE"
        end = _window_end(day, eligible, reaction_dates, trading_state, current_day)
        context.append((event, event_id, features, day, session, clock, eligible, reaction_dates, end))

    items = []
    verified_catalyst = False
    for event, event_id, features, day, session, clock, eligible, reaction_dates, end in context:
        p0 = _p0_directions(event)
        directions = p0 or (_get(event, "direction"),)
        recent = tech_day is None or bool(eligible and end and eligible <= tech_day <= end)
        overlapping = []
        for other, other_id, _, other_day, _, _, _, _, other_end in context:
            if other_id == event_id:
                continue
            other_p0 = _p0_directions(other)
            other_directions = set(other_p0 or (_get(other, "direction"),))
            opposite = any({"positive": "negative", "negative": "positive"}.get(direction)
                           in other_directions for direction in directions)
            if (opposite or (p0 and other_p0)) and _overlaps((day, end), (other_day, other_end)):
                overlapping.append(other_id)
        event_ids = (event_id, *sorted(set(overlapping)))
        confounded = bool(overlapping or len(p0) > 1)
        can_observe = clock in {"REACTION_OBSERVABLE", "DISABLED"}
        if (can_observe and recent and "negative" in directions
                and _get(event, "binding") is not False):
            verified_catalyst = True
        summary = features.to_dict() if isinstance(features, EventWindowFeatures) else dict(features or {})
        summary.update({"session": session, "first_eligible_date": eligible,
                        "event_title": _get(event, "title"), "event_priority": _get(event, "priority")})
        event_restriction = next((
            status for date in dict.fromkeys((day, eligible, *reaction_dates))
            if date and (current_day is None or date <= current_day)
            and (status := _restriction_on(trading_state, date, current_day))
        ), None) or (
            restriction if current_day is None or day == current_day or eligible == current_day or recent else None
        )
        if event_restriction:
            summary["trading_restriction"] = event_restriction
        for direction in directions:
            if direction not in {"positive", "negative"}:
                continue
            positive = direction == "positive"
            kinds = []
            if p0 and event_restriction:
                kinds.append("TRADING_RESTRICTED_EVENT")
            unpriced = clock == "AWAITING_REACTION" or (
                clock == "TRADING_RESTRICTED" and event_restriction == "SUSPENDED"
            )
            if p0 and session == "POST_CLOSE" and unpriced and not reaction_dates:
                kinds.append("UNPRICED_POST_CLOSE_SHOCK")
            if can_observe:
                if features:
                    kinds.extend(_window_rules(features, positive, p0))
                weak_now = (recent and weak) or _get(features, "broke_support", False)
                strong_now = (recent and strong) or _get(features, "broke_resistance", False)
                if p0 and (weak_now if positive else strong_now):
                    kinds.append("P0_POSITIVE_TECH_WEAKNESS" if positive else "P0_NEGATIVE_TECH_STRENGTH")
            for kind in kinds:
                items.append(_conflict(kind, direction, event_ids, clock, summary, confounded))

    if breakdown and volume_ratio is not None and volume_ratio > HIGH_ACTIVITY and not verified_catalyst:
        coverage = _get(news_snapshot, "coverage_status", "UNAVAILABLE")
        kind = "UNEXPLAINED_VOLUME_BREAKDOWN"
        summary = {"volume_ratio": volume_ratio, "activity_basis": "volume_pulse", "coverage_status": coverage,
                   "catalyst_status": "未发现证实催化" if coverage in {"COMPLETE", "EMPTY"} else "催化未知"}
        items.append(_conflict(kind, "negative", (), "NOT_APPLICABLE", summary, False))
    return items
