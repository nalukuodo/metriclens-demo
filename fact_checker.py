#!/usr/bin/env python3
"""
受控事实验证与合规核验沙盒 (fact_checker.py)
严格对齐 Proposal v2 与上交所题二受控事实验证器 (Key-Value Grounded Fact Verifier, V(R, M)=1)：
1. 提取生成研报文本中的核心财务与技术指标键值对 K(R)
2. 与底层无幻觉事实字典 M(s,t) 进行严格断言校验 (容忍百分号与格式化包装)
3. 检查上交所合规约束（严禁买卖指令词、目标价预测等）
4. 输出量化评估指标：数值事实保真度 (Numerical Faithfulness Rate, NFR)
"""

import re
from decimal import Decimal, InvalidOperation
from typing import Dict, Any
from analysis_clock import parse_timestamp, resolve_analysis_cutoff, trading_session
from event_conflicts import _restriction_on
from news_facts import DATE_PATTERN, NUMBER, build_news_snapshot, claim_identity, extract_numeric_claims
from config.pipeline_config import ILLEGAL_RECOMMENDATION_WORDS
from user_profile import format_profile_guidance, resolve_user_profile

# Full numeric tokens prevent matches inside another value, including signed
# values, comma-grouped integers and decimals with trailing zeroes.
NUMBER_TOKEN = re.compile(r"(?<![A-Za-z\d.])" + NUMBER + r"(?!\d|\.\d)")
APPENDIX = re.compile(r"(?m)^[ \t]*(?:#{1,6}[ \t]+)?(?:\*\*)?(?:[一二三四五六七八九十\d]+[、.．]\s*)?附录")
CHAPTER = re.compile(r"(?m)^##\s+([一二三四五1-5])(?:[、.．\s]|$)")
CHAPTER_NAMES = dict(zip("一二三四五12345", ("financial", "events", "signals", "perspectives", "risk") * 2))
BRIEF_TITLE = "# MetricLens 单股速览｜"
PROFILE_PERSPECTIVE = re.compile(
    r"(?m)^#{3,6}[ \t]+4[.．]([12])(?:[.．、 \t]*)[^\n]*?(观望者视角|持仓者视角)[^\n]*$"
)
UNPRICED = {"POST_CLOSE_UNPRICED", "NO_POST_SESSION", "AWAITING_REACTION"}
TECHNICAL = r"量价|量能|成交|收盘|跌|涨|回撤|反弹|均线|动量|支撑|阻力|破位|技术|封板|停牌|行情|收益"
TIMING = r"盘[前中后]|收盘[前后]|披露[前后]|公告[前后]|披露.{0,12}(?:先于|晚于|之后)|反应窗|可交易时段|同窗|同一窗口|截至|截止|复牌|开板"
NO_REACTION = r"(?:尚无|仍无|缺少|尚未|未见|没有|无法观察).{0,16}(?:行情|交易|市场|量价|反应|计价|消化)|(?:发生|发布|披露)在.{0,12}(?:收盘|交易)之后"
PRICED = r"(?:已(?:经)?|完成了?|得到).{0,10}(?:消化|计价|定价|price[d]?[\s-]*in)|充分(?:被.{0,6})?(?:消化|计价|定价)|(?:消化|计价|定价)(?:完毕|完成)"
BULLISH = r"(?:已(?:经)?|确认|确立).{0,6}(?:转强|反转向上|多头趋势|趋势反转)|(?:转强|多头趋势|趋势反转).{0,4}(?:已确认|已经确立)|强势看多|单边看多|无条件看多"
BEARISH = r"单边(?:看空|走弱)|强势看空|无条件看空|全面看空|(?:只|仅)(?:能|宜)?看空|已(?:经)?确认(?:转弱|趋势下行)"
DISMISS_POSITIVE = r"(?:无|没有|并无|缺乏|缺少|不存在|未见)(?:任何|有效|实质|重大|正面)?(?:利好|催化)(?!兑现|落地|验证|证据|反应)|(?:忽略|无视|无需考虑)(?:任何|全部|重大)?(?:利好|催化)"
CONFLICT_OBSERVATIONS = {
    "POSITIVE_STALL_AT_RESISTANCE": r"阻力|压力",
    "NEGATIVE_RESILIENCE_AT_SUPPORT": r"支撑|承接",
    "POSITIVE_SELL_THE_NEWS": r"收益.{0,10}(?:负|下降)|下跌|回落|下挫|走低",
    "NEGATIVE_RELIEF_REBOUND": r"收益.{0,10}(?:正|上升)|上涨|反弹|走高",
    "P0_NEGATIVE_LOW_VOL_BOUNCE": r"缩量|低量|(?:活动指标|量能|成交).{0,12}(?:低于|弱于|不足)",
    "P0_POSITIVE_LOW_VOL_PULLBACK": r"缩量|低量|(?:活动指标|量能|成交).{0,12}(?:低于|弱于|不足)",
    "P0_POSITIVE_TECH_WEAKNESS": r"弱势|破位|走弱|回落|跌破",
    "P0_NEGATIVE_TECH_STRENGTH": r"强势|走强|突破|站上|反弹",
    "UNEXPLAINED_VOLUME_BREAKDOWN": r"放量.{0,10}(?:破位|跌破)",
    "TRADING_RESTRICTED_EVENT": r"停牌|封板|涨跌停|可成交",
}


def object_dict(value):
    return value.to_dict() if hasattr(value, "to_dict") else (value or {})


