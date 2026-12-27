"""Disclosure facts available at an analysis cutoff."""

import hashlib
import re
from dataclasses import asdict, dataclass, field
from datetime import time
from decimal import Decimal

from analysis_clock import AnalysisCutoff, parse_timestamp


NUMBER = r"[+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
UNIT = r"亿元|万元|千元|元/股|元|亿股|万股|股|个百分点|[%％]"
CLAIM_PATTERN = re.compile(
    rf"(?<![\d.])(?P<low>{NUMBER})(?:\s*(?P<first>{UNIT})?\s*"
    rf"(?:至|到|~|～|—|–|-|[，,；;]\s*(?:且)?(?:不超过|不高于|至多))"
    rf"\s*(?:人民币)?\s*(?P<high>{NUMBER}))?\s*(?P<unit>{UNIT})(?![\d./])"
)
DATE_PATTERN = re.compile(r"(?<!\d)\d{4}(?:年\d{1,2}月\d{1,2}日|[-/]\d{1,2}[-/]\d{1,2})(?!\d)")
SCALE = {"亿元": ("元", 10**8), "万元": ("元", 10**4), "千元": ("元", 1000),
         "亿股": ("股", 10**8), "万股": ("股", 10**4), "％": ("%", 1)}

# The same materiality thresholds apply to mirrored buyback/increase and
# ownership-reduction signals where the announcement supplies comparable data.
MATERIAL_AMOUNT_YUAN = 100_000_000
MATERIAL_OWNERSHIP_PCT = 3
MATERIAL_EARNINGS_PCT = 50

RULES = (
    ("negative", "earnings_warning", r"首亏|预亏|预计亏损|盈转亏|转盈为亏|业绩.{0,6}(?:下修|下调|预减)|(?:净利润|业绩).{0,12}(?:下滑|下降|减少|下修|下调)"),
    ("positive", "earnings_upgrade", r"扭亏为盈|扭亏盈利|由亏转盈|业绩.{0,6}(?:上修|上调|预增)|大幅预增|(?:净利润|业绩).{0,12}(?:增长|增加|上修|上调)"),
    ("negative", "share_reduction", r"减持"),
    ("positive", "capital_return", r"回购|注销|增持|特别分红"),
    ("negative", "regulatory_risk", r"立案(?:调查|告知书)|证监会.{0,12}立案|行政处罚|关注函|警示函|问询函|(?:重大|交易所).{0,6}问询|(?:实施|叠加)?退市风险警示|(?<![A-Za-z])\*?ST(?![A-Za-z])"),
    ("negative", "debt_or_litigation", r"(?:债务|债券|本息|票据).{0,12}(?:违约|未能兑付)|(?:实质性|重大)违约|重大(?:诉讼|仲裁)"),
    ("positive", "formal_contract", r"中标|合同|订单|框架协议|合作意向"),
    ("positive", "approval_or_restructuring", r"(?:资产|债务)?重组.{0,18}(?:获批|核准|注册批复|落地|完成|生效|实施完毕)|(?:核准|完成).{0,12}(?:资产|债务)重组|重大资产重组(?:报告书|方案)|签署.{0,12}债务重组协议|(?:核心产品|新药|核心药品).{0,12}(?:获批|批准上市)"),
)
FORMAL_CONTRACT = r"中标|正式合同|签订.{0,16}合同|合同(?:已)?生效|签署.{0,16}合同"
NONBINDING_TITLE = r"合作意向|意向书|框架协议"
NONBINDING_TERMS = r"非约束性|不具[有备]约束力|尚未签[署订]正式合同|本次.{0,16}(?:是|为)框架协议"
ROUTINE_REVIEW = re.compile(
    r"(?:向特定对象发行|发行股票|发行股份购买资产|发行可转债|再融资|配股|公开增发|申请文件)"
    r".{0,28}审核问询函|审核问询函.{0,12}回复"
)
INTERNAL_VOLATILITY_REPLY = re.compile(
    r"(?:控股股东|实际控制人).{0,80}股票(?:交易)?异常波动问询函.{0,8}(?:回函|回复)"
)
REDUCTION_ENDED = re.compile(r"实施完成|实施完毕|期限届满|未实施减持|终止减持|减持.{0,10}结果公告")
FINANCING_CONTRACT = re.compile(r"最高额保证合同|借款.{0,8}合同|授信.{0,8}合同|担保.{0,8}合同")
RESTRICTED_BUYBACK = re.compile(r"限制性股票.{0,12}回购注销|回购注销.{0,12}限制性股票")
INTERMEDIARY_ATTACHMENT = re.compile(r"法律意见书|核查意见|专项说明|专项核查|独立意见|评估报告")
EARNINGS_FORECAST = {
    "earnings_warning": re.compile(r"业绩.{0,6}预减"),
    "earnings_upgrade": re.compile(r"业绩.{0,6}预增"),
}
REDUCTION_PLAN = re.compile(r"减持.{0,10}(?:预披露|计划)")
BUYBACK_PLAN = re.compile(r"(?:集中竞价|回购公司股份|回购股份).{0,12}(?:方案|预案|报告书|筹划)")
INCREASE_PLAN = re.compile(r"(?:控股股东|实际控制人|第一大股东|大股东).{0,14}(?:拟增持|增持.{0,10}(?:计划|方案))")
SPECIAL_DIVIDEND_PLAN = re.compile(r"特别分红.{0,8}(?:方案|预案)")
IMPACTS = {
    "earnings_warning": "盈利预期承压，后续核对正式财报中的亏损和下修幅度",
    "earnings_upgrade": "盈利预期可能改善，后续核对正式财报中的兑现幅度",
    "share_reduction": "关注实际减持节奏和供给压力",
    "capital_return": "关注资金实际投入、股本变化及后续执行进度",
    "regulatory_risk": "关注监管进展及对经营和交易资格的影响",
    "debt_or_litigation": "关注偿付、现金流及诉讼进展",
    "formal_contract": "关注履约、收入确认及回款",
    "approval_or_restructuring": "关注获批事项的执行进度及经营影响",
    "nonbinding_agreement": "关注后续正式签约及约束条款",
    "other": "关注后续公告",
}


