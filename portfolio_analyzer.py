"""Point-in-time three-pool diagnostics. Pool exposures are equal-weight stock counts."""

from collections import Counter
from collections.abc import Mapping
from datetime import date, time, timedelta
from html import escape
from itertools import combinations
from math import fsum, isfinite, sqrt, ulp
import re

from analysis_clock import parse_timestamp, resolve_analysis_cutoff, trading_session
from event_conflicts import (HIGH_ACTIVITY, LOW_ACTIVITY, build_conflict_matrix,
                             build_event_window_features, classify_event_clock)
from news_facts import build_news_snapshot
from user_profile import resolve_user_profile


def _number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(str(value).strip().rstrip("%％"))
    except (ValueError, TypeError, OverflowError):
        return None
    return num if isfinite(num) else None


def _fmt(value):
    if value is None:
        return "—"
    return str(int(value)) if value == int(value) else str(value)


def _dict(value):
    if hasattr(value, "to_dict"):
        return value.to_dict()
    return value if isinstance(value, Mapping) else {}


def _stamp(value):
    try:
        return parse_timestamp(value)[0]
    except (ValueError, TypeError, OverflowError):
        return None


def normalize_stock_code(value):
    """Preserve A-share leading zeroes and accept common exchange suffixes."""
    code = str(value if value is not None else "").strip().upper()
    match = re.fullmatch(r"(?:(?:SH|SZ|BJ)\.?|)(\d{1,6})(?:\.(?:SH|SZ|BJ))?", code)
    if match:
        return match.group(1).zfill(6)
    if not code or not re.fullmatch(r"[A-Z0-9._-]+", code):
        raise ValueError(f"无效股票代码 {value!r}")
    return code


def _snapshots(pool):
    if isinstance(pool, Mapping):
        if any(key in pool for key in ("stock_code", "code", "fact_dict")):
            return [pool]
        return [dict(value, stock_code=key) for key, value in pool.items()]
    return pool or ()


def _code(snapshot):
    fact = snapshot.get("fact_dict", snapshot)
    return normalize_stock_code(snapshot.get("stock_code") or fact.get("stock_code") or fact.get("code"))


def _history(fact, snapshot, market_day):
    """Keep dated close endpoints. Undated series cannot establish common sessions."""
    raw = snapshot.get("kline_rows", fact.get("kline_rows", fact.get("close_history", {}))) or ()
    points = {}
    iterable = raw.items() if isinstance(raw, Mapping) else raw
    for bar in iterable:
        if isinstance(bar, Mapping):
            day, close = bar.get("date"), bar.get("close")
        elif isinstance(bar, (tuple, list)) and len(bar) == 2:
            day, close = bar
        else:
            continue
        stamp = _stamp(day)
        if stamp is None:
            continue
        key = stamp.date().isoformat()
        if key <= market_day:
            val = _number(close)
            points[key] = val if val is not None and val > 0 else None
    return sorted(points.items())[-61:]


def _returns(history, calendar):
    """Match one-session returns only. An explicit calendar may span exchange holidays."""
    observed = {day: i for i, day in enumerate(calendar)}
    returns = {}
    for (day1, start), (day2, end) in zip(history, history[1:]):
        if start is None or end is None:
            continue
        if day1 in observed and day2 in observed:
            consecutive = observed[day2] == observed[day1] + 1
        else:
            next_day = date.fromisoformat(day1) + timedelta(days=1)
            while next_day.weekday() >= 5:
                next_day += timedelta(days=1)
            consecutive = day2 == next_day.isoformat()
        if consecutive:
            returns[(day1, day2)] = end / start - 1
    return returns


def _events(news, cutoff):
    """Keep both directions of a mixed announcement, including ID-only M1 records."""
    by_id = {}
    news_as_of = _stamp(_dict(news.get("cutoff")).get("as_of"))
    invisible = set()
    uncertain = False
    tagged = {direction: set(map(str, news.get(f"p0_{direction}_ids") or []))
              for direction in ("positive", "negative")}
    for source in news.get("events") or ():
        event = _dict(source)
        event_id = str(event.get("event_id") or event.get("id") or event.get("title") or "").strip()
        if not event_id:
            continue
        ended = _stamp(event.get("resolved_at") or event.get("expires_at"))
        inactive = event.get("active") is False or str(event.get("status", "")).lower() in {"resolved", "retracted", "expired"}
        if (ended and ended <= cutoff.as_of) or (ended is None and inactive and
                (news_as_of is None or news_as_of <= cutoff.as_of)):
            invisible.add(event_id)
            continue
        first_seen = _stamp(event.get("available_at"))
        if first_seen and first_seen > cutoff.as_of:
            invisible.add(event_id)
            continue
        stamp_value = event.get("published_at") or event.get("date")
        if not stamp_value and news_as_of and news_as_of > cutoff.as_of:
            invisible.add(event_id)
            uncertain = True
            continue
        if stamp_value:
            stamp = _stamp(stamp_value)
            if not stamp:
                invisible.add(event_id)
                uncertain = True
                continue
            precision = event.get("time_precision") or parse_timestamp(stamp_value)[1]
            if stamp > cutoff.as_of:
                invisible.add(event_id)
                continue
            if precision == "DAY_ONLY" and stamp.date() == cutoff.as_of.date() and cutoff.as_of.time() < time.max:
                # A snapshot built at this exact cutoff has already verified first-seen availability.
                seen = first_seen or news_as_of
                if seen is None or seen > cutoff.as_of:
                    invisible.add(event_id)
                    uncertain = True
                    continue
        by_id[event_id] = event
        for direction in event.get("p0_directions") or ():
            if direction in tagged:
                tagged[direction].add(event_id)
        if event.get("priority") == "P0" and event.get("direction") in tagged:
            tagged[event["direction"]].add(event_id)
    # Index-only IDs lack their own publication time. A later snapshot cannot
    # establish when they were first known.
    if news_as_of and news_as_of > cutoff.as_of:
        unknown = (tagged["positive"] | tagged["negative"]) - by_id.keys() - invisible
        invisible.update(unknown)
        uncertain = uncertain or bool(unknown)
    active = [{"event_id": event_id, "title": str(by_id.get(event_id, {}).get("title") or ""),
               "direction": direction} for direction in ("negative", "positive")
              for event_id in sorted(tagged[direction] - invisible)]
    return active, invisible, uncertain