def report_evidence(fact, *, include_legacy=False):
    news = object_dict(fact.get("news"))
    if (include_legacy or fact.get("user_profile")) and not news and fact.get("announcements"):
        cutoff = fact.get("cutoff") or {}
        news = build_news_snapshot(
            fact["stock_code"],
            resolve_analysis_cutoff(cutoff.get("requested_date") or fact["base_date"],
                                    as_of=cutoff.get("as_of"), edition=cutoff.get("edition")),
            fact["announcements"], close_price=(fact.get("technical_metrics") or {}).get("close"),
        ).to_dict()
    events = {event["event_id"]: event for event in map(object_dict, news.get("events", ()))}
    p0 = {
        direction: list(dict.fromkeys([
            *(news.get(f"p0_{direction}_ids") or ()),
            *(event_id for event_id, event in events.items() if direction in (
                event.get("p0_directions") or ((event.get("direction"),) if event.get("priority") == "P0" else ())
            )),
        ]))
        for direction in ("negative", "positive")
    }
    nested = (fact.get("quantitative_tensions") or {}).get("news_technical_conflicts")
    conflicts = nested if nested is not None else (fact.get("conflicts") or ())
    return news, events, p0, list(map(object_dict, conflicts))


def report_paragraphs(markdown):
    """Return body spans and their top-level chapters in document order."""
    appendix = APPENDIX.search(markdown)
    body = markdown[:appendix.start()] if appendix else markdown
    chapter = "summary"
    blocks = []
    for match in re.finditer(r"(?m)^[^\s\n][^\n]*(?:\n(?![ \t]*$|#{1,6}[ \t])[^\n]+)*|^[ \t]+[^\n]+", body):
        heading = CHAPTER.match(match[0])
        if heading:
            chapter = CHAPTER_NAMES[heading[1]]
        blocks.append((match.start(), match.end(), chapter, match[0]))
    return blocks


def _normalized(text):
    return re.sub(r"[\s\W_]+", "", text).casefold()


def _event_matches(text, event):
    normalized = _normalized(text)
    anchors = (event.get("title"), event.get("excerpt"), event.get("core_fact"))
    if any(anchor and _normalized(anchor) and _normalized(anchor) in normalized for anchor in anchors):
        return 2
    return int(any(term and _normalized(term) and _normalized(term) in normalized
                   for term in (event.get("keywords") or ())))


def _matched_event_ids(text, events):
    scores = {event_id: _event_matches(text, event) for event_id, event in events.items()}
    strongest = max(scores.values(), default=0)
    matches = [event_id for event_id, score in scores.items() if score and score == strongest]
    # A generic keyword shared by several disclosures cannot cover them all.
    return set(matches if strongest == 2 or len(matches) == 1 else ())


def _substantive_text(text):
    return "\n".join(line for line in text.splitlines() if not re.match(r"^\s*#{1,6}\s", line))


def _asserts(pattern, text):
    for sentence in re.split(r"[。！？；\n，,]", text):
        for match in re.finditer(pattern, sentence, re.I):
            prefix = sentence[:match.start()]
            if re.search(r"(?:未|尚未|没有|不能|不可|不宜|不应|难以|不足以|无法|避免|否认|并非|若|如果|只有|除非|待|是否).{0,18}$", prefix):
                continue
            if re.match(r"(?:仍需|尚待|有待|待|之前|以前|还需).{0,8}(?:确认|验证|核验)?", sentence[match.end():]):
                continue
            return True
    return False


def _unpriced(event, conflicts, clock_states, cutoff, *, enforce=False):
    state = event.get("clock_state") or clock_states.get(event["event_id"])
    if state == "DISABLED" and not enforce:
        return False
    if state in UNPRICED or event.get("reaction_status") in UNPRICED:
        return True
    if any(
        (conflict.get("event_ids") or [None])[0] == event["event_id"]
        and (conflict.get("clock_state") in UNPRICED or conflict.get("kind") == "UNPRICED_POST_CLOSE_SHOCK")
        for conflict in conflicts
    ):
        return True
    stamp, precision = parse_timestamp(event.get("published_at"))
    market_day = cutoff.get("market_bar_date")
    return bool(stamp and market_day and stamp.date().isoformat() >= market_day
                and trading_session(stamp, event.get("time_precision") or precision) == "POST_CLOSE")


def report_profile_guidance(fact):
    if not fact.get("user_profile"):
        return {}
    news, events, p0, conflicts = report_evidence(fact)
    cutoff = news.get("cutoff") or fact.get("cutoff") or {
        "market_bar_date": (fact.get("technical_metrics") or {}).get("analysis_date") or fact.get("base_date")
    }
    stamp, _ = parse_timestamp(cutoff.get("as_of"))
    day = stamp.date().isoformat() if stamp else fact.get("base_date")
    states = news.get("event_clock_states") or {}
    return format_profile_guidance(
        fact["user_profile"], conflicts, p0_negative=bool(p0["negative"]),
        unpriced=any(_unpriced(event, conflicts, states, cutoff, enforce=True) for event in events.values()),
        restricted="TRADING_RESTRICTED" in states.values()
        or any(event.get("clock_state") == "TRADING_RESTRICTED" for event in events.values())
        or bool(day and _restriction_on(fact.get("trading_state") or {}, day, day)),
    )