@dataclass(frozen=True)
class NumericClaim:
    value: str
    unit: str
    scope: str
    excerpt: str
    upper: str | None = None
    lower_unit: str | None = None

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class NewsEvent:
    event_id: str
    title: str
    date: str
    published_at: str | None
    time_precision: str
    source: str
    url: str
    excerpt: str
    anchor_hash: str
    direction: str
    priority: str
    category: str
    keywords: tuple[str, ...] = ()
    numeric_claims: tuple[NumericClaim, ...] = ()
    impact: str = ""
    p0_directions: tuple[str, ...] = ()
    binding: bool | None = None

    def to_dict(self):
        data = asdict(self)
        data["numeric_claims"] = [claim.to_dict() for claim in self.numeric_claims]
        return data


@dataclass
class NewsSnapshot:
    stock_code: str
    cutoff: AnalysisCutoff
    events: list[NewsEvent] = field(default_factory=list)
    coverage_status: str = "UNAVAILABLE"
    missing_reasons: list[str] = field(default_factory=list)
    p0_negative_ids: list[str] = field(default_factory=list)
    p0_positive_ids: list[str] = field(default_factory=list)
    time_uncertain_audit: list[dict] = field(default_factory=list)
    announcements: list[dict] = field(default_factory=list)
    provider_meta: dict = field(default_factory=dict)

    def to_dict(self):
        data = asdict(self)
        data["cutoff"] = self.cutoff.to_dict()
        data["events"] = [event.to_dict() for event in self.events]
        return data


def _number(value):
    return Decimal(value.replace(",", "").replace("−", "-"))


def _numeric_context(left, right):
    for pattern, scope in (
        (r"占.{0,8}(?:总股本|营收)|比例", "比例"),
        (r"净利润|净利", "净利润"),
        (r"合同|中标|订单", "合同金额"),
        (r"回购", "回购"),
        (r"[增减]持", "股东持股变动"),
        (r"违约|欠付|债务", "债务"),
    ):
        if re.search(pattern, left) or re.match(pattern, right):
            return scope
    return "公告披露"


