"""Offline adapters for investor profiles, portfolio diagnosis and stock reports."""

from copy import deepcopy
from functools import cache
import json
from pathlib import Path

from analysis_clock import resolve_analysis_cutoff, trading_session
from fact_checker import verify_portfolio_brief, verify_report_facts
from main import _attach_conflicts
from news_facts import build_news_snapshot
from portfolio_analyzer import (
    _history, _pair_correlation, _returns, analyze_three_pools, normalize_stock_code,
    render_three_pool_brief,
)
from report_generator import generate_report_markdown, repair_report_sections
from src.agents.expert_radar import ExpertRadar
from user_profile import ASSESSMENT_QUESTIONS, PRESET_PROFILES, assess_user_profile, resolve_user_profile


ROOT = Path(__file__).resolve().parent


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


@cache
def _dataset():
    scenario = _read(ROOT / "web_demo/demo_scenarios.json")
    day = scenario["target_date"]
    bundle = _read(ROOT / "data" / f"portfolio_snapshots_{day}.json")
    opens = _read(ROOT / "web_demo/demo_ohlc.json")
    if opens["as_of"] != bundle["as_of"]:
        raise RuntimeError("行情快照与开盘价不属于同一时点")
    stocks = {}
    for fact in bundle["stocks"]:
        code = fact["stock_code"]
        for bar in fact["kline_rows"]:
            bar["open"] = opens["open_by_date"][code][bar["date"]]
        stocks[code] = fact
    # Dates actually represented by the archived market. No invented next-session date.
    sessions = sorted({bar["date"] for f in stocks.values() for bar in f["kline_rows"]})
    return scenario, stocks, sessions


def _profile(payload):
    value = payload.get("profile", _dataset()[0]["defaults"]["profile"])
    if not isinstance(value, (str, dict)):
        raise ValueError("画像须为画像名称、ID 或问卷结果")
    return resolve_user_profile(value)


def _cutoff(payload):
    scenario = _dataset()[0]
    edition = payload.get("edition", scenario["defaults"]["edition"])
    if edition not in ("close", "evening"):
        raise ValueError("edition 须为 close 或 evening")
    return resolve_analysis_cutoff(scenario["target_date"], edition=edition)


def _code(raw):
    code = normalize_stock_code(raw)
    if code not in _dataset()[1]:
        raise ValueError(f"演示行情不包含股票 {raw!r}")
    return code


def profiles():
    scenario, stocks, _ = _dataset()
    presets = []
    for preset in PRESET_PROFILES.values():
        profile = preset.to_dict()
        profile["dimensions"] = dict(zip(("risk", "evidence", "tempo", "contrarian"), preset.centroid))
        presets.append(profile)
    questions = [
        {"id": q["id"], "question": q["question"], "options": [
            {"key": opt["key"], "label": opt["label"], "text": opt["label"]} for opt in q["options"]
        ]} for q in ASSESSMENT_QUESTIONS
    ]
    return {
        "profiles": presets, "questions": questions, "target_date": scenario["target_date"],
        "defaults": deepcopy(scenario["defaults"]), "scenario_label": scenario["scenario_label"],
        "stocks": [{"stock_code": c, "stock_name": f["stock_name"], "industry": f["business_profile"]["industry"]}
                   for c, f in stocks.items()],
    }


def quiz(payload):
    answers = payload.get("answers")
    if not isinstance(answers, (list, dict)):
        raise ValueError("请提交八道题的答案")
    return {"profile": assess_user_profile(answers).to_dict()}


def _with_news(code, cutoff):
    scenario, stocks, sessions = _dataset()
    # The cached archive is immutable across concurrent requests and profiles.
    fact = {**stocks[code], "cutoff": cutoff.to_dict(), "trading_state": {"session_dates": sessions},
            "quantitative_tensions": dict(stocks[code]["quantitative_tensions"])}
    raw = scenario["announcements"].get(code, [])
    snapshot = build_news_snapshot(code, cutoff, raw, {
        "source": scenario["scenario_label"], "coverage_status": "COMPLETE",
    }, close_price=fact["technical_metrics"]["close"])
    fact["news"] = snapshot.to_dict()
    fact["announcements"] = snapshot.announcements
    _attach_conflicts(fact, snapshot, True, True)
    return fact


def _group(payload, key):
    values = payload.get(key, _dataset()[0]["defaults"][key])
    if not isinstance(values, list):
        raise ValueError(f"{key} 须为股票代码列表")
    return list(dict.fromkeys(_code(value) for value in values))


def _heatmap(codes, facts, cutoff):
    returns = {code: _returns(_history(facts[code], facts[code], cutoff.market_bar_date),
                              facts[code]["trading_state"]["session_dates"]) for code in codes}
    matrix, observations = [], []
    for left in codes:
        row, counts = [], []
        for right in codes:
            corr, n, _ = _pair_correlation(returns[left], returns[right])
            row.append(corr)
            counts.append(n)
        matrix.append(row)
        observations.append(counts)
    return {"codes": codes, "matrix": matrix, "observations": observations}