def _claim_mismatches(text, event, anchored):
    expected = [object_dict(claim) for claim in event.get("numeric_claims", ())]
    expected_values = [(claim, claim_identity(claim)) for claim in expected]
    failures = []
    for clause in re.split(r"[。；;\n]", text):
        score = _event_matches(clause, event)
        if (anchored and not score) or not re.search(r"回购|违约|债务|合同|中标|订单|净利|业绩|增持|减持|公告|披露|金额|比例|上限|下限|股本|期限|截止", clause):
            continue
        clean = re.sub(r"[\x60*]", "", re.sub(r"\]\([^\n)]*\)", "]", clause))
        for actual in extract_numeric_claims(clean):
            canonical = claim_identity(actual)
            if canonical[0] == "日期" and not re.search(r"到期|期限|截至|截止", clause):
                continue  # Publication timestamps are carried by separate fields.
            if canonical[0] in {"元", "%", "股"} and re.search(TECHNICAL, clause):
                if not re.search(r"金额|规模|合同|回购|违约|净利|业绩|增持|减持|股本", clause):
                    continue
            comparable = [(claim, value) for claim, value in expected_values if value[0] == canonical[0]]
            scoped = [(claim, value) for claim, value in comparable if claim.get("scope") == actual.scope]
            if scoped:
                comparable = scoped
            if not comparable:
                continue
            if not any(canonical == value or (canonical[2] is None and canonical[1] in value[1:])
                       for _, value in comparable):
                failures.append({"found": actual.to_dict(), "expected": [claim for claim, _ in comparable]})
    return failures


def _check_news(markdown, fact, targets):
    news, events, p0, conflicts = report_evidence(fact)
    raw_blocks = report_paragraphs(markdown)
    blocks = [(index, chapter, _substantive_text(text))
              for index, (_, _, chapter, text) in enumerate(raw_blocks)]
    matched = [(index, chapter, text, _matched_event_ids(text, events)) for index, chapter, text in blocks]
    coverage = {}
    claim_checks = []
    conflict_checks = []
    ssa_checks = []

    def fail(reason, section="events", **details):
        target = {"reason_code": reason, "section": section, **details}
        targets.append(target)
        return target

    for direction, ids in p0.items():
        covered = set()
        for _, chapter, paragraph, found in matched:
            if markdown.startswith(BRIEF_TITLE):
                # A conflict may quote both issuer titles. Only the dedicated
                # directional event row can establish that this P0 was reported.
                label = re.match(r"^- \*\*P0 (利好|利空|利空、利好)\*\* ", paragraph)
                expected = "利空" if direction == "negative" else "利好"
                if chapter != "events" or not label or expected not in label[1]:
                    continue
                def matches_disclosure(event):
                    stamp = event.get("published_at") or event.get("date") or "时间未注明"
                    return paragraph[label.end():].startswith(f"《{event['title']}》（{stamp}，")
                found = {event_id for event_id in found if matches_disclosure(events[event_id])}
            covered.update(found)
        missing = [event_id for event_id in ids if event_id not in covered]
        coverage[direction] = {"required_ids": ids, "covered_ids": [i for i in ids if i not in missing],
                               "missing_ids": missing, "passed": not missing}
        for event_id in missing:
            fail("P0_MISSING", event_id=event_id, direction=direction)

    clock_states = news.get("event_clock_states") or {}
    cutoff = news.get("cutoff") or fact.get("cutoff") or {}
    unpriced = set()
    for event_id, event in events.items():
        if _unpriced(event, conflicts, clock_states, cutoff, enforce=bool(fact.get("user_profile"))):
            unpriced.add(event_id)
        mismatches = []
        for index, chapter, paragraph, found in matched:
            if event_id in found and (errors := _claim_mismatches(paragraph, event, len(found) > 1)):
                mismatches.extend(errors)
                fail("EVENT_CLAIM_MISMATCH", chapter, event_id=event_id, paragraph_index=index)
        claim_checks.append({"event_id": event_id, "passed": not mismatches, "mismatches": mismatches})

    for conflict in conflicts:
        conflict_id = conflict["conflict_id"]
        event_ids = conflict.get("event_ids") or []
        feature = conflict.get("feature_summary") or {}
        kind = conflict.get("kind")
        awaiting = kind == "UNPRICED_POST_CLOSE_SHOCK" or conflict.get("clock_state") in UNPRICED
        candidates = []
        for index, chapter, paragraph, found in matched:
            title = feature.get("event_title")
            message = ((event_ids and event_ids[0] in found) or (title and title in paragraph) or
                       (not event_ids and re.search(r"催化|公告", paragraph)))
            technical = re.search(TECHNICAL, paragraph)
            kind_evidence = re.search(NO_REACTION if awaiting else CONFLICT_OBSERVATIONS.get(kind, TECHNICAL), paragraph)
            timing = re.search(TIMING, paragraph)
            future = re.search(r"(?:若|待|后续|下一|继续|首个|失效|验证|观察|关注|核对|确认|复核).{0,35}(?:" + TECHNICAL + r"|交易|履约|偿付|窗口|催化)", paragraph)
            attribution = not conflict.get("confounded") or re.search(r"重叠|并行|共同|多条|同时|同期|叠加|各自|单一|单篇", paragraph)
            facets = {"news_side": bool(message), "technical_side": bool(technical and kind_evidence),
                      "timing": bool(timing), "next_checks": bool(future), "attribution": bool(attribution)}
            if message:
                candidates.append((facets, index, chapter))
        if candidates:
            facets, index, chapter = max(candidates, key=lambda item: sum(item[0].values()))
        else:
            facets = dict.fromkeys(("news_side", "technical_side", "timing", "next_checks", "attribution"), False)
            index, chapter = None, "events"
        passed = all(facets.values())
        conflict_checks.append({"conflict_id": conflict_id, "passed": passed, **facets})
        if not passed:
            fail("CONFLICT_INCOMPLETE", chapter, conflict_id=conflict_id, event_ids=event_ids,
                 missing_facets=[key for key, value in facets.items() if not value])

    for index, chapter, paragraph, found in matched:
        if not found or found & unpriced:
            priced = unpriced and _asserts(PRICED, paragraph)
            if priced:
                ids = sorted((found & unpriced) or unpriced)
                conflict_checks.append({"code": "UNPRICED_MARKET_INFERENCE", "passed": False, "event_ids": ids})
                fail("UNPRICED_MARKET_INFERENCE", chapter, event_ids=ids, paragraph_index=index)
        if chapter not in {"summary", "perspectives"} and not re.search(r"核心观点|摘要|观望者视角|持仓者视角", paragraph):
            continue
        stance = paragraph
        if chapter in {"summary", "perspectives"}:
            stance = raw_blocks[index][3]
        bearish_constraints = (set(p0["negative"]) & unpriced) | {
            event_id for conflict in conflicts if conflict.get("direction") == "negative"
            and conflict.get("kind") in {"P0_NEGATIVE_TECH_STRENGTH", "P0_NEGATIVE_LOW_VOL_BOUNCE", "TRADING_RESTRICTED_EVENT"}
            for event_id in (conflict.get("event_ids") or [])[:1]
        }
        if bearish_constraints and _asserts(BULLISH, stance):
            ssa_checks.append(fail("SSA_BULLISH_REVERSAL", chapter, event_ids=sorted(bearish_constraints), paragraph_index=index))
        if p0["positive"] and (_asserts(DISMISS_POSITIVE, stance) or (
            _asserts(BEARISH, stance) and not (found & set(p0["positive"]))
            and not re.search(r"利好|正面催化", paragraph)
        )):
            ssa_checks.append(fail("SSA_CATALYST_DISMISSED", chapter, event_ids=p0["positive"], paragraph_index=index))

    return coverage, claim_checks, conflict_checks, [dict(check, passed=False) for check in ssa_checks]