_RESTRICTIONS = {
    "suspended": "停牌", "halted": "停牌", "limit_up": "涨停受限", "limit_down": "跌停受限",
    "limit_up_locked": "涨停封板", "limit_down_locked": "跌停封板",
    "停牌": "停牌", "涨停": "涨停受限", "跌停": "跌停受限", "涨停封板": "涨停封板", "跌停封板": "跌停封板",
}
_KIND_LABELS = {
    "UNPRICED_POST_CLOSE_SHOCK": "盘后冲击尚未计价", "TRADING_RESTRICTED_EVENT": "重大事件伴随交易受限",
    "P0_NEGATIVE_TECH_STRENGTH": "重大利空与强势走势并存", "P0_POSITIVE_TECH_WEAKNESS": "重大利好与弱势走势并存",
    "P0_NEGATIVE_LOW_VOL_BOUNCE": "重大利空后缩量反抽", "P0_POSITIVE_LOW_VOL_PULLBACK": "重大利好后缩量回撤",
    "POSITIVE_STALL_AT_RESISTANCE": "利好后在阻力位滞涨", "NEGATIVE_RESILIENCE_AT_SUPPORT": "利空后在支撑位企稳",
    "POSITIVE_SELL_THE_NEWS": "利好后回落", "NEGATIVE_RELIEF_REBOUND": "利空后反弹",
    "UNEXPLAINED_VOLUME_BREAKDOWN": "放量破位、催化待核实",
}


def _flag(value):
    return value is True or (type(value) in (str, int) and str(value).strip().lower() in {"1", "true", "yes"})


def _quote_restrictions(quote, state):
    """Use explicit session status or published limit prices on the same price basis."""
    reasons = []
    status = str(quote.get("trade_status") or quote.get("trading_status") or quote.get("status") or "").strip().lower()
    if status in _RESTRICTIONS:
        reasons.append(_RESTRICTIONS[status])
    if (str(quote.get("tradestatus", "")).strip() == "0" or _flag(quote.get("is_suspended"))
            or _flag(quote.get("suspended"))):
        reasons.append("停牌")
    close = _number(quote.get("close"))
    if close is not None and close > 0:
        if quote.get("price_basis") and state.get("price_basis") and quote["price_basis"] != state["price_basis"]:
            state = {}
        for side, keys in (("涨", ("limit_up_price", "upper_limit_price", "up_limit", "high_limit", "upper_limit", "limit_up")),
                           ("跌", ("limit_down_price", "lower_limit_price", "down_limit", "low_limit", "lower_limit", "limit_down"))):
            limit = next((n for key in keys
                          if (n := _number(quote.get(key, state.get(key)))) is not None and n > 0), None)
            if limit is not None and abs(close - limit) < 1e-8:
                flat = all(_number(quote.get(key)) == limit for key in ("low", "high", "open"))
                reasons.append(f"{side}停封板" if flat else f"收盘{side}停受限")
    return list(dict.fromkeys(reasons))


def _restriction(fact, name, cutoff):
    state = fact.get("trading_state") or {}
    if isinstance(state, str):
        state = {"status": state}
    today = cutoff.requested_date
    dated_state = state.get("by_date", {}).get(today, {})
    if isinstance(dated_state, str):
        dated_state = {"status": dated_state}
    state_stamp = _stamp(state.get("as_of") or state.get("date"))
    if state_stamp and (state_stamp > cutoff.as_of or state_stamp.date().isoformat() != today):
        state = dated_state
    else:
        state = {**state, **dated_state}
    flat_stamp = _stamp(fact.get("trading_status_as_of") or fact.get("security_status_date"))
    flat = fact if flat_stamp is None or (
        flat_stamp <= cutoff.as_of and flat_stamp.date().isoformat() == today
    ) else {}
    status = str(state.get("status") or flat.get("trading_status") or "").lower()
    reasons = []
    if (flat and re.match(r"^(?:[SN]?\*?ST|退市)", name, re.I)) or any(
        _flag(source.get(key)) for source in (state, flat) for key in ("is_st", "delisting_risk", "delisting")
    ) or "退市" in status or status in {"st", "*st", "delisting", "delisting_risk"}:
        reasons.append("ST/退市风险")
    for key, label in _RESTRICTIONS.items():
        if status == key or _flag(state.get(key)) or _flag(flat.get(key)):
            if label not in reasons:
                reasons.append(label)
    if flat_stamp and not flat:
        reasons.append("证券风险警示状态待更新")
    return list(dict.fromkeys([*reasons, *_quote_restrictions(state, {}), *_quote_restrictions(flat, {})])), state


def _m1_evidence(fact, snapshot, news, cutoff, invisible, observed_day):
    """Complete missing signals from injected records, using M1's daily-bar timing rules."""
    if fact.get("ablation_mode") in {"A0", "A1"}:
        return {}, []
    events = [event for item in news.get("events") or () if
              (event := _dict(item)).get("event_id") and str(event["event_id"]) not in invisible]
    trading = fact.get("trading_state") or {}
    state = dict(trading) if isinstance(trading, Mapping) else {"status": trading}
    days = [d for d in (cutoff.market_bar_date, observed_day, state.get("market_bar_date")) if d]
    market_day = min(days) if observed_day or state.get("market_bar_date") else None
    state.update(cutoff=cutoff, market_bar_date=market_day)
    clocks = dict(news.get("event_clock_states") or {})
    for event in events:
        event_id = str(event["event_id"])
        if event_id not in clocks:
            clocks[event_id] = classify_event_clock(event, cutoff, state)
    existing = fact.get("conflicts")
    if existing is None:
        existing = (fact.get("quantitative_tensions") or {}).get("news_technical_conflicts")
    if existing is not None:
        return clocks, existing
    bars = snapshot.get("kline_rows", fact.get("kline_rows")) or ()
    rows = [bar for bar in bars if isinstance(bar, Mapping)] if market_day else []
    windows = {str(e["event_id"]): build_event_window_features(e, rows, fact.get("benchmark_rows"), state)
               for e in events} if rows else {}
    # Preserve the original news coverage timestamp, separately from this analysis cutoff.
    news_view = {**news, "events": events, "cutoff": cutoff}
    conflicts = build_conflict_matrix(news_view, fact.get("technical_metrics") or {}, windows, state)
    return clocks, [item.to_dict() for item in conflicts]


