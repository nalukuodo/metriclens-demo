"""Investor personalities, questionnaire scoring, and report guidance."""

from dataclasses import dataclass, replace


_DIMENSIONS = ("risk", "evidence", "tempo", "contrarian")
_DISTANCE_WEIGHTS = (1.6, 1.0, 1.0, 1.0)
Vector = tuple[float, float, float, float]


@dataclass(frozen=True)
class UserProfile:
    profile_id: str
    name: str
    risk_tier: str
    drawdown_tolerance: str
    tagline: str
    behavioral_blindspot: str
    centroid: Vector
    watcher_style: str
    holder_style: str
    conflict_bias: str
    behavior_vector: Vector | None = None
    risk_score: int | None = None
    secondary_profile_id: str | None = None
    secondary_profile_name: str | None = None
    override_reason: str | None = None
    score: int | None = None  # Legacy five-question records.

    @property
    def dimensions(self):
        return dict(zip(_DIMENSIONS, self.behavior_vector)) if self.behavior_vector is not None else {}

    def to_dict(self):
        return {
            "profile_id": self.profile_id,
            "name": self.name,
            "risk_tier": self.risk_tier,
            "drawdown_tolerance": self.drawdown_tolerance,
            "tagline": self.tagline,
            "behavioral_blindspot": self.behavioral_blindspot,
            "dimensions": self.dimensions,
            "risk_score": self.risk_score,
            "secondary_profile": {
                "profile_id": self.secondary_profile_id, "name": self.secondary_profile_name,
            } if self.secondary_profile_id else None,
            "override_reason": self.override_reason,
            "score": self.score,
        }