def extract_numeric_claims(text):
    claims = []
    for match in CLAIM_PATTERN.finditer(text):
        left = re.split(r"[。；;\n]", text[:match.start()])[-1][-32:]
        right = re.split(r"[。；;\n]", text[match.end():])[0][:18]
        claims.append(NumericClaim(
            match["low"], match["unit"], _numeric_context(left, right),
            left + match[0] + right, match["high"], match["first"],
        ))
    for match in DATE_PATTERN.finditer(text):
        claims.append(NumericClaim(match[0], "日期", "公告披露日期或事项期限", match[0]))
    return tuple(dict.fromkeys(claims))


def claim_identity(claim):
    """Canonical values preserve the unit family and both range endpoints."""
    if isinstance(claim, NumericClaim):
        claim = claim.to_dict()
    unit = claim["unit"]
    if unit == "日期":
        stamp, _ = parse_timestamp(re.sub(r"[年月日]", lambda m: "" if m[0] == "日" else "-", claim["value"]))
        return unit, stamp.date().isoformat(), None
    normalized, scale = SCALE.get(unit, (unit, 1))
    _, lower_scale = SCALE.get(claim.get("lower_unit") or unit, (unit, 1))
    lower_unit = SCALE.get(claim.get("lower_unit") or unit, (unit, 1))[0]
    if lower_unit != normalized:
        return unit, claim["value"], claim.get("upper")
    upper = claim.get("upper")
    return normalized, _number(claim["value"]) * lower_scale, _number(upper) * scale if upper else None


def _classification(text, claims, close_price, title, has_content):
    attachment = not has_content and INTERMEDIARY_ATTACHMENT.search(title)
    restricted_buyback = RESTRICTED_BUYBACK.search(text)
    parts = re.split(r"[。；;\n]", text)
    relevant_claims = [claim for claim in claims if claim.unit != "日期"]
    formal = bool(re.search(FORMAL_CONTRACT, text))
    nonbinding = bool(
        re.search(NONBINDING_TITLE, title)
        or re.search(NONBINDING_TERMS, text)
        or (not formal and re.search(NONBINDING_TITLE, text))
    )
    matches = []
    for direction, category, pattern in RULES:
        contexts = []
        for part in parts:
            if category == "formal_contract" and FINANCING_CONTRACT.search(part):
                continue
            if category == "regulatory_risk":
                # Keep any separate enforcement action mentioned alongside a routine reply.
                if ROUTINE_REVIEW.search(part):
                    part = re.sub(r"(?:(?:重大|交易所).{0,6})?审核问询函", "", part)
                if INTERNAL_VOLATILITY_REPLY.search(part) and "交易所" not in part:
                    part = re.sub(r"股票(?:交易)?异常波动问询函", "", part)
            found = re.search(pattern, part, re.IGNORECASE)
            if not found:
                continue
            prefix = part[max(0, found.start() - 10):found.start()]
            if re.search(r"(?:不存在|未发生|未收到|未构成|不构成|尚未|不涉及).{0,4}$", prefix):
                continue
            contexts.append((part, found[0]))
        if not contexts:
            continue
        keyword = contexts[0][1]
        if category == "formal_contract" and nonbinding:
            matches.append((direction, "nonbinding_agreement", keyword, False))
            continue
        significant = any(re.search(r"大幅|大额|大比例|重大", part) for part, _ in contexts)
        if category == "regulatory_risk" and re.search(r"撤销.{0,12}(?:风险警示|\*?ST)", title, re.IGNORECASE):
            continue
        context_pattern = {
            "earnings_warning": r"亏损|业绩|净利|同比|下修|下滑",
            "earnings_upgrade": r"扭亏|业绩|净利|同比|预增|上修",
            "share_reduction": r"减持",
            "capital_return": r"增持|回购|注销",
            "formal_contract": r"合同|中标|订单",
        }.get(category, r".")
        claimed = [claim for claim in relevant_claims if re.search(context_pattern, claim.excerpt)
                   and (category != "formal_contract" or not FINANCING_CONTRACT.search(claim.excerpt))]
        scoped = [claim_identity(claim) for claim in claimed]
        ownership = any(unit == "%" and max(abs(low), abs(high or low)) >= MATERIAL_OWNERSHIP_PCT
                        for unit, low, high in scoped)
        amount = any((unit == "元" and max(abs(low), abs(high or low)) >= MATERIAL_AMOUNT_YUAN)
                     or (unit == "股" and close_price
                         and max(abs(low), abs(high or low)) * Decimal(str(close_price)) >= MATERIAL_AMOUNT_YUAN)
                     for unit, low, high in scoped)
        earnings = any(unit == "%" and max(abs(low), abs(high or low)) >= MATERIAL_EARNINGS_PCT
                       for unit, low, high in scoped)
        if category.startswith("earnings"):
            p0 = significant or earnings or any(
                re.search(r"首亏|预亏|预计亏损|盈转亏|转盈为亏|扭亏|由亏转盈", match)
                or EARNINGS_FORECAST[category].search(part) for part, match in contexts
            )
        elif category == "share_reduction":
            ended = (("减持" in title and REDUCTION_ENDED.search(title))
                     or all(REDUCTION_ENDED.search(part) for part, _ in contexts))
            new_plan = REDUCTION_PLAN.search(title) and not re.search(r"进展|结果|完成|完毕|届满|终止", title)
            p0 = not ended and bool(significant or amount or ownership or new_plan)
        elif category == "capital_return":
            if restricted_buyback:
                # Require a separate explicit public-market cash amount or ownership percentage.
                external = [claim_identity(claim) for claim in claimed
                            if re.search(r"(?:集中竞价|公开市场|公开回购).{0,18}回购|回购.{0,12}(?:集中竞价|公开市场)", claim.excerpt)
                            and not RESTRICTED_BUYBACK.search(claim.excerpt)]
                p0 = any((unit == "元" and max(abs(low), abs(high or low)) >= MATERIAL_AMOUNT_YUAN)
                         or (unit == "%" and max(abs(low), abs(high or low)) >= MATERIAL_OWNERSHIP_PCT)
                         for unit, low, high in external)
            else:
                buyback = "回购" in title and BUYBACK_PLAN.search(title) and not re.search(
                    r"进展|前十名股东|完成|完毕|实施结果", title)
                increase = INCREASE_PLAN.search(title) and not re.search(r"进展|结果|完成|完毕", title)
                p0 = bool(significant or amount or ownership or buyback or increase or SPECIAL_DIVIDEND_PLAN.search(title))
        elif category == "formal_contract":
            p0 = any(re.search(FORMAL_CONTRACT, part) for part, _ in contexts) and (significant or amount)
        else:
            p0 = True
        matches.append((direction, category, keyword, p0 and not attachment))
    return sorted(matches, key=lambda item: not item[3])