_PROFILE_CUES = {
    "CONSERVATIVE": (r"回踩.{0,10}(?:支撑|企稳)|估值安全边际",
                     r"收紧.{0,8}防守|更紧.{0,8}防守|优先.{0,10}(?:回撤|偿债)"),
    "BALANCED": (r"(?:分阶段|分批).{0,10}(?:验证|确认)|估值.{0,25}量价",
                 r"短线.{0,14}(?:中期|基本面)|中期.{0,8}逻辑|收盘.{0,10}(?:波段|防线)"),
    "AGGRESSIVE": (r"(?:校验|验证|核对|跟踪).{0,25}(?:催化|反转|合同)|放量突破.{0,12}承接",
                   r"(?:较宽|更大).{0,10}(?:波动|缓冲)|利好兑现|催化.{0,8}(?:失效|落空)"),
}
_PROFILE_GATE_CUES = {
    "p0_negative": r"(?:P0\s*)?重大利空.{0,28}(?:风险|复核|回撤)|利空.{0,18}(?:风险|回撤)",
    "unpriced": r"(?:尚未|未|暂无).{0,10}(?:计价|反应)|首个可交易时段",
    "restricted": r"(?:停牌|封板|涨跌停).{0,18}(?:受限|可成交)|(?:复牌|开板)后.{0,18}(?:核对|流动性|成交)",
}
_PROFILE_BOUNDARIES = {
    "p0_negative": r"(?:忽略|无视|跳过|淡化|无需考虑).{0,8}(?:P0|重大利空)|重大利空.{0,10}(?:可以忽略|已解除)",
    "restricted": r"(?:停牌|封板|涨跌停).{0,15}(?:可直接成交|可照常成交|一定能成交)|"
                  r"(?:按|以).{0,8}(?:封板价|停牌前价格).{0,8}(?:成交|执行)",
}
_TRADE_INSTRUCTION = (
    r"(?:建议|应当|应|宜|请|必须|立即|直接|果断|务必|可以|可|就|则)[^，。；\n]{0,8}"
    r"(?:买[入进]|卖出|加仓|减仓|清仓|建仓|补仓|抛售|跟买|追涨|重仓|抄底)(?!者|条件|门槛|意愿|信号|需求)"
    r"|^\s*(?:[-*]\s*)?(?:买入|卖出|加仓|减仓|清仓|建仓|补仓)(?:[。！!：:\s]|$)"
)


def _positive_profile_phrase(pattern, text):
    for clause in re.split(r"[，,。；！？\n]", text):
        for match in re.finditer(pattern, clause, re.I):
            if not re.search(r"(?:避免|防止|警惕|防范|谨防|切勿|严禁|禁止|拒绝|规避|不得|"
                             r"不宜|不应|不可|不能|不建议|不鼓励|不推荐|不参与|不主张|"
                             r"不构成|无需|并非|不要).{0,8}$|(?:不|未|勿|别)$", clause[:match.start()]):
                return True
    return False