def _stock(snapshot, pool, cutoff, profile):
    fact = snapshot.get("fact_dict", snapshot)
    code = _code(snapshot)
    built_at = _stamp(_dict(fact.get("cutoff")).get("as_of") or fact.get("as_of") or snapshot.get("as_of"))
    if built_at and built_at > cutoff.as_of:
        raise ValueError(f"{code} 事实快照晚于截止时点，请提供 {cutoff.as_of.isoformat()} 之前的快照")
    name = str(fact.get("stock_name") or snapshot.get("stock_name") or fact.get("name") or code)
    tech = fact.get("technical_metrics") or {}
    fund = fact.get("fundamental_metrics") or {}
    published = fund.get("available_at") or fund.get("disclosed_at") or fund.get("NOTICE_DATE")
    if published:
        disclosed_at, precision = parse_timestamp(published)
        if disclosed_at and (disclosed_at > cutoff.as_of or
                precision == "DAY_ONLY" and disclosed_at.date() == cutoff.as_of.date() and cutoff.as_of.time() < time.max):
            raise ValueError(f"{code} 财务指标在截止时点尚未确认披露")
    quant = tech.get("quant_profiles") or {}
    levels = tech.get("support_resistance") or {}
    tension = fact.get("quantitative_tensions") or {}
    vp = tension.get("volume_price_tension") or {}
    ma = tech.get("ma_system") or {}
    tech_date = _stamp(tech.get("analysis_date") or fact.get("base_date"))
    if tech_date and tech.get("status") != "insufficient_history" and tech_date.date().isoformat() > cutoff.market_bar_date:
        raise ValueError(f"{code} 行情快照晚于允许的交易日 {cutoff.market_bar_date}")
    news = _dict(fact.get("news") or fact.get("news_snapshot"))
    if fact.get("ablation_mode") == "A0":
        news = {"events": [], "coverage_status": "DISABLED"}
    elif not news and "announcements" in fact:
        news = build_news_snapshot(code, cutoff, fact["announcements"], fact.get("provider_meta"),
                                   close_price=_number(tech.get("close"))).to_dict()
    active, invisible, uncertain = _events(news, cutoff)
    active_ids = {e["event_id"] for e in active}
    history = _history(fact, snapshot, cutoff.market_bar_date)
    closes = {day: price for day, price in history if price is not None}
    observed_day = tech_date.date().isoformat() if tech_date else next(reversed(closes), None)
    clocks, conflicts = _m1_evidence(fact, snapshot, news, cutoff, invisible, observed_day)
    pending_event = any(
        str(e.get("event_id")) in active_ids and clocks.get(str(e.get("event_id"))) == "AWAITING_REACTION"
        and trading_session(e.get("published_at") or e.get("date"), e.get("time_precision")) == "POST_CLOSE"
        for e in map(_dict, news.get("events") or ())
    )
    conflicts = [_dict(c) for c in conflicts if not set(map(str, _dict(c).get("event_ids") or ())) & invisible
                 and all(str(day)[:10] <= cutoff.market_bar_date for day in
                         (_dict(c).get("feature_summary") or {}).get("reaction_dates") or ())]
    kinds = {c.get("kind") for c in conflicts if c.get("kind")}
    restriction, state = _restriction(fact, name, cutoff)
    for c in conflicts:
        features = c.get("feature_summary") or {}
        if c.get("kind") == "TRADING_RESTRICTED_EVENT" and str(c.get("clock_state")) == "TRADING_RESTRICTED":
            label = _RESTRICTIONS.get(str(features.get("trading_restriction", "")).lower(), "交易受限")
            if label not in restriction:
                restriction.append(label)
    market_day = cutoff.market_bar_date
    sessions = sorted(str(day)[:10] for day in state.get("session_dates") or () if str(day)[:10] <= market_day)
    stale = bool(observed_day and observed_day < (sessions[-1] if sessions else market_day))
    if observed_day == cutoff.requested_date and market_day == observed_day:
        quote = dict(tech)
        bars = snapshot.get("kline_rows", fact.get("kline_rows")) or ()
        if isinstance(bars, (list, tuple)):
            current = next((bar for bar in reversed(bars) if isinstance(bar, Mapping)
                            and str(bar.get("date", ""))[:10] == observed_day), {})
            quote.update(current)
        limit_stamp = _stamp(fact.get("price_limit_as_of") or fact.get("trading_status_as_of"))
        current_limits = limit_stamp is None or (
            limit_stamp <= cutoff.as_of and limit_stamp.date().isoformat() == observed_day
        )
        price_basis = {**(fact if current_limits else {}), **state}
        restriction = list(dict.fromkeys([*restriction, *_quote_restrictions(quote, price_basis)]))
    industry_path = (fact.get("business_profile") or {}).get("industry") or fact.get("industry") or ""
    sector = re.split(r"\s*[/／>]\s*", str(industry_path), maxsplit=1)[0].strip()
    if sector.casefold() in {"未知", "行业未知", "未知行业", "未分类", "未提供", "n/a", "unknown", "--", "—"}:
        sector = ""
    def metric(source, key, flat=None):
        return _number(source.get(key, fact.get(flat or key)))
    row = {
        "stock_code": code,  "stock_name": name, "industry": sector,
        "close": metric(tech, "close"), "support": metric(levels, "p_support", "support"),
        "resistance": metric(levels, "p_resistance", "resistance"),
        "volume_ratio": _number(quant.get("volume_5d_to_20d_ratio", tech.get("volume_ratio", vp.get("volume_ratio", fact.get("volume_ratio"))))),
        "volatility": metric(quant, "annualized_volatility_60d_pct", "volatility"),
        "percentile": metric(quant, "price_percentile_3y", "percentile"),
        "rsi": metric(tech.get("oscillators") or {}, "rsi14", "rsi"),
        "roe": metric(fund, "dupont_roe_pct", "roe"), "debt": metric(fund, "debt_ratio_pct", "debt"),
        "yield": metric(fund, "dividend_yield_pct"), "cash": metric(fund, "cash_to_netprofit_ratio"),
        "growth": metric(fund, "net_profit_growth_pct"), "revenue_growth": metric(fund, "revenue_growth_pct"),
        "valuation": metric(fund, "valuation_percentile"),
        "active_p0": active, "restriction": restriction, "news_coverage": news.get("coverage_status") or ("UNSPECIFIED" if tech or closes else "UNAVAILABLE"),
        "conflicts": sorted(_KIND_LABELS.get(k, k) for k in kinds), "history": history, "sessions": sessions,
    }
    coverage = str(row["news_coverage"]).upper()
    news_time = _stamp(_dict(news.get("cutoff")).get("as_of"))
    if uncertain or (news_time and news_time < cutoff.as_of and coverage in {"EMPTY", "COMPLETE"}):
        coverage = row["news_coverage"] = "PARTIAL"
    close, support, resistance = row["close"], row["support"], row["resistance"]
    ratio, rsi, percentile = row["volume_ratio"], row["rsi"], row["percentile"]
    defense = _number(tech.get("defense_line")) or support
    if str(ma.get("defense_anchor") or "").startswith("20日均线"):
        defense = _number(ma.get("ma20")) or defense
    row["defense"] = defense
    near_support = bool(close and support and 0 <= (close - support) / support <= 0.03000001)
    near_defense = bool(close and defense and abs(close - defense) / defense <= 0.03000001)
    near_resistance = bool(close and resistance and 0 <= (resistance - close) / resistance <= 0.03000001)
    # The native technical engine moves p_support below a new low. Freeze the
    # lows preceding the observed session before deciding whether it broke.
    prior_lows = []
    raw_bars = snapshot.get("kline_rows", fact.get("kline_rows")) or ()
    if observed_day and isinstance(raw_bars, (list, tuple)):
        for bar in raw_bars:
            if not isinstance(bar, Mapping):
                continue
            day, low = _stamp(bar.get("date")), _number(bar.get("low"))
            if day and low is not None and day.date().isoformat() < observed_day:
                prior_lows.append((day.date().isoformat(), low))
    prior_support = _number(levels.get("prior_low_60"))
    if prior_support is None and len(prior_lows) >= 5:
        prior_support = min(low for _, low in sorted(prior_lows)[-60:])
    breakdown = bool(tech.get("breakdown") or tech.get("is_new_low") or levels.get("is_new_low")
                     or (prior_support and close and close < prior_support)
                     or (support and close and close < support))
    breakout = bool(tech.get("breakout") or (resistance and close and close >= resistance))
    up = bool(tech.get("strength") or re.search("多头|bullish", str(ma.get("alignment")), re.I))
    low_vol = ratio is not None and ratio < LOW_ACTIVITY
    volume_breakdown = bool(("UNEXPLAINED_VOLUME_BREAKDOWN" in kinds) or (ratio is not None and ratio > HIGH_ACTIVITY and breakdown) or "放量破位" in str(vp.get("signal", "")))
    hot = rsi is not None and rsi >= 70
    event_directions = {e["direction"] for e in active}
    for c in conflicts:
        if c.get("kind", "").startswith("P0_") or c.get("kind") == "UNPRICED_POST_CLOSE_SHOCK":
            event_directions.add(c.get("direction"))
    signals = {
        "near_support": near_support, "near_resistance": near_resistance, "hot": hot,
        "breakout": breakout and ratio is not None and ratio > HIGH_ACTIVITY, "breakdown": volume_breakdown,
        "low_vol_divergence": bool(kinds & {"P0_NEGATIVE_LOW_VOL_BOUNCE", "P0_POSITIVE_LOW_VOL_PULLBACK"}
                                   or low_vol and (up or near_resistance or hot) or "缩量弱修复" in str(vp.get("signal", ""))),
        "unpriced": pending_event or "UNPRICED_POST_CLOSE_SHOCK" in kinds,
        "stall": bool("POSITIVE_STALL_AT_RESISTANCE" in kinds or (near_resistance or percentile is not None and percentile >= 80)
                      and low_vol or "POSITIVE_SELL_THE_NEWS" in kinds),
        "up": up,
        "negative": "negative" in event_directions,
        "positive": "positive" in event_directions,
    }
    row["signals"] = signals
    safety = list(restriction)
    if signals["negative"]:
        safety.append("有效 P0 重大利空")
    if coverage not in {"COMPLETE", "EMPTY"}:
        safety.append("公告覆盖不足")
    if close is None or close <= 0:
        safety.append("缺少有效收盘价")
    if stale:
        safety.append(f"行情滞后（最后交易日 {observed_day}）")
    row["safety_reasons"] = safety
    severe = kinds & {"TRADING_RESTRICTED_EVENT", "UNPRICED_POST_CLOSE_SHOCK",
                      "P0_POSITIVE_TECH_WEAKNESS", "P0_NEGATIVE_TECH_STRENGTH",
                      "P0_NEGATIVE_LOW_VOL_BOUNCE", "P0_POSITIVE_LOW_VOL_PULLBACK"}
    urgent = (["P0重大利空"] if signals["negative"] else []) + (["P0重大利好"] if signals["positive"] else [])
    urgent.extend(_KIND_LABELS[k] for k in sorted(severe))
    if pending_event and "UNPRICED_POST_CLOSE_SHOCK" not in severe:
        urgent.append("盘后冲击尚未计价")
    if pool == "holdings" and volume_breakdown:
        urgent.append("持仓放量破位")
    follow = list(restriction)
    if pool != "holdings" and volume_breakdown:
        follow.append("放量跌破支撑")
    if near_defense and defense != support:
        follow.append(f"临近防守线 {_fmt(defense)} 元")
    if near_support:
        follow.append(f"接近支撑位 {_fmt(support)} 元")
    if near_resistance:
        follow.append(f"接近阻力位 {_fmt(resistance)} 元")
    if hot:
        follow.append(f"RSI {_fmt(rsi)} 偏高")
    if signals["low_vol_divergence"]:
        follow.append("缩量背离")
    follow.extend(_KIND_LABELS.get(k, k) for k in sorted(kinds - severe))
    if any(abs(_number(s.get("value")) or 0) >= 15 for s in tension.get("financial_scissors") or []):
        follow.append("财报增速剪刀差达到 15 个百分点")
    if stale:
        follow.append(f"行情更新至 {observed_day}，待复核")
    if "公告覆盖不足" in safety or "缺少有效收盘价" in safety:
        follow.append("数据覆盖待复核")
    row["triage"] = "P0" if urgent else "P1" if follow else "P2"
    row["triage_reasons"] = urgent + follow or ["未触发紧急条件"]
    score, reasons = _profile_fit(row, profile["profile_id"])
    row["profile_score"], row["profile_reasons"] = score, reasons
    observation = {"CATALYST_TRACKER": "核对公告履约进度及首个可交易日的收盘与成交量",
                   "DIVIDEND_ANCHOR": "核对后续分红与现金流覆盖",
                   "CONTRARIAN_HUNTER": "观察前低能否守住、反弹量能能否恢复",
                   "VALUE_PATIENCE": "复核估值分位与下期 ROE",
                   "GROWTH_SCOUT": "复核下期收入、利润增速及订单兑现",
                   "CAPITAL_GUARDIAN": "观察支撑位与经营现金流",
                   "ALPHA_GAMBLER": "观察前低企稳与反弹的成交量"}.get(profile["profile_id"], "观察放量收盘及关键位承接")
    gates = []
    if support and profile["profile_id"] in {"CAPITAL_GUARDIAN", "DIVIDEND_ANCHOR", "CONTRARIAN_HUNTER"}:
        gates.append(f"观察收盘能否守住支撑 {_fmt(support)} 元")
    elif resistance:
        gates.append(f"收盘能否站稳阻力 {_fmt(resistance)} 元")
    if signals["unpriced"]:
        gates.append("等待公告后首个可交易时段")
    row["observation"] = "，".join([observation, *gates])
    risk = f"收盘跌破支撑 {_fmt(support)} 元时复核" if support else "支撑价缺失，复核下一交易日量价"
    if defense and defense != support:
        risk = f"跟踪防守线 {_fmt(defense)} 元；" + risk
    if signals["positive"]:
        risk += "，核对利好兑现进度"
    row["risk"] = "，".join([risk, *restriction])
    position = snapshot.get("position") or fact.get("position") or {}
    sellable = _number(position.get("sellable_shares", state.get("sellable_shares", fact.get("sellable_shares"))))
    execution = f"T+1 可卖 {_fmt(sellable)} 股" if sellable is not None else "T+1 可卖数量待账户确认"
    if "停牌" in restriction:
        execution += "，停牌期间无法成交"
    elif any("跌停" in reason for reason in restriction):
        execution += "，封板时卖单可能无法成交"
    elif any("涨停" in reason for reason in restriction):
        execution += "，涨停时核对实际盘口和可成交量"
    row["sellability"] = execution
    return row