PRESET_PROFILES = {
    profile.profile_id: profile for profile in (
        UserProfile(
            "CAPITAL_GUARDIAN", "本金守望者", "CONSERVATIVE", "≤8%",
            "现金流和估值安全边际都过关，才考虑承担波动。",
            "踏空焦虑可能让你仓促进场，恐慌也可能让你在现金流和偿债能力尚未走坏时过早离场。",
            (-0.58, -0.34, -0.36, -0.25),
            "先核对经营现金流、短债覆盖率和估值安全边际，再等回踩支撑企稳。",
            "以更紧的防守线复核回撤，收盘失守时优先检查现金流和偿债风险。",
            "技讯冲突时先排查现金流和偿债风险。短线反弹只作为价格观察。",
        ),
        UserProfile(
            "DIVIDEND_ANCHOR", "红利长跑者", "CONSERVATIVE", "≤8%",
            "偏爱低波动龙头，靠可持续的分红和长期复利积累收益。",
            "盯着股息率容易漏掉盈利和现金流缓慢恶化，也可能错过长期阴跌中的支撑破位。",
            (-0.43, -0.55, -0.48, -0.09),
            "先看多年分红记录和自由现金流对分红的覆盖，再等回踩企稳，避免把跌出来的高股息当作安全垫。",
            "用季度经营现金流和分红覆盖率检查长持条件。持续破位时优先复核回撤，留意分红能力是否同步下滑。",
            "技讯冲突时先检查公告会不会改变分红覆盖率。短线放量只作为观察信号。",
        ),
        UserProfile(
            "VALUE_PATIENCE", "价值潜伏者", "BALANCED", "10%–15%",
            "用 ROE 和估值分位找低估，愿意等价格回归。",
            "盈利预测持续下修时，估值分位再低也可能是价值陷阱。",
            (-0.09, -0.48, -0.30, 0.24),
            "分阶段验证 ROE、估值分位和盈利下修幅度。盈利预测止跌后，再观察折价是否收窄。",
            "用季报里的 ROE 和利润率复核中期逻辑。连续下修时重算估值锚，观察关键支撑失守是否伴随盈利恶化。",
            "技讯冲突时先重算盈利假设。下跌中出现的低估要等业绩下修趋缓才有验证基础。",
        ),
        UserProfile(
            "BALANCED_ALLOCATOR", "均衡稳健派", "BALANCED", "10%–15%",
            "同时看盈利和量价，分批验证两类信号。",
            "遇到强烈技讯冲突时，容易反复观望，迟迟定不下复核条件。",
            (-0.06, -0.11, 0.02, 0.05),
            "先对照估值与盈利预期，再分批验证收盘突破和回踩承接。",
            "用支撑位和成交量识别短线波动，用财报检验中期逻辑。任一条件失效时复核风险敞口。",
            "技讯冲突时分别记录盈利与量价的复核条件，在下一次财报或关键位收盘后重评。",
        ),
        UserProfile(
            "DISCIPLINED_SWING", "纪律波段手", "BALANCED", "10%–15%",
            "盯支撑、阻力和量能，用收盘确认做几周到数月的波段。",
            "技术位尚未失守时，容易漏看已改变基本面假设的突发公告。",
            (0.04, 0.25, 0.17, -0.26),
            "分阶段验证支撑回踩和放量收盘，量能未跟上时继续观察阻力位。",
            "按收盘价复核波段防线。若关键位失守或反弹缩量，调低短线判断权重，同时复核基本面公告。",
            "技讯冲突时先读正式公告，再决定原来的支撑位是否仍可用作波段参考。",
        ),
        UserProfile(
            "CONTRARIAN_HUNTER", "逆向掘金者", "BALANCED", "15%–20%",
            "在恐慌或利空落地后找错杀，等证据确认抛压减弱。",
            "容易接飞刀，尤其容易把 P0 重大利空后的缩量反抽当成见底。",
            (0.21, -0.06, -0.06, 0.48),
            "分阶段验证公告风险是否收敛、低点是否停止下移，以及反弹成交量能否持续回升。",
            "若反弹缩量或再次跌破前低，复核错杀假设。利空扩散到盈利或现金流时重估中期逻辑。",
            "技讯冲突时先区分情绪抛售和基本面损伤，P0 重大利空未澄清前仅观察抛压变化。",
        ),
        UserProfile(
            "GROWTH_SCOUT", "成长景气派", "BALANCED", "15%–20%",
            "跟踪赛道景气和利润加速，愿意承受成长过程中的波动。",
            "容易在高估值区追高，漏掉高位放量滞涨给出的预警。",
            (0.23, -0.32, -0.1, -0.11),
            "分阶段验证收入增速、订单转化和利润率，再对照估值与放量收盘，区分业务加速与题材升温。",
            "按财报周期跟踪订单兑现和利润增速。若高位放量滞涨且增长放慢，优先复核中期逻辑。",
            "技讯冲突时先核对行业景气能否转化为公司的订单和利润，关注估值是否已经反映加速预期。",
        ),
        UserProfile(
            "CATALYST_TRACKER", "事件催化猎手", "AGGRESSIVE", "≥20%",
            "追踪业绩超预期、正式大合同和回购重组的兑现路径。",
            "容易漏看公告前的涨幅，低估利好兑现的风险，尤其是盘后利好次日高开又回落时。",
            (0.59, 0.43, 0.51, 0.12),
            "验证催化公告的正式条款、履约节点和收入贡献，再看首个交易时段的高开承接。",
            "盯履约或回购进度以及事件后的成交量。若利好兑现后放量回落或催化落空，复核事件假设。",
            "技讯冲突时先检查公告是否已在前期涨幅里反映，再用首个可交易时段的收盘验证承接。",
        ),
        UserProfile(
            "TREND_SURFER", "趋势动量派", "AGGRESSIVE", "≥20%",
            "顺着多头排列和放量突破走，重点看强势能否延续。",
            "高位量价顶背离和冲高回落容易制造假突破。",
            (0.50, 0.45, 0.34, -0.17),
            "跟踪放量突破与强势承接，观察收盘能否站稳阻力位并得到板块走势确认。",
            "跟踪均线坡度和回踩量能。若放量跌回突破位下方，复核趋势是否失效以及利好兑现风险。",
            "技讯冲突时以收盘是否站稳突破位和量能能否延续为验证条件，同时检查有无重大利空。",
        ),
        UserProfile(
            "ALPHA_GAMBLER", "高波弹性博弈者", "AGGRESSIVE", "≥20%",
            "接受短中线高波动，关注价格拐点和反转弹性。",
            "反转预期容易放大自信，让你低估 P0 重大利空，以及 T+1 和封板对可成交性的影响。",
            (0.65, 0.35, 0.42, 0.48),
            "先验证反转驱动，再跟踪放量突破与强势承接。观察前低能否守住，并复核日内回落和流动性。",
            "持仓假设有效时可评估较宽的波动缓冲。前低失守或反转催化落空时复核风险敞口和次日可成交性。",
            "技讯冲突时用新低和放量承接检验反转。若有 P0 重大利空，先等风险进展和实际流动性得到验证。",
        ),
    )
}