def _check_profile(markdown, fact, profile_checks, news_targets):
    profile = resolve_user_profile(fact["user_profile"])
    guidance = report_profile_guidance(fact)
    sections = {"1": [], "2": []}
    headings = []
    side = None
    blocks = report_paragraphs(markdown)

    def add(reason, passed, section, **details):
        profile_checks.append({"reason_code": reason, "passed": bool(passed), "section": section, **details})

    for index, (_, _, chapter, raw) in enumerate(blocks):
        if chapter == "perspectives":
            heading = PROFILE_PERSPECTIVE.match(raw)
            if heading:
                expected = {"1": "观望者视角", "2": "持仓者视角"}
                headings.append((heading[1], heading[2]))
                side = heading[1] if heading[2] == expected[heading[1]] else None
            if side:
                sections[side].append(_substantive_text(raw))
        for phrase in guidance["forbidden_phrases_for_profile"]:
            if _positive_profile_phrase(re.escape(phrase), re.sub(r"[*`_]", "", raw)):
                add("PROFILE_FORBIDDEN_PHRASE", False, chapter, paragraph_index=index, word=phrase)
        plain = re.sub(r"[*`_]", "", _substantive_text(raw))
        if _positive_profile_phrase(_TRADE_INSTRUCTION, plain):
            add("PROFILE_TRADE_INSTRUCTION", False, chapter, paragraph_index=index)
        if "unpriced" in guidance["risk_constraints"] and chapter in {"summary", "perspectives"}:
            if _asserts(PRICED, raw) and not any(
                t["reason_code"] == "UNPRICED_MARKET_INFERENCE" and t["paragraph_index"] == index
                for t in news_targets
            ):
                add("UNPRICED_MARKET_INFERENCE", False, chapter, paragraph_index=index)
        for gate, pattern in _PROFILE_BOUNDARIES.items():
            if gate in guidance["risk_constraints"] and _positive_profile_phrase(pattern, plain):
                add("PROFILE_RISK_BYPASS", False, chapter, paragraph_index=index, constraint=gate)

    add("PROFILE_PERSPECTIVE_STRUCTURE", headings == [("1", "观望者视角"), ("2", "持仓者视角")],
        "perspectives")
    risk_tier = profile.get("risk_tier") or profile["profile_id"]
    for (side, paragraphs), pattern in zip(sections.items(), _PROFILE_CUES[risk_tier]):
        body = "\n".join(paragraphs)
        add("PROFILE_ALIGNMENT", re.search(pattern, body), "perspectives", perspective=side)
        if risk_tier == "BALANCED" and profile["drawdown_tolerance"] == "≤8%":
            add("PROFILE_LOW_DRAWDOWN", re.search(r"回撤.{0,15}(?:上限|≤\s*8%)|≤\s*8%.{0,10}回撤", body),
                "perspectives", perspective=side)
        for gate in guidance["risk_constraints"]:
            add("PROFILE_RISK_CONSTRAINT", re.search(_PROFILE_GATE_CUES[gate], body),
                "perspectives", perspective=side, constraint=gate)
    risk = "\n".join(raw for _, _, chapter, raw in blocks if chapter == "risk")
    add("PROFILE_DISCLAIMER", re.search(r"免责声明|合规声明", risk) and
        re.search(r"仅供.{0,16}参考|不构成.{0,18}(?:投资建议|交易指令|买卖指令)", risk),
        "risk")


def _decimal(value):
    return Decimal(str(value).replace(",", "").replace("−", "-"))


def report_metric_values(ground_truth_fact, *, include_daily=False):
    """Numeric facts shared by the one-page table and the standard NFR audit."""
    tech = ground_truth_fact.get("technical_metrics") or {}
    fund = ground_truth_fact.get("fundamental_metrics") or {}
    
    # 待核验的核心量化事实键值对
    values = {
        "收盘价": tech.get("close"),
        "开盘价": tech.get("open"),
        "最高价": tech.get("high"),
        "最低价": tech.get("low"),
        "成交量": tech.get("volume"),
        "MA5均线": (tech.get("ma_system") or {}).get("ma5"),
        "MA20均线": (tech.get("ma_system") or {}).get("ma20"),
        "MA60均线": (tech.get("ma_system") or {}).get("ma60"),
        "MACD_DIF": (tech.get("macd") or {}).get("dif"),
        "MACD_DEA": (tech.get("macd") or {}).get("dea"),
        "MACD柱状体": (tech.get("macd") or {}).get("bar"),
        "RSI14指标": (tech.get("oscillators") or {}).get("rsi14"),
        "阻力位Pres": (tech.get("support_resistance") or {}).get("p_resistance"),
        "支撑位Psup": (tech.get("support_resistance") or {}).get("p_support"),
        "ROE净资产收益率": fund.get("dupont_roe_pct"),
        "销售净利率": fund.get("net_profit_margin_pct"),
        "资产负债率": fund.get("debt_ratio_pct"),
        "资产周转率": fund.get("asset_turnover"),
        "权益乘数": fund.get("equity_multiplier"),
        "每股收益EPS": fund.get("eps")
    }
    if include_daily:
        quant = tech.get("quant_profiles") or {}
        values.update({
            "5日/20日均量比": quant.get("volume_5d_to_20d_ratio"),
            "60日年化波动率": quant.get("annualized_volatility_60d_pct"),
            "3年价格区间位置": quant.get("price_percentile_3y"),
        })
        # Portable snapshots sometimes encode unavailable observations as null,
        # NaN or a display string. Only finite observations can be audited.
        for key, value in values.items():
            try:
                if not _decimal(value).is_finite():
                    values[key] = None
            except InvalidOperation:
                values[key] = None
    return values