# Points rank observed features within the selected profile. Missing features earn
# no points. Thresholds are screening preferences, not probabilities of a return.
_PROFILE_WEIGHTS = {
    "CAPITAL_GUARDIAN": {"debt": 4, "cash": 4, "low_vol": 3, "roe": 2, "support": 2},
    "DIVIDEND_ANCHOR": {"dividend": 5, "cash": 4, "low_vol": 3, "roe": 2, "debt": 2, "support": 1},
    "VALUE_PATIENCE": {"value": 6, "roe": 4, "low_price": 2, "cash": 2, "debt": 1},
    "BALANCED_ALLOCATOR": {"roe": 3, "debt": 2, "low_vol": 2, "support": 2, "up": 2, "cash": 1},
    "DISCIPLINED_SWING": {"breakout": 5, "support": 4, "volume": 2, "up": 1},
    "CONTRARIAN_HUNTER": {"oversold": 5, "low_price": 5, "support": 3, "roe": 1},
    "GROWTH_SCOUT": {"growth": 5, "revenue_growth": 4, "cash": 3, "roe": 3, "positive": 2, "up": 1},
    "CATALYST_TRACKER": {"positive": 7, "breakout": 3, "volume": 2, "growth": 1},
    "TREND_SURFER": {"breakout": 6, "up": 4, "volume": 3, "positive": 1},
    "ALPHA_GAMBLER": {"high_vol": 5, "breakout": 3, "oversold": 2, "volume": 2, "positive": 2},
}