def three_pool(payload):
    scenario, stocks, _ = _dataset()
    defaults = scenario["defaults"]
    cutoff = _cutoff(payload)
    facts = {code: _with_news(code, cutoff) for code in stocks}
    held, watch = _group(payload, "holdings"), _group(payload, "watchlist")
    result = analyze_three_pools(
        [facts[c] for c in held], [facts[c] for c in watch], list(facts.values()),
        target_date=cutoff.requested_date, edition=cutoff.edition, user_profile=_profile(payload),
        diversify_discovery=payload.get("diversify_discovery", defaults["diversify_discovery"]),
        discover_top_k=payload.get("discover_top_k", defaults["discover_top_k"]),
    )
    brief = render_three_pool_brief(result)
    return {**result, "heatmap": _heatmap(held, facts, cutoff), "brief": brief,
            "verification": verify_portfolio_brief(brief, result), "scenario_label": scenario["scenario_label"]}


def _checks(verdict):
    n, passed = verdict["total_metrics_checked"], verdict["passed_metrics_count"]
    targets = verdict["repair_targets"]
    numeric_ok = not any(t["reason_code"] == "METRIC_MISMATCH" for t in targets)
    rows = [{"id": "numbers", "label": "必核指标覆盖与数值匹配", "passed": numeric_ok if n else None,
             "count": passed, "total": n}]
    uncovered = set()
    for direction, label in (("negative", "重大利空覆盖"), ("positive", "重大利好覆盖")):
        evidence = verdict["p0_coverage"].get(direction, {})
        uncovered.update(evidence.get("missing_ids", ()))
        total = len(evidence.get("required_ids", ()))
        rows.append({"id": "p0_" + direction, "label": label,
                     "passed": evidence.get("passed") if total else None, "total": total,
                     "count": len(evidence.get("covered_ids", ()))})
    has_p0 = any(side.get("required_ids") for side in verdict["p0_coverage"].values())
    rows.append({"id": "ssa", "label": "重大公告与结论一致性（SSA）",
                 "passed": not verdict["ssa_checks"] if has_p0 else None})
    for key, label in (("event_claim_checks", "公告数值与原文匹配"), ("conflict_checks", "技讯冲突与计价时序"),
                       ("profile_alignment_checks", "画像适配")):
        items = verdict.get(key, [])
        if key == "event_claim_checks":
            # A missing disclosure provides no quotation to validate.
            items = [item for item in items if not item["passed"] or item["event_id"] not in uncovered]
        rows.append({"id": key, "label": label, "passed": all(i["passed"] for i in items) if items else None,
                     "count": sum(bool(i["passed"]) for i in items), "total": len(items)})
    rows.extend([
        {"id": "dual_perspective", "label": "观望者与持仓者双视角", "passed": verdict["structure"]["has_dual_perspective"]},
        {"id": "compliance", "label": "合规措辞与免责声明", "passed": (
            verdict["compliance"]["is_compliant"] and verdict["structure"]["has_compliance_disclaimer"])},
    ])
    return rows


def _levels(events, conflicts, technical):
    for event in events:
        for conflict in conflicts:
            features = conflict.get("feature_summary") or {}
            if (conflict["event_ids"] and conflict["event_ids"][0] == event["event_id"]
                    and features.get("frozen_support") is not None and features.get("frozen_resistance") is not None):
                return {"support": features["frozen_support"], "resistance": features["frozen_resistance"],
                        "basis": "pre_event", "label": "披露前冻结价位", "event_id": event["event_id"]}
    levels = technical["support_resistance"]
    return {"support": levels["p_support"], "resistance": levels["p_resistance"],
            "basis": "technical", "label": "分析日技术价位", "event_id": None}


def stock_report(payload):
    scenario = _dataset()[0]
    code = _code(payload.get("stock_code", scenario["defaults"]["stock_code"]))
    style = payload.get("report_style", "concise")
    if style not in ("full", "concise"):
        raise ValueError("report_style 须为 full 或 concise")
    cutoff = _cutoff(payload)
    fact = _with_news(code, cutoff)
    profile = _profile(payload)
    fact["user_profile"] = profile
    conflicts = fact["quantitative_tensions"]["news_technical_conflicts"]
    radar = ExpertRadar(data_root=str(ROOT / "data")).scan(
        code, cutoff.market_bar_date, conflicts=conflicts, news_snapshot=fact["news"], user_profile=profile,
    )
    markdown = generate_report_markdown(fact, radar, report_style=style)
    verification = verify_report_facts(markdown, fact)
    if not verification["verdict_V_R_M"]:
        markdown = repair_report_sections(markdown, fact, verification)
        verification = verify_report_facts(markdown, fact)
    tech = fact["technical_metrics"]
    clocks = fact["news"]["event_clock_states"]
    events = [{**e, "clock_state": clocks[e["event_id"]],
               "trading_session": trading_session(e["published_at"], e["time_precision"])}
              for e in fact["news"]["events"]]
    return {
        "stock_code": code, "stock_name": fact["stock_name"], "report_style": style, "markdown": markdown,
        "profile": profile, "as_of": cutoff.as_of.isoformat(), "target_date": cutoff.requested_date,
        "scenario_label": scenario["scenario_label"], "verification": verification, "checks": _checks(verification),
        "ohlc": fact["kline_rows"][-30:], "technical_metrics": tech, "radar": radar,
        "events": events, "conflicts": conflicts, "levels": _levels(events, conflicts, tech),
    }