ASSESSMENT_QUESTIONS = [
    {
        "id": question_id,
        "question": question,
        "options": [
            {"key": key, "label": label, "weights": weights}
            for key, (label, weights) in zip("ABC", options)
        ],
    }
    for question_id, question, options in (
        ("travel_detour", "旅行当天原定路线下雨，附近有一条攻略很少的小众路线。你会怎么选？", (
            ("先查路况和最近的评价，再决定要不要改道。", (-0.1, -0.4, -0.2, 0.1)),
            ("直接走小众路线，到了再看，有意外也算旅行的一部分。", (0.9, 0.5, 0.7, 0.8)),
            ("按熟悉的原路线走，留出时间应对下雨。", (-0.8, -0.4, -0.5, -0.55)),
        )),
        ("certainty_game", "有一次领奖金的机会。你更愿意选哪种领法？", (
            ("抛一次硬币。猜中拿 2500 元，猜错拿 0 元。", (1.0, 0.0, 0.1, 0.0)),
            ("直接领 1000 元。", (-1.0, 0.0, 0.0, 0.0)),
            ("分成 5 次小额抛硬币，每次猜中拿 500 元。", (0.15, 0.0, -0.3, 0.0)),
        )),
        ("discount_product", "一件想买很久的商品突然降价三成，评论好坏各半。你会怎么做？", (
            ("马上查参数和官方说明，确认没有硬伤就下单。", (0.15, -0.9, 0.35, 0.4)),
            ("等这波争论过去，看看后续口碑再决定。", (-0.65, -0.3, -0.8, -0.6)),
            ("趁大家还在犹豫先拿下，愿意为这个价格承担踩坑的可能。", (0.75, 0.35, 0.65, 0.9)),
        )),
        ("weekend_research", "周末只剩半小时研究一只股票。你会先打开哪一页？", (
            ("近几年的盈利、分红和经营现金流。", (-0.25, -1.0, -0.8, 0.0)),
            ("最新公告、订单和政策变化。", (0.35, 0.7, 0.85, 0.1)),
            ("K 线、均线、支撑阻力和成交量。", (0.1, 0.95, 0.65, -0.15)),
        )),
        ("restaurant_choice", "街上两家店，一家排长龙，另一家是熟客推荐的小店，门口很冷清。你选哪家？", (
            ("选冷清的小店，省下排队的工夫，也想看看熟客为什么推荐。", (0.1, -0.25, 0.0, 1.0)),
            ("去排队的店。人气这么高，值得试一回。", (0.05, 0.55, 0.0, -1.0)),
            ("先比较菜单、评分和价格，再决定去哪家。", (-0.15, -0.5, -0.1, 0.0)),
        )),
        ("drawdown_feeling", "发现仓位最重的一只股票收盘浮亏约 8%。那天晚上，你更可能怎么想？", (
            ("心情平静，高弹性股票上下波动 20% 也正常，还会看看是不是错杀。", (1.0, 0.15, 0.0, 0.8)),
            ("有点难受。如果公司基本面没有硬伤，10%–15% 的波动可以再观察。", (0.15, -0.5, -0.15, 0.1)),
            ("心里很不踏实，会反复想要不要先减些仓位，留住本金。", (-1.0, 0.0, 0.15, -0.5)),
        )),
        ("overnight_catalyst", "盘后出了重磅利好，第二天股价高开 5%。你会先做什么？", (
            ("看开盘量能和板块表现，若一起走强就马上跟踪能否延续。", (0.65, 0.95, 0.95, -0.9)),
            ("先算这笔业务占营收多少，再评估高开是否已反映利好。", (-0.1, -0.85, -0.1, 0.1)),
            ("先放进观察池，等分歧回调，再看关键位能不能守住。", (-0.45, 0.35, -0.35, 0.5)),
        )),
        ("idle_money_3y", "有一笔三年内用不到的钱。哪种管法让你最自在？", (
            ("频繁跟踪市场主线和突发事件，寻找高弹性机会。", (0.85, 0.8, 1.0, 0.15)),
            ("选几家好公司长期持有，一个月看不了几次行情。", (-0.55, -0.8, -1.0, 0.0)),
            ("每周复盘一次，按几周到数月的波段调整。", (0.15, 0.45, 0.45, -0.3)),
        )),
    )
]