def _profile_fit(row, profile_id):
    s = row["signals"]
    def value(key, label, test, suffix=""):
        num = row[key]
        return f"{label} {_fmt(num)}{suffix}" if num is not None and test(num) else ""
    features = {
        "debt": value("debt", "负债率", lambda n: n <= 50, "%"),
        "roe": value("roe", "ROE", lambda n: n >= 10, "%"),
        "cash": value("cash", "经营现金流/净利润", lambda n: n >= 1),
        "dividend": value("yield", "股息率", lambda n: n > 0, "%"),
        "low_vol": value("volatility", "年化波动率", lambda n: n <= 25, "%"),
        "high_vol": value("volatility", "年化波动率", lambda n: n >= 35, "%"),
        "value": value("valuation", "估值历史分位", lambda n: n <= 30, "%"),
        "low_price": value("percentile", "三年价格分位", lambda n: n <= 25, "%"),
        "oversold": value("rsi", "RSI", lambda n: n <= 35),
        "growth": value("growth", "净利润同比", lambda n: n > 10, "%"),
        "revenue_growth": value("revenue_growth", "营业收入同比", lambda n: n > 10, "%"),
        "volume": value("volume_ratio", "5日/20日均量", lambda n: n > HIGH_ACTIVITY),
        "support": f"收盘接近支撑 {_fmt(row['support'])} 元" if s["near_support"] else "",
        "up": "均线呈多头排列" if s["up"] else "",
        "breakout": f"突破阻力、均量比 {_fmt(row['volume_ratio'])}" if s["breakout"] and not s["stall"] else "",
        "positive": "重大利好已披露，未触发高位滞涨信号" if s["positive"] and not s["stall"] else "",
    }
    weights = _PROFILE_WEIGHTS[profile_id]
    matched = [key for key in weights if features[key]]
    score = round(100 * sum(weights[key] for key in matched) / sum(weights.values()), 1)
    return score, [features[key] for key in matched]


HIGH_RETURN_CORRELATION = 0.75
CORRELATION_EPSILON = 1e-12
CONCENTRATED_INDUSTRY_SHARE = 0.5
OVERLAP_PENALTY_SCALE = 24
MODERATE_OVERLAP_PENALTY_SCALE = 12
NEW_INDUSTRY_BONUS = 4
DISCOVERY_CORRELATION_THRESHOLD = 0.65
CORRELATION_PENALTY_SCALE = 20


def _pair_correlation(a, b):
    """Pearson on shared one-session intervals. Keep the raw value for thresholds."""
    common = sorted(a.keys() & b.keys())
    count = len(common)
    if count < 3:
        return None, count, "共同收益区间不足 3 个"
    avg_a = fsum(a[key] for key in common) / count
    avg_b = fsum(b[key] for key in common) / count
    da = [a[key] - avg_a for key in common]
    db = [b[key] - avg_b for key in common]
    # Near-equal daily returns may differ by the last few bits of close/previous_close.
    # Such rounding noise supplies no measurable covariance.
    flat_a = max(map(abs, da)) <= 4 * ulp(max(1.0, abs(avg_a)))
    flat_b = max(map(abs, db)) <= 4 * ulp(max(1.0, abs(avg_b)))
    if flat_a or flat_b:
        return None, count, "收益序列无波动"
    variance_a = fsum(x * x for x in da)
    variance_b = fsum(y * y for y in db)
    correlation = fsum(x * y for x, y in zip(da, db)) / (sqrt(variance_a) * sqrt(variance_b))
    for threshold in (HIGH_RETURN_CORRELATION, DISCOVERY_CORRELATION_THRESHOLD):
        if abs(correlation - threshold) <= CORRELATION_EPSILON:
            correlation = threshold
            break
    return max(-1.0, min(1.0, correlation)), count, None


def _correlations(rows):
    rets = {r["stock_code"]: _returns(r["history"], r["sessions"]) for r in rows}
    insufficient, warnings = [], []
    total = 0
    for left, right in combinations(sorted(rets), 2):
        total += 1
        correlation, count, reason = _pair_correlation(rets[left], rets[right])
        entry = {"left": left, "right": right, "observations": count}
        if reason:
            insufficient.append({**entry, "reason": reason})
        elif correlation >= HIGH_RETURN_CORRELATION:
            warnings.append({**entry, "correlation": round(correlation, 6)})
    warnings.sort(key=lambda e: (-e["correlation"], e["left"], e["right"]))
    return {"total_pairs": total, "covered_pairs": total - len(insufficient),
            "insufficient_pairs": insufficient, "warnings": warnings}


_CLUSTER_SIGNALS = {
    "超买或临近阻力": lambda s: s["hot"] or s["near_resistance"],
    "缩量背离": lambda s: s["low_vol_divergence"],
    "重大利空或盘后未计价": lambda s: s["negative"] or s["unpriced"],
}