def summarize_announcement(raw, close_price=None):
    """Classify an announcement independently of its availability at a cutoff."""
    title = str(raw.get("title") or "").strip()
    content = str(raw.get("content") or raw.get("excerpt") or "").strip()
    original = "\n".join(filter(None, (title, content)))
    claims = extract_numeric_claims(original)
    matches = _classification(original, claims, close_price, title, bool(content))
    direction, category = matches[0][:2] if matches else ("neutral", "other")
    p0_directions = tuple(dict.fromkeys(item[0] for item in matches if item[3]))
    return {
        "title": title,
        "date": raw.get("date"),
        "published_at": raw.get("published_at"),
        "time_precision": raw.get("time_precision"),
        "source": raw.get("source"),
        "url": raw.get("url"),
        "direction": direction,
        "category": category,
        "priority": "P0" if p0_directions else "NORMAL",
        "binding": False if category == "nonbinding_agreement" else
        True if category == "formal_contract" and re.search(FORMAL_CONTRACT, original) else None,
        "p0_directions": p0_directions,
        "keywords": tuple(dict.fromkeys(item[2] for item in matches)),
        "numeric_claims": claims,
        "impact": "；".join(dict.fromkeys(IMPACTS[item[1]] for item in matches)) or IMPACTS["other"],
    }