_TIER_REPRESENTATIVES = {
    "CONSERVATIVE": "CAPITAL_GUARDIAN",
    "BALANCED": "BALANCED_ALLOCATOR",
    "AGGRESSIVE": "ALPHA_GAMBLER",
}
_ALIASES = {
    **_TIER_REPRESENTATIVES,
    "保守": "CAPITAL_GUARDIAN",
    "平衡": "BALANCED_ALLOCATOR",
    "激进": "ALPHA_GAMBLER",
    "保守防守型": "CAPITAL_GUARDIAN",
    "平衡稳健型": "BALANCED_ALLOCATOR",
    "积极进取型": "ALPHA_GAMBLER",
    **{profile.name: profile.profile_id for profile in PRESET_PROFILES.values()},
}
_LOW_DRAWDOWN_REASON = "低回撤保护：约 8% 浮亏已让你明显不安，匹配已调整为{matched}（原最接近画像为{original}）。"


def _selected_option(question, answer):
    key = answer.strip().upper() if isinstance(answer, str) else None
    for option in question["options"]:
        if option["key"] == key:
            return option
    raise ValueError(f"{question['id']} 的答案须为 A、B 或 C，收到 {answer!r}")


def _rank_profiles(vector, profiles):
    def distance(profile):
        # Squared weighted Euclidean distance preserves the same ordering.
        return sum(
            weight * (value - target) ** 2
            for weight, value, target in zip(_DISTANCE_WEIGHTS, vector, profile.centroid)
        )

    return sorted(profiles, key=distance)


def assess_user_profile(answers: dict | list) -> UserProfile:
    question_ids = [question["id"] for question in ASSESSMENT_QUESTIONS]
    if isinstance(answers, dict):
        missing = [question_id for question_id in question_ids if question_id not in answers]
        if missing:
            raise ValueError("问卷缺少题目：" + "、".join(missing))
        unexpected = answers.keys() - set(question_ids)
        if unexpected:
            raise ValueError("问卷包含未知题目：" + "、".join(sorted(map(str, unexpected))))
        answers = [answers[question_id] for question_id in question_ids]
    if not isinstance(answers, list):
        raise TypeError("问卷答案须为按题目 ID 索引的字典或按题序排列的列表")
    if len(answers) != len(question_ids):
        raise ValueError(f"问卷需要 {len(question_ids)} 个答案，收到 {len(answers)} 个")

    selected = {question["id"]: _selected_option(question, answer)
                for question, answer in zip(ASSESSMENT_QUESTIONS, answers)}
    vector = tuple(sum(axis) / len(selected) for axis in zip(*(option["weights"] for option in selected.values())))
    ranked = _rank_profiles(vector, PRESET_PROFILES.values())
    original = ranked[0]
    low_drawdown = selected["drawdown_feeling"]["key"] == "C"
    if low_drawdown:
        ranked = [profile for profile in ranked if profile.risk_tier != "AGGRESSIVE"]
    matched, secondary = ranked[:2]
    override = _LOW_DRAWDOWN_REASON.format(matched=matched.name, original=original.name) if matched != original else None
    return replace(
        matched, drawdown_tolerance="≤8%" if low_drawdown else matched.drawdown_tolerance,
        behavior_vector=vector, risk_score=round((vector[0] + 1) * 50),
        secondary_profile_id=secondary.profile_id, secondary_profile_name=secondary.name,
        override_reason=override,
    )