def _portfolio_risk(rows, profile):
    n = len(rows)
    sectors = Counter(r["industry"] for r in rows if r["industry"])
    sector_warnings = [{"industry": industry, "count": count, "share": count / n}
                       for industry, count in sorted(sectors.items(), key=lambda item: (-item[1], item[0]))
                       if count / n >= CONCENTRATED_INDUSTRY_SHARE]
    clusters = []
    for signal, found in _CLUSTER_SIGNALS.items():
        codes = sorted(r["stock_code"] for r in rows if found(r["signals"]))
        if len(codes) >= 2:
            clusters.append({"signal": signal, "codes": codes})
    conservative = profile["risk_tier"] == "CONSERVATIVE" or profile["drawdown_tolerance"] == "≤8%"
    vol_limit = 35 if conservative else 50
    debt_limit = 70 if conservative else 80
    high_risk = []
    for r in rows:
        reasons = []
        if r["volatility"] is not None and r["volatility"] >= vol_limit:
            reasons.append(f"年化波动率 {_fmt(r['volatility'])}%")
        # Balance-sheet leverage is structural in financial institutions. An
        # industrial-company cutoff has no comparable meaning for these names.
        if r["industry"] not in {"银行", "非银金融", "保险", "证券"} and r["debt"] is not None and r["debt"] >= debt_limit:
            reasons.append(f"负债率 {_fmt(r['debt'])}%")
        if reasons:
            high_risk.append({"stock_code": r["stock_code"], "reasons": reasons})
    mismatch = bool(high_risk and 2 * len(high_risk) >= n and profile["risk_tier"] != "AGGRESSIVE")
    return {
        "stock_count": n,
        "sectors": {"counts": dict(sectors), "warnings": sector_warnings, "unknown": n - sum(sectors.values())},
        "correlations": _correlations(rows), "clusters": clusters,
        "style": {"mismatch": mismatch, "high_risk_codes": [r["stock_code"] for r in high_risk],
                  "exposures": high_risk, "blindspot": profile["behavioral_blindspot"],
                  "covered": sum(r["volatility"] is not None or r["industry"] not in {"银行", "非银金融", "保险", "证券"}
                                 and r["debt"] is not None for r in rows),
                  "drawdown_tolerance": profile["drawdown_tolerance"]},
    }


def _discovery_scores(stock, sectors, held_returns, enabled, *, candidate_returns=None):
    """Score one stock against holdings and any prior selections in this round sequence."""
    total = len(held_returns)
    known = sum(sectors.values())
    industry = stock["industry"]
    matching = sectors.get(industry, 0)
    overlap = matching / total if industry and known else None
    industry_adjustment = corr_adjustment = 0.0
    reasons = []
    if total:
        if overlap is None:
            reasons.append("行业覆盖不足")
        elif overlap >= CONCENTRATED_INDUSTRY_SHARE:
            industry_adjustment = -OVERLAP_PENALTY_SCALE * overlap
            reasons.append(f"{industry}占持仓 {matching}/{total}，行业重叠 {industry_adjustment:+.2f} 分")
        elif overlap > 0:
            industry_adjustment = -MODERATE_OVERLAP_PENALTY_SCALE * overlap
            reasons.append(f"{industry}占组合 {matching}/{total}，行业重叠 {industry_adjustment:+.2f} 分")
        elif known == total:
            industry_adjustment = NEW_INDUSTRY_BONUS
            reasons.append(f"补充新行业分散（{industry}，+{NEW_INDUSTRY_BONUS} 分）")
        else:
            reasons.append(f"{industry}已确认重叠 {matching}/{total}，另有 {total - known} 只行业待核")

    if candidate_returns is None:
        candidate_returns = _returns(stock["history"], stock["sessions"])
    covered = 0
    max_corr = max_code = None
    max_observations = 0
    for code in sorted(held_returns):
        corr, observations, _ = _pair_correlation(candidate_returns, held_returns[code])
        if corr is None:
            continue
        covered += 1
        # held_returns is ordered by code, so exact ties are reproducible.
        if max_corr is None or corr > max_corr:
            max_corr, max_code, max_observations = corr, code, observations
    if max_corr is not None:
        displayed = f"{max_corr:.6f}"
        if max_corr < DISCOVERY_CORRELATION_THRESHOLD <= float(displayed):
            displayed = f"{max_corr:.12f}".rstrip("0")
        description = f"与持仓 {max_code} 收益相关系数最高 {displayed}"
        if max_corr >= DISCOVERY_CORRELATION_THRESHOLD:
            corr_adjustment = -CORRELATION_PENALTY_SCALE * max_corr
            description += f"，高相关 {corr_adjustment:+.2f} 分"
        else:
            description += "，未达高相关阈值"
        reasons.append(description)
    if covered < total:
        reasons.append(f"相关性样本不足（可比 {covered}/{total} 对）")
    if not total:
        reasons.append("暂无持仓，按画像排序")
    if not enabled:
        industry_adjustment = corr_adjustment = 0.0
        reasons = ["分散度调整关闭，仅按画像排序"]
    industry_adjustment = round(industry_adjustment, 4)
    corr_adjustment = round(corr_adjustment, 4)
    adjustment = round(industry_adjustment + corr_adjustment, 4)
    return {
        "profile_fit_score": stock["profile_score"],
        "diversification_adjustment": adjustment,
        "discovery_score": round(stock["profile_score"] + adjustment, 4),
        "industry_adjustment": industry_adjustment,
        "correlation_adjustment": corr_adjustment,
        "industry_overlap_ratio": overlap,
        "industry_coverage": {"known": known, "total": total},
        "max_holding_corr": max_corr,
        "max_holding_corr_code": max_code,
        "max_holding_corr_observations": max_observations,
        "holding_corr_coverage": {"covered": covered, "total": total},
        "diversification_reasons": reasons,
    }