def build_news_snapshot(stock_code, cutoff, raw_announcements=None, provider_meta=None, close_price=None):
    meta = dict(provider_meta or {})
    snapshot = NewsSnapshot(str(stock_code), cutoff, provider_meta=meta)
    provider_status = str(meta.get("coverage_status") or meta.get("status") or "").upper()
    snapshot.missing_reasons = list(meta.get("missing_reasons") or [])
    if raw_announcements is None:
        snapshot.missing_reasons = snapshot.missing_reasons or ["ANNOUNCEMENT_SOURCE_UNAVAILABLE"]
        return snapshot

    candidates = {}
    for raw in raw_announcements:
        title = str(raw.get("title") or "").strip()
        content = str(raw.get("content") or raw.get("excerpt") or "").strip()
        timestamp = raw.get("published_at") or raw.get("datetime") or raw.get("pub_time") or raw.get("date")
        try:
            stamp, precision = parse_timestamp(timestamp, cutoff.timezone)
        except ValueError:
            stamp, precision = None, "UNKNOWN"
        precision = str(raw.get("time_precision") or precision).upper()
        if stamp and stamp > cutoff.as_of:
            continue
        known_before = raw.get("available_at") or meta.get("available_at")
        try:
            seen_at, seen_precision = parse_timestamp(known_before, cutoff.timezone)
        except ValueError:
            seen_at, seen_precision = None, "UNKNOWN"
        if seen_at and seen_at > cutoff.as_of:
            continue
        if not stamp or precision not in {"EXACT", "DAY_ONLY"} or (
            precision == "DAY_ONLY" and stamp.date() == cutoff.as_of.date() and cutoff.as_of.time() < time.max
            and not (seen_at and seen_precision == "EXACT" and seen_at <= cutoff.as_of)
        ):
            snapshot.time_uncertain_audit.append({"title": title, "published_at": str(timestamp or ""),
                                                    "time_precision": precision})
            continue
        if not title:
            if "ANNOUNCEMENT_TITLE_MISSING" not in snapshot.missing_reasons:
                snapshot.missing_reasons.append("ANNOUNCEMENT_TITLE_MISSING")
            continue
        original = "\n".join(filter(None, (title, content)))
        anchor = hashlib.sha256(original.encode()).hexdigest()[:12]
        source = raw.get("source") or "公告来源未注明"
        day = stamp.date().isoformat()
        published = day if precision == "DAY_ONLY" else stamp.isoformat()
        event_id = str(raw.get("event_id") or raw.get("id") or hashlib.sha256(
            f"{stock_code}|{day}|{title}".encode()).hexdigest()[:12])
        summary = summarize_announcement(raw, close_price)
        category = summary["category"]
        event = NewsEvent(
            event_id, title, day, published, precision, source, raw.get("url") or "",
            content[:240] or title, anchor, summary["direction"], summary["priority"], category,
            summary["keywords"], summary["numeric_claims"], summary["impact"], summary["p0_directions"],
            summary["binding"],
        )
        previous = candidates.get(event_id)
        quality = (len(event.p0_directions), precision == "EXACT", len(content))
        if previous is None or quality > previous[0]:
            candidates[event_id] = (quality, event, {**raw, "title": title, "content": content, "date": day,
                                                     "published_at": published, "time_precision": precision,
                                                     "source": source, "url": event.url})
    ordinary = 0
    max_items = meta.get("max_items", 4)
    for _, event, projection in sorted(candidates.values(), key=lambda item: item[1].published_at, reverse=True):
        if event.priority != "P0":
            if max_items is not None and ordinary >= max_items:
                continue
            ordinary += 1
        snapshot.events.append(event)
        snapshot.announcements.append(projection)
        if "negative" in event.p0_directions:
            snapshot.p0_negative_ids.append(event.event_id)
        if "positive" in event.p0_directions:
            snapshot.p0_positive_ids.append(event.event_id)
    if snapshot.time_uncertain_audit:
        snapshot.missing_reasons.append("PUBLICATION_TIME_UNCERTAIN")
    if provider_status == "UNAVAILABLE" and not candidates:
        snapshot.coverage_status = "UNAVAILABLE"
        snapshot.missing_reasons = snapshot.missing_reasons or ["ANNOUNCEMENT_SOURCE_UNAVAILABLE"]
    elif provider_status in {"PARTIAL", "UNAVAILABLE"} or snapshot.missing_reasons:
        snapshot.coverage_status = "PARTIAL"
        snapshot.missing_reasons = snapshot.missing_reasons or ["ANNOUNCEMENT_COVERAGE_INCOMPLETE"]
    else:
        snapshot.coverage_status = "COMPLETE" if candidates else "EMPTY"
    return snapshot