def resolve_user_profile(user_profile=None, quiz_answers=None) -> dict | None:
    """Resolve current presets and legacy tier IDs using the same canonical metadata."""
    if quiz_answers is not None:
        return assess_user_profile(quiz_answers).to_dict()
    if user_profile is None:
        return None
    if isinstance(user_profile, UserProfile):
        user_profile = user_profile.to_dict()
    metadata = user_profile if isinstance(user_profile, dict) else {}
    selected = (metadata.get("profile_id") or metadata.get("id") or metadata.get("name") or metadata.get("risk_tier")
                if isinstance(user_profile, dict) else user_profile)
    if not isinstance(selected, str):
        raise ValueError("请指定画像英文 ID、中文名称或保守、平衡、激进")
    selected = selected.strip().upper()
    profile_id = _ALIASES.get(selected, selected)
    if profile_id not in PRESET_PROFILES:
        raise ValueError(f"未知投资者画像 {selected!r}，请使用画像英文 ID、中文名称或风险简称")
    preset = PRESET_PROFILES[profile_id]
    low_drawdown = metadata.get("drawdown_tolerance") == "≤8%"
    score = metadata.get("score")
    if score is not None and (type(score) is not int or not 5 <= score <= 15):
        raise ValueError("旧版测评得分须为 5 至 15 的整数")
    dimensions = metadata.get("dimensions") or {}
    vector = None
    if dimensions:
        if (not isinstance(dimensions, dict) or set(dimensions) != set(_DIMENSIONS)
                or any(type(value) not in (float, int) or not -1 <= value <= 1 for value in dimensions.values())):
            raise ValueError("测评维度须包含 risk、evidence、tempo 和 contrarian，得分范围为 -1 至 1")
        vector = tuple(dimensions[key] for key in _DIMENSIONS)
    override = metadata.get("override_reason") if low_drawdown else None
    if low_drawdown and preset.risk_tier == "AGGRESSIVE":
        eligible = [profile for profile in PRESET_PROFILES.values() if profile.risk_tier != "AGGRESSIVE"]
        matched = (_rank_profiles(vector, eligible)[0] if vector is not None
                   else PRESET_PROFILES[_TIER_REPRESENTATIVES["BALANCED"]])
        override = _LOW_DRAWDOWN_REASON.format(matched=matched.name, original=preset.name)
        preset = matched
    result = preset.to_dict()
    result.update(
        drawdown_tolerance="≤8%" if low_drawdown else preset.drawdown_tolerance,
        score=score, override_reason=override,
    )
    if vector is not None:
        result.update(dimensions=dict(zip(_DIMENSIONS, vector)), risk_score=round((vector[0] + 1) * 50))
        ranked = _rank_profiles(vector, (
            profile for profile in PRESET_PROFILES.values()
            if profile != preset and (not low_drawdown or profile.risk_tier != "AGGRESSIVE")
        ))
        secondary = ranked[0]
        result["secondary_profile"] = {"profile_id": secondary.profile_id, "name": secondary.name}
    return result


_DIMENSION_LABELS = (
    ("风险承受", "低", "高"),
    ("决策依据", "基本面", "量价与事件"),
    ("持有节奏", "长持", "快反应"),
    ("市场偏好", "顺势", "逆向"),
)
_TIER_LABELS = {"CONSERVATIVE": "保守", "BALANCED": "平衡", "AGGRESSIVE": "激进"}


def run_interactive_quiz(input_fn=input, output_fn=print) -> dict:
    answers = []
    for index, question in enumerate(ASSESSMENT_QUESTIONS, 1):
        output_fn(f"{index}. {question['question']}")
        for option in question["options"]:
            output_fn(f"  {option['key']}. {option['label']}")
        while True:
            answer = input_fn("请选择 A、B 或 C：")
            try:
                _selected_option(question, answer)
            except ValueError:
                output_fn("请输入 A、B 或 C。")
            else:
                answers.append(answer)
                break

    profile = assess_user_profile(answers)
    output_fn(f"\n──── 投资者画像 · {profile.name} ────")
    output_fn(profile.tagline)
    output_fn(f"{_TIER_LABELS[profile.risk_tier]} · 回撤容忍 {profile.drawdown_tolerance} · 风险得分 {profile.risk_score}/100")
    for value, (label, left, right) in zip(profile.behavior_vector, _DIMENSION_LABELS):
        position = round((value + 1) * 5)
        output_fn(f"{label}  {left} {'─' * position}●{'─' * (10 - position)} {right}  {value:+.2f}")
    output_fn(f"行为盲区：{profile.behavioral_blindspot}")
    if profile.override_reason:
        output_fn(profile.override_reason)
    return profile.to_dict()