def analyze_three_pools(holdings=(), watchlist=(), candidate_pool=(), *, user_profile=None,
                        target_date=None, as_of=None, edition=None, discover_top_k=3,
                        diversify_discovery: bool = True):
    """Analyze as-of snapshots without model calls.

    Values may be pipeline results or stock fact dictionaries. Dated close history
    uses kline_rows or close_history. Shares, bids and trading restrictions must
    come from the caller when available. Exposures are by stock count because
    position sizes are optional. Discovery ranks by profile fit plus the optional
    overlap adjustment (points, not a probability). Each selection becomes a
    reference position for the next round. Ties use stock code.
    """
    if isinstance(discover_top_k, bool) or not isinstance(discover_top_k, int) or discover_top_k < 0:
        raise ValueError("discover_top_k 须为非负整数")
    if not isinstance(diversify_discovery, bool):
        raise ValueError("diversify_discovery 须为布尔值")
    cutoff = resolve_analysis_cutoff(target_date, as_of, edition)
    profile = resolve_user_profile(user_profile or "BALANCED_ALLOCATOR")
    stocks = {}
    audit = []
    for pool, raw in (("holdings", holdings), ("watchlist", watchlist)):
        for snapshot in _snapshots(raw):
            code = _code(snapshot)
            if code not in stocks:
                stocks[code] = (pool, _stock(snapshot, pool, cutoff, profile))
    held = [r for pool, r in stocks.values() if pool == "holdings"]
    watched = [r for pool, r in stocks.values() if pool == "watchlist"]
    held.sort(key=lambda r: (r["triage"], r["stock_code"]))
    watched.sort(key=lambda r: (-r["profile_score"], r["stock_code"]))
    actual_risk = _portfolio_risk(held, profile)
    held_returns = {r["stock_code"]: _returns(r["history"], r["sessions"])
                    for r in sorted(held, key=lambda r: r["stock_code"])}
    held_sectors = actual_risk["sectors"]["counts"]
    eligible, seen = [], set()
    for snapshot in _snapshots(candidate_pool):
        code = _code(snapshot)
        if code in seen:
            continue
        seen.add(code)
        fact = snapshot.get("fact_dict", snapshot)
        record = {"stock_code": code, "stock_name": str(fact.get("stock_name") or fact.get("name") or code)}
        if code in stocks:
            owner = "持仓池" if stocks[code][0] == "holdings" else "自选池"
            audit.append({**record, "reasons": [f"已在{owner}"], "status": "overlap"})
            continue
        stock = _stock(snapshot, "discovery", cutoff, profile)
        if stock["safety_reasons"]:
            audit.append({**record, "status": "filtered", "reasons": stock["safety_reasons"]})
        elif not stock["profile_reasons"]:
            audit.append({**record, "status": "no_evidence", "reasons": ["无已验证的画像匹配依据"]})
        else:
            eligible.append(stock)
    working_sectors, working_returns = Counter(held_sectors), dict(held_returns)
    candidate_returns = {stock["stock_code"]: _returns(stock["history"], stock["sessions"]) for stock in eligible}

    def rank(candidates):
        scored = [(stock, _discovery_scores(stock, working_sectors, working_returns, diversify_discovery,
                                           candidate_returns=candidate_returns[stock["stock_code"]]))
                  for stock in candidates]
        return sorted(scored, key=lambda item: (-item[1]["discovery_score"], item[0]["stock_code"]))

    picked = []
    if diversify_discovery:
        for _ in range(min(discover_top_k, len(eligible))):
            stock, scores = rank(eligible)[0]
            picked.append((stock, scores))
            eligible.remove(stock)
            if stock["industry"]:
                working_sectors[stock["industry"]] += 1
            working_returns[stock["stock_code"]] = candidate_returns[stock["stock_code"]]
        remaining = rank(eligible)
    else:
        ranked = rank(eligible)
        picked, remaining = ranked[:discover_top_k], ranked[discover_top_k:]

    discovered = [{**stock, **scores} for stock, scores in picked]
    for index, (stock, scores) in enumerate(picked + remaining):
        selected = index < len(picked)
        audit.append({"stock_code": stock["stock_code"], "stock_name": stock["stock_name"],
                      "status": "selected" if selected else "below_cutoff",
                      "industry": stock["industry"], "profile_score": stock["profile_score"],
                      "profile_reasons": stock["profile_reasons"], **scores,
                      "reasons": stock["profile_reasons"] if selected else ["排序在本次名额之外"]})
    potential_risk = _portfolio_risk(held + watched, profile) if watched else actual_risk
    for stock in held + watched + discovered:
        stock.pop("history")  # Combined risk has consumed the dated series.
        stock.pop("sessions")
    return {"holdings": held, "watchlist": watched, "discovery": discovered,
            "diversify_discovery": diversify_discovery,
            "discovery_audit": sorted(audit, key=lambda r: r["stock_code"]),
            "portfolio_risk": actual_risk, "potential_risk": potential_risk,
            "user_profile": profile, "default_profile": user_profile is None,
            "target_date": cutoff.requested_date, "as_of": cutoff.as_of.isoformat()}


analyze_three_pool = analyze_three_pools


def _event_text(row):
    return "、".join(f"P0{'利好' if e['direction'] == 'positive' else '利空'}〔{e['event_id']}〕{e['title']}"
                    for e in row["active_p0"])


def portfolio_table_cells(row, pool):
    """Return raw cells in display order; price always belongs to this ticker."""
    identity = f"{row['stock_code']} {row['stock_name']}"
    price = _fmt(row["close"])
    evidence = _event_text(row)
    if row["news_coverage"] not in {"COMPLETE", "EMPTY"}:
        evidence = "；".join(filter(None, (evidence, "公告覆盖不足，P0 待核")))
    conflict = "、".join(row["conflicts"])
    assessment = "，".join(dict.fromkeys(row["triage_reasons"]))
    profile_evidence = "、".join(row["profile_reasons"][:3]) or "画像依据不足"
    fit = f"{_fmt(row['profile_score'])} 分 · {profile_evidence}"
    if pool == "holdings":
        return [identity, price, row["triage"] + " · " + assessment, row["risk"],
                row["sellability"], "；".join(filter(None, (conflict, evidence))) or "—"]
    if pool == "watchlist":
        return [identity, price, row["triage"] + " · " + assessment, fit,
                row["observation"], "；".join(filter(None, (conflict, evidence))) or "—"]
    if pool == "discovery":
        if "discovery_score" in row:
            adjustment = row["diversification_adjustment"]
            signed = ("+" if adjustment > 0 else "") + _fmt(adjustment)
            scores = (f"画像 {_fmt(row['profile_fit_score'])} 分 · 排序 {_fmt(row['discovery_score'])} 分"
                      f"（调整 {signed}）")
            fit = "；".join((scores, profile_evidence, *row["diversification_reasons"]))
        return [identity, price, fit, row["observation"], row["risk"],
                "；".join(filter(None, (conflict, evidence))) or "—"]
    raise ValueError(f"未知池 {pool!r}")


def _cell(text):
    return escape(" ".join(str(text).split()), quote=False).replace("|", "&#124;")


def portfolio_table_row(row, pool):
    return "| " + " | ".join(_cell(text) for text in portfolio_table_cells(row, pool)) + " |"


def _risk_card(risk):
    n = risk["stock_count"]
    sectors, correlations, style = risk["sectors"], risk["correlations"], risk["style"]
    conc = "、".join(f"{v['industry']} {v['count']}/{n}（{v['share']:.0%}）" for v in sectors["warnings"])
    sector_text = conc or ("行业覆盖不足，集中度待核" if sectors["unknown"] else "未达 50%")
    if sectors["unknown"]:
        sector_text += f"；行业未知 {sectors['unknown']} 只"
    cor = correlations["warnings"]
    cor_text = "、".join(f"{p['left']}/{p['right']} {p['correlation']:.2f}（{p['observations']} 期）" for p in cor[:3])
    if len(cor) > 3:
        cor_text += f" 等 {len(cor)} 对"
    corr_coverage = f"{correlations['covered_pairs']}/{correlations['total_pairs']} 对可评估"
    if correlations["insufficient_pairs"]:
        corr_coverage += "，其余共同收益数据不足"
    if not cor_text:
        cor_text = "可评估股票对均低于 0.75" if correlations["covered_pairs"] else "暂无可评估股票对"
    cluster_text = "；".join(c["signal"] + " " + "、".join(c["codes"][:4]) + (f" 等 {len(c['codes'])} 只" if len(c["codes"]) > 4 else "") for c in risk["clusters"]) or "无同类信号同时出现"
    if style["mismatch"]:
        exposure = "、".join(f"{e['stock_code']}（{'、'.join(e['reasons'])}）" for e in style["exposures"][:3])
        if len(style["exposures"]) > 3:
            exposure += f" 等 {len(style['exposures'])} 只"
        style_text = f"画像错配，容忍回撤 {style['drawdown_tolerance']}；{exposure}。{style['blindspot']}"
    else:
        style_text = f"已覆盖 {style['covered']}/{n} 只，" + ("未触发错配" if style["covered"] else "敞口依据不足")
    return [sector_text, cor_text + "；" + corr_coverage, cluster_text, style_text]