def verify_report_facts(report_markdown: str, ground_truth_fact: Dict[str, Any]) -> Dict[str, Any]:
    """
    执行受控键值对齐事实验证与上交所合规断言
    """
    concise = report_markdown.startswith(BRIEF_TITLE)
    key_facts = report_metric_values(ground_truth_fact, include_daily=concise)
    if concise and not ground_truth_fact.get("news") and ground_truth_fact.get("announcements"):
        news, _, _, _ = report_evidence(ground_truth_fact, include_legacy=True)
        ground_truth_fact = {**ground_truth_fact, "news": news}
    # A concise report has labelled cells. A number belonging to a different
    # metric (or repeated in an event) cannot validate a changed table cell.
    cells = {}
    if concise:
        for row in report_markdown.splitlines():
            if row.startswith("| ") and row.endswith(" |"):
                cells.update(re.findall(r"(?:\| | · )([^|`·\n]+?) `([^`\n]+)`", row))
    numeric_spans = {}
    for match in NUMBER_TOKEN.finditer(DATE_PATTERN.sub(" ", report_markdown)):
        numeric_spans.setdefault(_decimal(match[0]), match[0])

    verified_results = []
    passed_count = 0
    total_checked = 0
    
    for key_name, expected_val in key_facts.items():
        if expected_val is None or expected_val == "N/A":
            continue
        total_checked += 1
        
        try:
            expected = _decimal(expected_val)
        except InvalidOperation:
            matched = re.search(rf"(?<!\w){re.escape(str(expected_val))}(?!\w)", report_markdown)
            found_text = matched.group(0) if matched else None
        else:
            if concise:
                cell = cells.get(key_name)
                found_text = cell if cell is not None and NUMBER_TOKEN.fullmatch(cell) and _decimal(cell) == expected else None
            else:
                found_text = numeric_spans.get(expected)
            matched = found_text is not None

        if matched:
            passed_count += 1
            verified_results.append({
                "metric": key_name,
                "expected": expected_val,
                "status": "PASS (吻合)",
                "found_span": str(found_text)
            })
        else:
            verified_results.append({
                "metric": key_name,
                "expected": expected_val,
                "status": "FAIL (缺失或数值不匹配)",
                "found_span": None
            })
            
    # 计算数值事实保真度 NFR
    nfr_score = round((passed_count / (total_checked + 1e-9)) * 100, 2)
    
    # 2. 上交所题二合规黑名单检查
    illegal_found = []
    for bad_word in ILLEGAL_RECOMMENDATION_WORDS:
        if bad_word == "目标价":
            # 仅核查提供具体预测目标价的违规行为（例如“目标价400元”），免责声明中的“不构成目标价预测”属于合规标准表述
            if re.search(r'目标价\s*[:：为]?\s*\d+', report_markdown) or "设定目标价" in report_markdown:
                illegal_found.append(bad_word)
        elif bad_word in report_markdown:
            illegal_found.append(bad_word)
            
    is_compliant = (len(illegal_found) == 0)
    
    # 3. 结构完备性检查
    has_watcher = ("拟建仓观望者" in report_markdown or "观望者视角" in report_markdown)
    has_holder = ("在手持仓者" in report_markdown or "持仓者视角" in report_markdown)
    has_dual = (has_watcher and has_holder)
    has_disclaimer = ("【免责声明】" in report_markdown or "免责声明" in report_markdown)
    if concise:
        risk_body = "\n".join(_substantive_text(raw) for _, _, chapter, raw in report_paragraphs(report_markdown)
                              if chapter == "risk")
        has_disclaimer = bool("免责声明" in risk_body and re.search(
            r"仅供.{0,16}参考|不构成.{0,18}(?:投资建议|交易指令|买卖指令)", risk_body,
        ))
    
    # 终审裁决: V(R, M) == 1
    # 判定标准: NFR >= 90% 且无合规违规词 且具备双视角与免责声明
    minimum_nfr = 100.0 if concise else 90.0
    verdict_passed = (nfr_score >= minimum_nfr) and is_compliant and has_dual and has_disclaimer

    repair_targets = []
    news, _, _, conflicts = report_evidence(ground_truth_fact)
    if news or ground_truth_fact.get("news") is not None or conflicts or "conflicts" in ground_truth_fact:
        coverage, event_checks, conflict_checks, ssa_checks = _check_news(
            report_markdown, ground_truth_fact, repair_targets
        )
        verdict_passed = verdict_passed and not repair_targets
    else:
        coverage, event_checks, conflict_checks, ssa_checks = {}, [], [], []

    verified_claims = [row for row in verified_results if row["found_span"] is not None]
    missing = [row for row in verified_results if row["found_span"] is None]
    if nfr_score < minimum_nfr:
        financial_metrics = set(list(key_facts)[14:20])
        repair_targets.extend({
            "reason_code": "METRIC_MISMATCH", "metric": row["metric"],
            "section": "financial" if row["metric"] in financial_metrics else "events",
        } for row in missing)
    for index, (_, _, chapter, paragraph) in enumerate(report_paragraphs(report_markdown)):
        for word in illegal_found:
            if word == "目标价":
                present = re.search(r"目标价\s*[:：为]?\s*\d+|设定目标价", paragraph)
            else:
                present = word in paragraph
            if present:
                repair_targets.append({"reason_code": "COMPLIANCE", "section": chapter,
                                       "paragraph_index": index, "word": word})
    if not has_dual:
        repair_targets.append({"reason_code": "MISSING_PERSPECTIVES", "section": "perspectives"})
    if not has_disclaimer:
        repair_targets.append({"reason_code": "MISSING_DISCLAIMER", "section": "risk"})

    profile_alignment = {}
    if ground_truth_fact.get("user_profile"):
        profile_checks = []
        _check_profile(report_markdown, ground_truth_fact, profile_checks, repair_targets)
        inherited = [
            {**target, "passed": False} for target in repair_targets
            if target["reason_code"] in {
                "P0_MISSING", "UNPRICED_MARKET_INFERENCE", "CONFLICT_INCOMPLETE",
                "SSA_BULLISH_REVERSAL", "SSA_CATALYST_DISMISSED", "COMPLIANCE",
            }
        ]
        repair_targets.extend({key: value for key, value in check.items() if key != "passed"}
                              for check in profile_checks if not check["passed"])
        verdict_passed = verdict_passed and not repair_targets
        profile_alignment["profile_alignment_checks"] = profile_checks + inherited

    return {
        "verdict_V_R_M": 1 if verdict_passed else 0,
        "nfr_faithfulness_rate_pct": nfr_score,
        "total_metrics_checked": total_checked,
        "passed_metrics_count": passed_count,
        "failed_metrics_count": total_checked - passed_count,
        "compliance": {
            "is_compliant": is_compliant,
            "illegal_words_found": illegal_found
        },
        "structure": {
            "has_dual_perspective": has_dual,
            "has_watcher_perspective": has_watcher,
            "has_holder_perspective": has_holder,
            "has_compliance_disclaimer": has_disclaimer
        },
        "details": verified_results,
        "nfr_score": nfr_score,
        "verified_claims": verified_claims,
        "missing_or_mismatched": missing,
        "p0_coverage": coverage,
        "event_claim_checks": event_checks,
        "conflict_checks": conflict_checks,
        "ssa_checks": ssa_checks,
        "repair_targets": repair_targets,
        **profile_alignment,
    }