_FORBIDDEN_PHRASES = {
    "CONSERVATIVE": ("激进博弈", "右侧追涨", "抄底博弈", "重仓抄底", "盲目追高", "激进追高"),
    "BALANCED": (),
    "AGGRESSIVE": (),
}

PROFILE_RISK_GATES = {
    "p0_negative": "P0 重大利空优先纳入风险判断，缩量反弹或同期利好不足以确认风险解除。",
    "unpriced": "盘后或其他尚未计价的冲击，需等待首个可交易时段的收盘和量能，公告前行情无法验证事件反应。",
    "restricted": "涨跌停封板或停牌期间，可成交性受限。复牌或开板后仍需核对流动性和实际可成交性。",
}


def format_profile_guidance(profile_dict, conflicts=None, *, p0_negative=False, unpriced=False,
                            restricted=False) -> dict:
    profile = resolve_user_profile(profile_dict)
    if profile is None:
        return {}
    preset = PRESET_PROFILES[profile["profile_id"]]
    risk_tier = profile.get("risk_tier") or preset.risk_tier
    watcher, holder = preset.watcher_style, preset.holder_style
    summary = f"{profile['name']}（回撤容忍 {profile['drawdown_tolerance']}）"
    if profile["risk_score"] is not None:
        summary += f"。风险得分 {profile['risk_score']}/100"
    elif profile["score"] is not None:
        summary += f"。测评得分 {profile['score']}/15"
    if profile["override_reason"]:
        summary += "。" + profile["override_reason"]
    if risk_tier == "BALANCED" and profile["drawdown_tolerance"] == "≤8%":
        watcher += "等回踩与量价得到验证，优先排除超出回撤上限的情景。"
        holder += "按测评的较低回撤上限收紧防守线，支撑位仍有效时也要复核回撤风险。"

    kinds = set()
    for conflict in conflicts or ():
        item = conflict.to_dict() if hasattr(conflict, "to_dict") else conflict
        kind, state = item.get("kind", ""), item.get("clock_state")
        kinds.add(kind)
        p0_negative |= kind.startswith("P0_NEGATIVE_")
        unpriced |= kind == "UNPRICED_POST_CLOSE_SHOCK" or state in {
            "POST_CLOSE_UNPRICED", "NO_POST_SESSION", "AWAITING_REACTION",
        }
        restricted |= kind == "TRADING_RESTRICTED_EVENT" or state == "TRADING_RESTRICTED"
    if kinds & {"P0_POSITIVE_TECH_WEAKNESS", "P0_POSITIVE_LOW_VOL_PULLBACK", "POSITIVE_SELL_THE_NEWS"}:
        watcher += "利好遇到技术走弱时，观察收盘能否收复破位位置并得到量能确认。"
        holder += "利好披露后仍守不住关键支撑时，复核兑现回落和破位风险。"
    if "P0_NEGATIVE_LOW_VOL_BOUNCE" in kinds:
        watcher += "缩量反弹时，后续需同时验证利空进展与回升时的成交量。"
        holder += "缩量反弹期间仍沿用防守线，复核利空是否改变原有持仓假设。"
    gates = {
        gate: PROFILE_RISK_GATES[gate]
        for gate, active in (("p0_negative", p0_negative), ("unpriced", unpriced), ("restricted", restricted))
        if active
    }
    return {
        "profile_summary": summary,
        "risk_tier": risk_tier,
        "tagline": preset.tagline,
        "behavioral_blindspot": preset.behavioral_blindspot,
        "watcher_calibration": watcher,
        "holder_calibration": holder,
        "conflict_bias": preset.conflict_bias if kinds else "",
        "forbidden_phrases_for_profile": list(_FORBIDDEN_PHRASES[risk_tier]),
        "risk_constraints": gates,
    }