def render_three_pool_brief(analysis, *, report_style="concise"):
    """Render the daily overview, optionally adding per-stock facts and audit evidence."""
    if report_style not in {"full", "concise"}:
        raise ValueError("report_style 须为 full 或 concise")
    profile = analysis["user_profile"]["name"]
    if analysis.get("default_profile"):
        profile += "（默认）"
    held, watched, discovered = (analysis[key] for key in ("holdings", "watchlist", "discovery"))
    lines = ["# MetricLens 每日三池速览诊断", "",
             f"{analysis['as_of']} · 画像 {profile} · 持仓 {len(held)} 只 / 自选 {len(watched)} 只 / 新观察 {len(discovered)} 只",
             "", "## ① 今日 30 秒行动速览", ""]
    urgent = [(r, label) for group, label in ((held, "持仓"), (watched, "自选")) for r in group if r["triage"] == "P0"]
    if urgent:
        lines.append("P0 优先复核：" + "；".join(f"{label} {r['stock_code']}（{_cell('、'.join(r['triage_reasons'][:2]))}）"
                                                for r, label in urgent[:5])
                     + (f"；另有 {len(urgent) - 5} 只，详见下表" if len(urgent) > 5 else ""))
    elif held or watched:
        lines.append("现有证据中未触发 P0。")
    else:
        lines.append("本期未提供持仓与自选股票。")
    gaps = [r["stock_code"] for r in held + watched if r["news_coverage"] not in {"COMPLETE", "EMPTY"}]
    if gaps:
        lines.append(f"公告覆盖不足 {len(gaps)} 只（{'、'.join(gaps[:5])}{' 等' if len(gaps) > 5 else ''}），重大利好与利空仍待核实。")
    lines.append(f"P1 重点跟踪 {sum(r['triage'] == 'P1' for r in held + watched)} 只，P2 平稳 {sum(r['triage'] == 'P2' for r in held + watched)} 只。")
    lines.extend(["", "## ② 组合级风险体检", "", "按股票数等权统计；自选叠加为假设情景。",
                  "", "| 口径 | 行业集中 | 走势共振 / 同步回撤风险 | 信号扎堆 | 画像适配 |",
                  "|---|---|---|---|---|"])
    for label, key in (("实际持仓", "portfolio_risk"), ("持仓＋自选", "potential_risk")):
        if key == "potential_risk" and not watched:
            continue
        risk = analysis[key]
        lines.append("| " + " | ".join([label, *(_cell(s) for s in _risk_card(risk))]) + " |" if risk["stock_count"]
                     else f"| {label} | 暂无标的 | — | — | — |")
    blocks = [
        ("③ 持仓池", "holdings", held, "股票 | 收盘（元） | 紧急度与依据 | 防守/失效点 | 可卖性 | 技讯冲突与 P0"),
        ("④ 自选池", "watchlist", watched, "股票 | 收盘（元） | 紧急度与依据 | 画像契合 | 入场观察条件 | 技讯冲突与 P0"),
        ("⑤ 每日新股观察池", "discovery", discovered, "股票 | 收盘（元） | 画像契合与入选依据 | 观察门槛 | 风险/失效点 | 技讯冲突与 P0"),
    ]
    for title, key, rows, headers in blocks:
        lines.extend(["", "## " + title, ""])
        if key == "discovery" and "diversify_discovery" in analysis:
            if analysis["diversify_discovery"]:
                lines.append("按画像契合分加持仓分散度调整排序。" if held else "当前没有持仓，按画像契合分排序。")
            else:
                lines.append("仅按画像契合分排序（已关闭持仓分散度加权）。")
            lines.append("")
        if not rows:
            lines.append("本池暂无标的。")
            continue
        lines.extend(["| " + headers + " |", "|---|---|---|---|---|---|"])
        lines.extend(portfolio_table_row(row, key) for row in rows)
    audit = analysis["discovery_audit"]
    excluded = [a for a in audit if a["status"] in {"filtered", "overlap", "no_evidence"}]
    filter_groups = {}
    for item in excluded:
        for reason in item["reasons"]:
            filter_groups.setdefault(reason, []).append(item["stock_code"])
    audit_text = "；".join(f"{_cell(reason)} {len(codes)} 只（{'、'.join(codes[:4])}{' 等' if len(codes) > 4 else ''}）"
                         for reason, codes in filter_groups.items())
    lines.extend(["", "过滤审计：" + (audit_text or "无过滤记录") + "。"])
    outside = sum(a["status"] == "below_cutoff" for a in audit)
    if outside:
        lines.append(f"另有 {outside} 只符合底线，排序在本期名额之外。")
    if report_style == "full":
        lines.extend(["", "### 逐股证据与覆盖", ""])
        evidence_fields = (("roe", "ROE", "%"), ("debt", "负债率", "%"), ("volatility", "60 日年化波动率", "%"),
                           ("rsi", "RSI14", ""), ("volume_ratio", "5 日/20 日均量比", ""),
                           ("percentile", "三年价格分位", "%"), ("cash", "经营现金流/净利润", ""))
        coverage_labels = {"COMPLETE": "完整", "EMPTY": "已查询，无公告", "PARTIAL": "部分覆盖",
                           "UNAVAILABLE": "无法获取", "DISABLED": "本次关闭", "UNSPECIFIED": "快照未注明"}
        for group in (held, watched, discovered):
            for row in group:
                facts = [f"{label} {_fmt(row[key])}{unit}" for key, label, unit in evidence_fields if row[key] is not None]
                coverage = coverage_labels.get(row["news_coverage"], "待核实")
                lines.append(f"- {row['stock_code']} {_cell(row['stock_name'])} · 申万行业 {_cell(row['industry']) or '未提供'} · "
                             + "，".join([*facts, f"公告{coverage}"]))
        if not (held or watched or discovered):
            lines.append("无可展示的股票数据。")
        if excluded:
            lines.extend(["", "逐股过滤明细", ""])
            lines.extend(f"- {entry['stock_code']} {_cell(entry['stock_name'])} · {_cell('、'.join(entry['reasons']))}"
                         for entry in excluded)
    lines.extend(["", "## ⑥ 免责声明", "", "本速览按已披露数据整理，仅供观察与风险复核，不构成投资建议。"])
    return "\n".join(lines) + "\n"