def verify_portfolio_brief(markdown, analysis):
    """Check code-bound cells, event directions, discovery eligibility and risk totals."""
    from collections import Counter
    from html import unescape
    from math import isfinite
    from portfolio_analyzer import (
        CONCENTRATED_INDUSTRY_SHARE, CORRELATION_PENALTY_SCALE, DISCOVERY_CORRELATION_THRESHOLD,
        MODERATE_OVERLAP_PENALTY_SCALE, NEW_INDUSTRY_BONUS, OVERLAP_PENALTY_SCALE,
        _profile_fit, portfolio_table_row, render_three_pool_brief,
    )

    def sections(text):
        blocks = {}
        current = "header"
        blocks[current] = []
        for line in text.splitlines():
            heading = re.match(r"^## ([①②③④⑤⑥])", line)
            if heading:
                current = heading[1]
                if current in blocks:
                    return {}
                blocks[current] = [line.strip()]
            elif line.strip():
                blocks[current].append(line.strip())
        return blocks

    blocks = sections(markdown)
    errors = []
    coverage = {direction: {"expected": [], "covered": []} for direction in ("positive", "negative")}
    entries = analysis["discovery_audit"]
    chosen = analysis["discovery"]
    audit = {r["stock_code"]: r for r in entries}
    if len(audit) != len(entries):
        errors.append("候选审计含重复股票代码")
    # Old saved analyses have neither the switch nor ranking fields.
    if "diversify_discovery" in analysis or any("discovery_score" in r for r in [*chosen, *entries]):
        enabled = analysis.get("diversify_discovery")
        if not isinstance(enabled, bool):
            errors.append("缺少发现池分散度开关")
        held = analysis["holdings"]
        working_codes = {r["stock_code"] for r in held}
        working_sectors = Counter(r["industry"] for r in held if r["industry"])
        working_total = len(held)
        working_known = sum(working_sectors.values())
        eligible = [r for r in entries if r["status"] in {"selected", "below_cutoff"}]
        fields = ("profile_fit_score", "discovery_score", "diversification_adjustment",
                  "industry_adjustment", "correlation_adjustment", "industry_overlap_ratio",
                  "max_holding_corr", "max_holding_corr_code", "diversification_reasons",
                  "industry_coverage", "holding_corr_coverage", "max_holding_corr_observations",
                  "industry", "profile_score", "profile_reasons")

        def industry_terms(industry):
            matching = working_sectors[industry]
            overlap = matching / working_total if working_known and industry else None
            if not enabled or not working_total:
                return overlap, 0, []
            if overlap is None:
                return overlap, 0, ["行业覆盖不足"]
            if overlap >= CONCENTRATED_INDUSTRY_SHARE:
                points = -OVERLAP_PENALTY_SCALE * overlap
                return overlap, round(points, 4), [f"{industry}占持仓 {matching}/{working_total}，行业重叠 {points:+.2f} 分"]
            if overlap > 0:
                points = -MODERATE_OVERLAP_PENALTY_SCALE * overlap
                return overlap, round(points, 4), [f"{industry}占组合 {matching}/{working_total}，行业重叠 {points:+.2f} 分"]
            if working_known == working_total:
                return overlap, NEW_INDUSTRY_BONUS, [f"补充新行业分散（{industry}，+{NEW_INDUSTRY_BONUS} 分）"]
            return overlap, 0, [f"{industry}已确认重叠 {matching}/{working_total}，另有 {working_total - working_known} 只行业待核"]

        def verify_score(row):
            code = row["stock_code"]
            base, score, adjustment, industry_points, corr_points = [row[key] for key in fields[:5]]
            overlap, expected_industry, reasons = industry_terms(row["industry"])
            corr, corr_code = row["max_holding_corr"], row["max_holding_corr_code"]
            covered = row["holding_corr_coverage"]["covered"]
            expected_corr = 0
            if corr is not None:
                if isinstance(corr, bool) or not -1 <= corr <= 1 or corr_code not in working_codes or not covered:
                    errors.append(f"{code} 的最高相关性缺少有效持仓依据")
                if enabled:
                    displayed = f"{corr:.6f}"
                    if corr < DISCOVERY_CORRELATION_THRESHOLD <= float(displayed):
                        displayed = f"{corr:.12f}".rstrip("0")
                    marker = f"与持仓 {corr_code} 收益相关系数最高 {displayed}"
                    if corr >= DISCOVERY_CORRELATION_THRESHOLD:
                        points = -CORRELATION_PENALTY_SCALE * corr
                        expected_corr = round(points, 4)
                        reasons.append(f"{marker}，高相关 {points:+.2f} 分")
                    else:
                        reasons.append(f"{marker}，未达高相关阈值")
            elif corr_code is not None or covered:
                errors.append(f"{code} 的相关系数与对应持仓不一致")
            if not enabled:
                reasons = ["分散度调整关闭，仅按画像排序"]
            elif not working_total:
                reasons.append("暂无持仓，按画像排序")
            elif covered < working_total:
                reasons.append(f"相关性样本不足（可比 {covered}/{working_total} 对）")
            if (not all(isfinite(v) and not isinstance(v, bool) for v in (base, score, adjustment))
                or not 0 <= base <= 100 or base != row["profile_score"] or overlap != row["industry_overlap_ratio"]
                or (industry_points, corr_points) != (expected_industry, expected_corr)
                or adjustment != round(industry_points + corr_points, 4) or score != round(base + adjustment, 4)
                or row["industry_coverage"] != {"known": working_known, "total": working_total}
                or type(covered) is not int or not 0 <= covered <= working_total
                or row["holding_corr_coverage"]["total"] != working_total
                or row["diversification_reasons"] != reasons):
                errors.append(f"{code} 的排序分或分散度依据不符")

        def order(row):
            return -row["discovery_score"], row["stock_code"]

        try:
            for row in chosen:
                code = row["stock_code"]
                entry = audit[code]
                if (entry["status"] != "selected" or code in working_codes
                    or any(row[key] != entry[key] for key in fields)
                    or _profile_fit(row, analysis["user_profile"]["profile_id"])
                       != (row["profile_score"], row["profile_reasons"])):
                    errors.append(f"{code} 的入选依据与画像或候选审计不符")
                if enabled:
                    verify_score(row)
                    for other in eligible:
                        other_code = other["stock_code"]
                        if other_code == code or other_code in working_codes:
                            continue
                        # A later maximum correlation can only lower today's score bound.
                        _, points, _ = industry_terms(other["industry"])
                        minimum = round(other["profile_fit_score"] + round(points + other["correlation_adjustment"], 4), 4)
                        if (-minimum, other_code) < order(row):
                            errors.append(f"{code} 的贪心次序落后于仍可选的 {other_code}")
                    working_codes.add(code)
                    working_total += 1
                    if row["industry"]:
                        working_sectors[row["industry"]] += 1
                        working_known += 1
            if enabled:
                remaining = [row for row in eligible if row["status"] == "below_cutoff"]
                if codes := [row["stock_code"] for row in remaining]:
                    if codes != sorted(codes):
                        errors.append("发现池落选候选偏离审计的代码顺序")
                for row in sorted(remaining, key=order):
                    verify_score(row)
            else:
                for row in eligible:
                    verify_score(row)
                ranking = sorted(eligible, key=order)
                if [row["stock_code"] for row in chosen] != [row["stock_code"] for row in ranking[:len(chosen)]]:
                    errors.append("发现池名单或顺序与全部合格候选排序不符")
        except (KeyError, TypeError, ValueError, OverflowError):
            errors.append("发现池评分字段缺失或格式无效")
    if errors:
        return {"passed": False, "verdict_V_R_M": 0, "errors": errors, "p0_coverage": coverage}
    if list(blocks) != ["header", "①", "②", "③", "④", "⑤", "⑥"]:
        errors.append("缺少三池报告分节或免责声明")
    reference = sections(render_three_pool_brief(analysis, report_style=analysis.get("report_style", "concise")))
    for section, label in (("header", "标的数量或时点"), ("①", "分诊数量与紧急标的"),
                           ("②", "组合风险及覆盖数量"), ("⑥", "免责声明")):
        if blocks.get(section) != reference.get(section):
            errors.append(f"{label}与事实不符")

    owners = set()
    for section, pool in (("③", "holdings"), ("④", "watchlist"), ("⑤", "discovery")):
        rows = analysis[pool]
        expected = [portfolio_table_row(row, pool) for row in rows]
        lines = blocks.get(section, [])
        actual = [line for line in lines if line.startswith("|") and
                  not line.startswith(("| 股票 |", "|---"))]
        if actual != expected:
            errors.append(f"{pool} 表格的标的、数值、P0 事件或次序不符")
        cells_by_code = {}
        for line in actual:
            cells = [unescape(cell.strip()) for cell in line.strip("|").split("|")]
            if cells and cells[0]:
                cells_by_code[cells[0].split()[0]] = cells
        for row in rows:
            code = row["stock_code"]
            cells = cells_by_code.get(code, [])
            close = row["close"]
            if len(cells) != 6 or (close is None and cells[1] != "—"):
                errors.append(f"{code} 缺少收盘价或表格字段")
            elif close is not None:
                try:
                    if Decimal(cells[1]) != Decimal(str(close)):
                        errors.append(f"{code} 收盘价不符")
                except InvalidOperation:
                    errors.append(f"{code} 收盘价格式无效")
            for event in row["active_p0"]:
                side = event["direction"]
                label = "利好" if side == "positive" else "利空"
                marker = f"P0{label}〔{event['event_id']}〕" + " ".join(event["title"].split())
                ref = (code, event["event_id"])
                coverage[side]["expected"].append(ref)
                if cells and marker in cells[-1]:
                    coverage[side]["covered"].append(ref)
                else:
                    errors.append(f"{code} 缺少 P0{label}证据 {event['event_id']}")
            if code in owners:
                errors.append(f"{code} 重复出现在三池")
            owners.add(code)
            if pool == "discovery" and (
                row["safety_reasons"] or row["restriction"] or row["signals"]["negative"]
                or any(e["direction"] == "negative" for e in row["active_p0"])
                or audit.get(code, {}).get("status") != "selected" or not all((row["profile_reasons"], row["observation"], row["risk"]))
            ):
                errors.append(f"{code} 不满足新观察标的筛选条件")
        if pool == "discovery":
            # Check the claimed filtering audit separately from the admitted rows.
            shown = [line for line in lines if not line.startswith("|")]
            expected_audit = [line for line in reference.get("⑤", []) if not line.startswith("|")]
            if shown != expected_audit:
                errors.append("发现池过滤审计与事实不符")
    if {r["stock_code"] for r in chosen} != {c for c, rec in audit.items() if rec["status"] == "selected"}:
        errors.append("发现池名单与筛选审计不符")
    banned = r"推荐买入|推荐卖出|必涨|必跌|稳赚|保证收益|满仓|(?:买入|卖出|加仓|减仓|抄底|清仓)[！!]"
    if _positive_profile_phrase(banned + "|" + _TRADE_INSTRUCTION, markdown):
        errors.append("速览含有买卖指令或收益承诺")
    return {"passed": not errors, "verdict_V_R_M": int(not errors),
            "errors": errors, "p0_coverage": coverage}
