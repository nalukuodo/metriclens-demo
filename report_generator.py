#!/usr/bin/env python3
"""
分析模式诱导与研报生成引擎 (report_generator.py)
核心功能：
1. 深度对接 ExpertRadar (src/agents/expert_radar.py)，接入通过 Wilcoxon 全样本实证审计的硬核防线、陷阱拦截与辩论线索
2. 挂载申万行业投研知识图谱 (config/industry_kb.py)，实现“31个一级基类 + 重点二级特化”的层级继承，消除外行套话
3. 结构化抽取并深度融合公告定量槽位（增持金额、回购价格上限、溢价率），严格执行【回购用途条件路由（注销增厚EPS vs 激励绑定）】
4. 支持 Qwen3.8-27B-FP8 (vLLM 本地服务) 智能合成与确定性高保真模板双引擎无缝热备
5. 严格遵循上交所（SSEINFO）课题二标准：
   - 杜邦分析与基本面事实客观对齐 (NFR 100%)
   - 明确区分【拟建仓观望者】与【在手持仓者】双视角实操指引
   - 客观中立、概率化呈现，严禁直接买卖指令词或股价预测
   - 工程后处理规范化：价格保留两位小数、成交量折算万手与成交额、Markdown 行内反引号严密闭合
"""

import os
import re
import json
from decimal import Decimal
from typing import Dict, Any, Optional
from src.agents.expert_radar import ExpertRadar
from fact_checker import (
    APPENDIX, BRIEF_TITLE, CHAPTER, PROFILE_PERSPECTIVE, UNPRICED, object_dict, report_evidence, report_paragraphs,
    report_metric_values, report_profile_guidance, verify_report_facts,
)
from news_facts import summarize_announcement
from config.industry_kb import IndustryKnowledgeRouter
from engine_metrics import fmt_price, fmt_volume_and_amount, fmt_pct, build_dynamic_quantitative_factor_card, render_tensions_summary

# 全局单例初始化行业认知路由
INDUSTRY_ROUTER = IndustryKnowledgeRouter()


def render_radar_body(radar_results: Dict[str, Any], *, profile_guidance=None) -> str:
    """把定量信号、已解除信号、观察信号和状态指标渲染为自然买方投研语言。"""
    tier1 = radar_results.get("tier1_hard_gating") or []
    traps = radar_results.get("tier3_trap_warnings") or []
    tier2 = radar_results.get("tier2_llm_hypotheses") or []
    cleared = radar_results.get("recent_cleared") or []
    near = radar_results.get("near_misses") or []
    clues = radar_results.get("factor_clues") or []
    parts = []

    if tier1:
        lines = ["#### 当前触发的量化技术信号"]
        for item in tier1:
            lines.append(
                f"- **{item.get('name')}**（触发日 `{item.get('trigger_date', '')}`）\n"
                f"  - *触发特征*：{item.get('metric_trigger')}\n"
                f"  - *历史统计支撑*：{item.get('evidence')}"
                + (f"\n  - *风控与策略含义*：{item.get('guidance')}" if not profile_guidance else "")
            )
        parts.append("\n".join(lines))

    if traps:
        lines = ["#### 高风险量价形态警示"]
        for item in traps:
            lines.append(
                f"- **{item.get('name')}**（触发日 `{item.get('trigger_date', '')}`）\n"
                f"  - *形态特征*：{item.get('metric_trigger')}\n"
                f"  - *历史回测表现*：{item.get('evidence')}\n"
                f"  - *风控提示*：{item.get('guidance')}"
            )
        parts.append("\n".join(lines))

    if cleared:
        lines = ["#### 近20日曾触发、当前已解除的边界信号"]
        for item in cleared:
            lines.append(f"- **{item.get('name')}**：{item.get('guidance')}（特征：{item.get('metric_trigger')}）")
        parts.append("\n".join(lines))

    if near:
        lines = ["#### 待确认的临界观察信号"]
        for item in near:
            lines.append(f"- **{item.get('name')}**：{item.get('hypothesis_prompt')}")
        parts.append("\n".join(lines))

    if tier2:
        lines = ["#### 财报同比与趋势线索"]
        for item in tier2:
            lines.append(f"- **{item.get('name')}**：{item.get('hypothesis_prompt')}")
        parts.append("\n".join(lines))

    missing = [item for item in clues if item.get("move_id") == "Factor_Financial_Missing"]
    state_clues = [item for item in clues if item.get("move_id") != "Factor_Financial_Missing"]
    if missing:
        lines = ["#### 财务数据覆盖说明"]
        for item in missing:
            lines.append(f"- **{item.get('name')}**：{item.get('hypothesis_prompt')}")
        parts.append("\n".join(lines))
    if state_clues:
        lines = ["#### 状态指标线索"]
        for item in state_clues:
            lines.append(f"- **{item.get('name')}**：{item.get('hypothesis_prompt')}")
        parts.append("\n".join(lines))

    body = "\n\n".join(parts).strip()
    if tier1 or traps:
        return body
    if not body:
        return "截至基准日未触发刚性技术风控阈值，整体处于常态观察区间。"
    return "截至基准日未触发刚性技术风控阈值。\n\n" + body

def _claim_text(claim):
    claim = object_dict(claim)
    value, unit = claim["value"], claim["unit"]
    if unit == "日期":
        return str(value)
    upper = claim.get("upper")
    if upper is not None:
        return f"{value}{claim.get('lower_unit') or unit}至{upper}{unit}"
    return f"{value}{unit}"


def _event_paragraph(event, directions=()):
    title = event.get("title") or event["event_id"]
    stamp = event.get("published_at") or event.get("date") or "发布时间未注明"
    source = event.get("source") or "公告来源未注明"
    url = event.get("url")
    citation = f"[{source}]({url})" if url else source
    labels = {"positive": "利好", "negative": "利空", "neutral": "中性"}
    direction = "、".join(labels.get(item, item) for item in (directions or (event.get("direction") or "neutral",)))
    sentences = [f"《{title}》于 {stamp} 披露，来源为 {citation}。"]
    excerpt = (event.get("excerpt") or "").strip()
    if excerpt and excerpt != title:
        sentences.append(f"公告称，{excerpt.rstrip('。')}。")
    claims = {}
    for claim in map(object_dict, event.get("numeric_claims") or ()):
        if claim["unit"] != "日期" or str(claim["value"]) not in str(stamp):
            claims.setdefault(claim.get("scope") or "公告事项", []).append(_claim_text(claim))
    if claims:
        summary = "，".join(f"{scope}为{'、'.join(dict.fromkeys(values))}" for scope, values in claims.items())
        sentences.append(f"公告披露的数字包括{summary}。")
    if directions or event.get("direction") not in {None, "neutral"}:
        impact = (event.get("impact") or "关注后续披露和执行进展").rstrip("。")
        sentences.append(f"这一事项涉及{direction}，{impact}。")
    return " ".join(" ".join(sentence.split()) for sentence in sentences)


def _conflict_paragraph(conflict, events, technical, *, concise=False):
    feature = conflict.get("feature_summary") or {}
    linked = [events[event_id] for event_id in conflict.get("event_ids", ()) if event_id in events]
    sources = [
        f"《{event['title']}》（{event.get('published_at') or event.get('date') or '时间未注明'}，"
        f"{event.get('source') or '公告来源未注明'}）" for event in linked
    ]
    opening = "、".join(sources) or feature.get("event_title") or "已取得的公告"
    direction = {"negative": "利空", "positive": "利好"}.get(conflict.get("direction"))
    if direction and sources:
        opening += f"提供了{direction}线索"
    else:
        opening += "需要与行情并读"
    reaction_dates = feature.get("reaction_dates") or []
    clock = conflict.get("clock_state")
    kind = conflict.get("kind")
    if kind == "UNPRICED_POST_CLOSE_SHOCK" or clock in UNPRICED:
        timing = "截至本报告，披露后尚无可观察的交易反应。此前的收盘和成交量只反映公告发布前的交易"
    elif reaction_dates:
        dates = reaction_dates[0] if len(reaction_dates) == 1 else f"{reaction_dates[0]} 至 {reaction_dates[-1]}"
        timing = f"披露后的观察窗口为 {dates}"
        observed = []
        if feature.get("reaction_return_pct") is not None:
            basis = "相对基准收益" if feature.get("return_basis") == "benchmark_relative" else "个股收益"
            observed.append(f"{basis}为 {feature['reaction_return_pct']:.2f}%")
        if feature.get("activity_ratio") is not None:
            activity = "成交额" if feature.get("activity_basis") == "amount" else "成交活跃度"
            observed.append(f"{activity}为事件前基线的 {feature['activity_ratio']:.2f} 倍")
        if observed:
            timing += "，" + "，".join(observed)
        if feature.get("includes_pre_event_trades"):
            timing += "，首根日线含披露前的交易"
    elif kind == "UNEXPLAINED_VOLUME_BREAKDOWN":
        timing = "截至基准日，公告与破位之间的时间关系仍需核对"
    else:
        reaction = feature.get("first_eligible_date")
        timing = f"披露后最早可观察的交易日为 {reaction}" if reaction else "截至报告时点，披露与可交易时段的先后仍需核对"
        if technical.get("analysis_date"):
            timing += f"，现有技术判断取自 {technical['analysis_date']} 日线"
    observation = "。".join(conflict.get("required_claims") or ())
    if not observation:
        observation = "需结合披露内容与同期量价复核技术信号"
    if conflict.get("confounded"):
        attribution = "同一窗口有多条事件重叠，需结合行业和大盘表现逐项核对"
    else:
        attribution = "公告和量价变动之间的因果关系仍需结合行业和大盘表现核验"
    checks = "、".join(dict.fromkeys([
        *(conflict.get("next_checks") or ()), *(conflict.get("invalidation_conditions") or ()),
    ])) or "下一可交易时段的收盘、量能与关键价位"
    if concise:
        titles = "、".join(sorted(f"《{event['title']}》" for event in linked)) or feature.get("event_title") or "公告覆盖"
        if kind == "UNPRICED_POST_CLOSE_SHOCK" or clock in UNPRICED:
            timing = "披露后尚无可观察的交易反应"
        if kind == "UNPRICED_POST_CLOSE_SHOCK":
            observation = ""
        overlap = "同窗多条事件重叠。" if conflict.get("confounded") else ""
        claims = "。".join(filter(None, (timing, observation.rstrip("。"))))
        return f"{titles}。{claims}。{overlap}后续核对量价及失效条件：{checks}。"
    watcher = (conflict.get("watcher_guidance") or "等待新一轮量价确认").rstrip("。")
    holder = (conflict.get("holder_guidance") or "复核防守位与持仓风险").rstrip("。")
    return (
        f"{opening}。{timing}。{observation.rstrip('。')}。{attribution}。"
        f"后续以{checks}为验证条件，条件变化时复核当前判断。"
        f"观望者可{watcher}，持仓者可{holder}。"
    )


def _evidence_paragraphs(fact, announcements=None):
    news, events, p0, conflicts = report_evidence(fact)
    if not news:
        for raw in announcements or fact.get("announcements", ()):
            event = summarize_announcement(raw, (fact.get("technical_metrics") or {}).get("close"))
            event_id = raw.get("event_id") or raw.get("id") or raw.get("title") or "公告"
            event.update(event_id=event_id, excerpt=raw.get("excerpt") or (raw.get("content") or "")[:240])
            events[event_id] = event
            for direction in event["p0_directions"]:
                p0[direction].append(event_id)

    priority_ids = set(p0["negative"]) | set(p0["positive"]) | {
        event_id for conflict in conflicts for event_id in conflict.get("event_ids", ())
    }
    if priority_ids:
        selected = [(event_id, event) for event_id, event in events.items() if event_id in priority_ids]
    else:
        selected = sorted(events.items(), key=lambda item: str(item[1].get("published_at") or
                                                              item[1].get("date") or ""), reverse=True)[:2]
    paragraphs = [
        _event_paragraph(event, tuple(direction for direction, ids in p0.items() if event_id in ids))
        for event_id, event in selected
    ]
    if news.get("coverage_status") in {"PARTIAL", "UNAVAILABLE"}:
        paragraphs.append("公告来源覆盖有限，当前只能判断已取得的披露。")
    for conflict in conflicts:
        paragraphs.append(_conflict_paragraph(conflict, events, fact["technical_metrics"]))
    return paragraphs


def _perspective_evidence(fact):
    _, events, p0, conflicts = report_evidence(fact)
    if not events:
        close = fact["technical_metrics"].get("close")
        for announcement in fact.get("announcements") or ():
            event = summarize_announcement(announcement, close)
            if not event["p0_directions"]:
                continue
            event_id = announcement.get("event_id") or event["title"]
            events[event_id] = event
            for direction in event["p0_directions"]:
                p0[direction].append(event_id)
    clauses = []
    for direction, label in (("negative", "风险"), ("positive", "催化")):
        titles = "、".join(f"《{events[event_id]['title']}》" for event_id in p0[direction] if event_id in events)
        if titles:
            clauses.append(f"{titles}涉及{label}")
    if not clauses and not conflicts:
        return "", ""
    facts = "，".join(clauses) + "。" if clauses else ""
    return (
        facts + "观望者可跟踪公告后首个可观察窗口的收盘、成交与关键位，再评估趋势。",
        facts + "持仓者可复核偿付或履约进展、持仓敞口与关键位，待新行情出现后更新判断。",
    )


def _append_to_chapter(markdown, chapter, addition):
    if not addition:
        return markdown
    blocks = report_paragraphs(markdown)
    headings = [(start, section) for start, _, section, text in blocks if CHAPTER.match(text)]
    for index, (start, section) in enumerate(headings):
        if section == chapter:
            stop = headings[index + 1][0] if index + 1 < len(headings) else len(markdown)
            appendix = APPENDIX.search(markdown, start)
            if appendix:
                stop = min(stop, appendix.start())
            tail = re.search(r"(?:\n[ \t]*---[ \t]*)?\s*$", markdown[start:stop])
            insertion = start + tail.start()
            return markdown[:insertion] + "\n\n" + addition + markdown[insertion:]
    labels = {
        "events": "## 二、 重大事件与量价反应",
        "risk": "## 五、 风险提示与合规免责声明",
    }
    appendix = APPENDIX.search(markdown)
    insertion = appendix.start() if appendix else len(markdown)
    prefix = markdown[:insertion].rstrip()
    return prefix + f"\n\n{labels.get(chapter, '')}\n\n{addition}\n\n" + markdown[insertion:]


def _apply_paragraph_patches(markdown, patches):
    blocks = report_paragraphs(markdown)
    for index, replacement in sorted(patches.items(), reverse=True):
        start, end, _, _ = blocks[index]
        markdown = markdown[:start] + replacement + markdown[end:]
    return markdown


def _chapter_text(markdown, chapter):
    blocks = report_paragraphs(markdown)
    selected = [(start, end) for start, end, section, _ in blocks if chapter == section]
    return markdown[selected[0][0]:selected[-1][1]].rstrip() if selected else ""


def _with_profile_header(markdown, guidance):
    metadata = (
        f"> **适配投资者画像**：{guidance['profile_summary']} {guidance['tagline']}\n"
        f"> **行为盲区**：{guidance['behavioral_blindspot']}"
    )
    first_line, separator, rest = markdown.partition("\n")
    summary_end = re.search(r"(?m)^##[ \t]+|^---[ \t]*$", rest)
    stop = summary_end.start() if summary_end else len(rest)
    summary = re.sub(
        r"(?m)^>[ \t]*(?:\*\*)?(?:适配投资者画像|行为盲区)[^\n]*(?:\n|$)", "", rest[:stop],
    )
    return first_line + separator + "\n\n" + metadata + "\n\n" + summary.lstrip("\n") + rest[stop:]


def _profile_perspective_text(guidance, side):
    key = "watcher_calibration" if side == "1" else "holder_calibration"
    return "\n\n".join(filter(None, (
        *guidance["risk_constraints"].values(), guidance[key], guidance["conflict_bias"],
    )))


_PROFILE_DISCLAIMER = "【免责声明】本报告依据公开披露与历史行情编制，仅供研究参考，不构成投资建议或交易指令。"


def _deterministic_repairs(markdown, fact, targets, *, concise=False):
    _, events, p0, conflicts = report_evidence(fact)
    guidance = report_profile_guidance(fact)
    groups = {}
    for target in targets:
        groups.setdefault(target["reason_code"], []).append(target)
    patches = {}
    blocks = report_paragraphs(markdown)
    for reason in ("COMPLIANCE", "EVENT_CLAIM_MISMATCH", "UNPRICED_MARKET_INFERENCE",
                   "SSA_BULLISH_REVERSAL", "SSA_CATALYST_DISMISSED", "PROFILE_FORBIDDEN_PHRASE",
                   "PROFILE_TRADE_INSTRUCTION", "PROFILE_RISK_BYPASS"):
        for target in groups.get(reason, ()):
            index = target["paragraph_index"]
            _, _, section, original = blocks[index]
            heading, _, _ = original.partition("\n")
            prefix = heading + "\n\n" if CHAPTER.match(heading) or heading.startswith("### ") else ""
            if original.startswith("# "):
                text = f"# {fact['stock_name']} ({fact['stock_code']}) 投研报告"
            elif reason.startswith("SSA_"):
                watcher, holder = _perspective_evidence(fact)
                text = holder if "持仓" in original else watcher
            elif reason == "EVENT_CLAIM_MISMATCH" and target["event_id"] in events:
                event_id = target["event_id"]
                text = _event_paragraph(events[event_id], tuple(side for side, ids in p0.items() if event_id in ids))
            elif reason == "UNPRICED_MARKET_INFERENCE":
                text = "截至报告时点，相关公告披露后尚无可观察的交易反应，后续需核对首个可交易时段的收盘和成交量。"
            else:
                text = ""
            patches[index] = prefix + text
    repaired = _apply_paragraph_patches(markdown, patches)

    replace = {target["section"] for target in groups.get("METRIC_MISMATCH", ())}
    if groups.get("MISSING_PERSPECTIVES") or groups.get("PROFILE_PERSPECTIVE_STRUCTURE"):
        replace.add("perspectives")
    if replace:
        # The existing report holds the unaffected sections and radar analysis.
        template = generate_report_markdown(
            fact, radar_results=_empty_radar(), report_style="concise" if concise else "full",
        )
        for chapter in ("financial", "events", "perspectives"):
            if chapter not in replace:
                continue
            old = _chapter_text(repaired, chapter)
            new = _chapter_text(template, chapter)
            if old:
                start = next(start for start, _, section, _ in report_paragraphs(repaired) if section == chapter)
                repaired = repaired[:start] + new + repaired[start + len(old):]
            else:
                appendix = APPENDIX.search(repaired)
                stop = appendix.start() if appendix else len(repaired)
                repaired = repaired[:stop].rstrip() + "\n\n" + new + "\n\n" + repaired[stop:]

    # Recheck after replacements because one paragraph can cover several events.
    residual = verify_report_facts(repaired, fact)["repair_targets"]
    if guidance:
        sides = {t["perspective"] for t in residual if "perspective" in t}
        chapter = _chapter_text(repaired, "perspectives")
        headings = list(PROFILE_PERSPECTIVE.finditer(chapter))
        if sides and headings:
            start = repaired.index(chapter)
            for heading in reversed(headings):
                if heading[1] in sides:
                    insertion = start + heading.end()
                    repaired = (repaired[:insertion] + "\n\n" + _profile_perspective_text(guidance, heading[1])
                                + repaired[insertion:])
        repaired = _with_profile_header(repaired, guidance)
        residual = verify_report_facts(repaired, fact)["repair_targets"]
    missing_ids = {t["event_id"] for t in residual if t["reason_code"] == "P0_MISSING"}
    missing_conflicts = {t["conflict_id"] for t in residual if t["reason_code"] == "CONFLICT_INCOMPLETE"}
    evidence = [
        _event_paragraph(event, tuple(side for side, ids in p0.items() if event_id in ids))
        for event_id, event in events.items() if event_id in missing_ids
    ] + [
        _conflict_paragraph(conflict, events, fact["technical_metrics"], concise=concise)
        for conflict in conflicts if conflict["conflict_id"] in missing_conflicts
    ]
    repaired = _append_to_chapter(repaired, "events", "\n\n".join(evidence))
    if any(t["reason_code"] in {"MISSING_DISCLAIMER", "PROFILE_DISCLAIMER"} for t in residual):
        disclaimer = _PROFILE_DISCLAIMER if guidance else "【免责声明】本报告依据公开披露与历史行情编制，仅供学术研究参考。"
        repaired = _append_to_chapter(repaired, "risk", disclaimer)
    return repaired


def repair_report_sections(report_markdown, fact_dict, verification_result, client=None, model_name=None, report_style=None):
    """Try one targeted rewrite, then apply deterministic evidence to failing text."""
    targets = verification_result.get("repair_targets") or []
    if not targets:
        return report_markdown
    if report_markdown.startswith(BRIEF_TITLE):
        # A failed labelled cell or P0 row can be restored directly from source.
        return generate_report_markdown(fact_dict, report_style="concise")
    if client is not None:
        guidance = report_profile_guidance(fact_dict)
        blocks = report_paragraphs(report_markdown)
        indexes = {t["paragraph_index"] for t in targets if "paragraph_index" in t}
        passages = {str(index): blocks[index][3] for index in sorted(indexes)}
        append_keys = set()
        for target in targets:
            if "paragraph_index" not in target:
                append_keys.add("append_" + target["section"])
        try:
            response = client.chat.completions.create(
                model=model_name or "Qwen/Qwen3.8-27B-FP8",
                messages=[
                    {"role": "system", "content": (
                        "只修订给出的段落，并按需补写缺失内容。输出一个 JSON 对象，键为段落编号或给出的 append_ 键，"
                        "值为 Markdown。每个冲突段交代公告及出处、披露与量价先后、归因、验证条件和双视角。"
                        "保留原有标题层级和准确数字，不添加附录。"
                    )},
                    {"role": "user", "content": json.dumps({
                        "targets": targets, "passages": passages, "allowed_append_keys": sorted(append_keys),
                        "evidence": _evidence_paragraphs(fact_dict),
                        "technical_metrics": fact_dict["technical_metrics"],
                        "fundamental_metrics": fact_dict["fundamental_metrics"],
                        **({"profile_guidance": guidance} if guidance else {}),
                    }, ensure_ascii=False, default=str)},
                ],
                temperature=0.1,
            )
            proposed = json.loads(response.choices[0].message.content)
            if not isinstance(proposed, dict) or not proposed.keys() <= (passages.keys() | append_keys):
                raise ValueError("局部重写返回了未请求的段落")
            if any(not isinstance(value, str) or APPENDIX.search(value) for value in proposed.values()):
                raise ValueError("局部重写返回了无效正文")
            patches = {int(key): value for key, value in proposed.items() if key in passages}
            revised = _apply_paragraph_patches(report_markdown, patches)
            for key in sorted(append_keys):
                revised = _append_to_chapter(revised, key.removeprefix("append_"), proposed.get(key, ""))
            if guidance:
                revised = _with_profile_header(revised, guidance)
            if verify_report_facts(revised, fact_dict)["verdict_V_R_M"] == 1:
                return revised
        except Exception as exc:
            print(f"[!] 局部重写未完成，使用公告与量价证据修复：{exc}")
    return _deterministic_repairs(report_markdown, fact_dict, targets, concise=report_style == "concise")


def _empty_radar():
    return {"radar_summary": {
        "final_posture": "NEUTRAL", "bearish_signals_count": 0, "bullish_signals_count": 0,
        "traps_count": 0, "dual_perspective_guidance": {
            "wait_and_see": "关注后续量价与关键价位。",
            "holding": "按既定风控条件复核持仓风险。",
        },
    }}


# Group the verifier's public metrics by their units so a row remains readable
# on a phone. Missing financials must stay missing in the daily view.
_BRIEF_METRICS = {
    "价格（元）": ("开盘价", "最高价", "最低价", "收盘价"),
    "均线（元）": ("MA5均线", "MA20均线", "MA60均线"),
    "区间（元）": ("支撑位Psup", "阻力位Pres"),
    "量与动量": ("成交量", "MACD_DIF", "MACD_DEA", "MACD柱状体", "RSI14指标"),
    "量价特征": ("5日/20日均量比", "60日年化波动率", "3年价格区间位置"),
    "财务比率（%）": ("ROE净资产收益率", "销售净利率", "资产负债率"),
    "经营效率": ("资产周转率", "权益乘数", "每股收益EPS"),
}
_BRIEF_UNITS = {"成交量": "股", "资产周转率": "次", "权益乘数": "倍", "每股收益EPS": "元/股",
                "60日年化波动率": "%", "3年价格区间位置": "%"}


def _brief_metrics(fact):
    values = report_metric_values(fact, include_daily=True)
    rows = ["| 类别 | 指标与数值 |", "| --- | --- |"]
    for group, fields in _BRIEF_METRICS.items():
        cells = []
        for name in fields:
            value = values[name]
            if value is None or value == "N/A":
                continue
            if isinstance(value, float):
                value = format(Decimal(str(value)), "f")
            cells.append(f"{name} `{value}`{_BRIEF_UNITS.get(name, '')}")
        if not cells and group == "量价特征":
            continue
        rows.append(f"| {group} | {' · '.join(cells) or '暂无数据'} |")
    return "\n".join(rows)


def _brief_event(event, directions):
    stamp = event.get("published_at") or event.get("date") or "时间未注明"
    source = event.get("source") or "来源未注明"
    if event.get("url"):
        source = f"[{source}]({event['url']})"
    figures = dict.fromkeys(
        f"{claim.get('scope') or '披露值'} {_claim_text(claim)}"
        for claim in map(object_dict, event.get("numeric_claims") or ()) if claim["unit"] != "日期"
    )
    details = "、".join(figures) or event.get("impact") or ""
    return f"- **P0 {'、'.join(directions)}** 《{event['title']}》（{stamp}，{source}）。{details.rstrip('。')}。"


def _brief_lead(choices, brief, client, model_name):
    """The model selects a verified lead; evidence, quantities and P0 rows stay verbatim."""
    if client is not None and len(choices) > 1:
        try:
            response = client.chat.completions.create(
                model=model_name, temperature=0,
                messages=[
                    {"role": "system", "content": "为个人投资者选择今日单股速览最值得先读的一条结论。"
                     "兼顾画像、双向 P0 与技讯冲突，仅返回 JSON 对象，lead 为候选结论从零开始的序号。"},
                    {"role": "user", "content": json.dumps({"候选结论": choices, "速览": brief}, ensure_ascii=False)},
                ],
            )
            output = response.choices[0].message.content.strip().split("</think>")[-1].strip()
            chosen = json.loads(output)["lead"]
            if type(chosen) is int and 0 <= chosen < len(choices):
                return choices[chosen]
        except Exception:
            # Invalid selectors and unavailable servers both use the verified lead.
            pass
    return choices[0]


def _concise_report(fact, radar, *, client=None, model_name=None):
    news, events, p0, conflicts = report_evidence(fact, include_legacy=True)
    tech = fact.get("technical_metrics") or {}
    alignment = (tech.get("ma_system") or {}).get("alignment")
    lead_choices = []
    if p0["negative"] and p0["positive"]:
        lead_choices.append("重大利好和利空并存，分别跟踪利好兑现进度和风险事项进展。")
    elif p0["negative"]:
        lead_choices.append("已有重大利空披露，优先复核风险事项进展和防守位。")
    elif p0["positive"]:
        lead_choices.append("重大利好已披露，关注执行进度及披露后的成交与收盘。")
    unpriced = any(item.get("clock_state") in UNPRICED or item.get("kind") == "UNPRICED_POST_CLOSE_SHOCK"
                   for item in conflicts)
    if unpriced:
        lead_choices.insert(0, "重大公告披露后尚无可观察的交易反应，先核对下一可交易时段的量价。")
    conflict_notes = []
    for conflict in conflicts:
        conflict_notes.append(_conflict_paragraph(conflict, events, tech, concise=True))
        lead_choices.extend(c.rstrip("。") + "。" for c in conflict.get("required_claims", ()))
    active = [item["name"] for items in ("tier3_trap_warnings", "tier1_hard_gating")
              for item in (radar or {}).get(items, ()) if item.get("name")]
    if active:
        signal = "当前触发" + "、".join(active) + "，后续复核收盘与量能。"
        lead_choices.append(signal)
        conflict_notes.append(signal)
    if alignment:
        lead_choices.append(f"当前均线形态为{alignment}，后续观察收盘与关键价位的关系。")
    if not lead_choices:
        lead_choices.append("当前可用数据未给出明确趋势，关注后续收盘与公告更新。")

    guidance = report_profile_guidance(fact)
    p0_lines = []
    for event_id, event in events.items():
        directions = [label for side, label in (("negative", "利空"), ("positive", "利好")) if event_id in p0[side]]
        if directions:
            p0_lines.append(_brief_event(event, directions))
    if not p0_lines:
        p0_lines.append("已取得公告中未识别到 P0 事项。" if news.get("coverage_status") == "COMPLETE"
                        else "暂无可核验的 P0 公告，来源覆盖有限。")
    elif news.get("coverage_status") in {"PARTIAL", "UNAVAILABLE"}:
        p0_lines.append("公告来源覆盖有限。")

    metrics = report_metric_values(fact, include_daily=True)
    resistance, support = metrics["阻力位Pres"], metrics["支撑位Psup"]
    watcher = (f"观察收盘能否站稳阻力位 {resistance} 元，并核对成交量。" if resistance is not None
               else "观察收盘能否突破近期交易区间，并核对成交量。")
    holder = (f"关注支撑位 {support} 元附近的收盘与成交，失守时复核持仓理由。" if support is not None
              else "关注收盘与支撑区的距离，失守时复核持仓理由。")
    if any(item.get("kind") == "TRADING_RESTRICTED_EVENT" for item in conflicts):
        holder += "按 T+1 核对账户可卖数量，复牌或开板后复核成交条件。"
    if guidance:
        constraints = " ".join(guidance["risk_constraints"].values())
        watcher = " ".join(filter(None, (watcher, guidance["watcher_calibration"], constraints)))
        holder = " ".join(filter(None, (holder, guidance["holder_calibration"], constraints)))
    source_day = tech.get("analysis_date")
    date_line = f"分析日 {fact['base_date']}"
    if source_day and source_day != str(fact["base_date"]):
        date_line += f" · 行情截至 {source_day}"
    sections = [
        "## 一、关键指标", _brief_metrics(fact),
        "## 二、重大公告", *p0_lines, "## 三、量价与事件反应",
        *(dict.fromkeys(conflict_notes) or [lead_choices[-1]]),
        "## 四、观察条件", "### 4.1 拟建仓观望者视角", watcher,
        "### 4.2 在手持仓者视角", holder, "## 五、风险提示", _PROFILE_DISCLAIMER,
    ]
    body = "\n\n".join(sections)
    if guidance:
        date_line += f" · {guidance['profile_summary']}\n\n行为盲区：{guidance['behavioral_blindspot']}"
        if guidance["conflict_bias"]:
            date_line += " " + guidance["conflict_bias"]
    lead = _brief_lead(list(dict.fromkeys(lead_choices)), f"{date_line}\n\n{body}", client, model_name)
    return f"{BRIEF_TITLE}{fact['stock_name']}（{fact['stock_code']}）\n\n{date_line}\n\n**核心结论** {lead}\n\n{body}"


def generate_llm_report_with_qwen(
    fact_dict: Dict[str, Any], 
    radar_results: Dict[str, Any], 
    client: Any, 
    model_name: str = "Qwen/Qwen3.8-27B-FP8",
    announcements: Optional[list] = None,
    *, report_style: str = "full",
) -> str:
    """
    调用本地 Qwen3.8-27B 大模型深度合成专业研报
    """
    if report_style == "concise":
        if announcements and not fact_dict.get("news"):
            fact_dict = {**fact_dict, "announcements": announcements}
        return _concise_report(fact_dict, radar_results, client=client, model_name=model_name)
    if report_style != "full":
        raise ValueError(f"未知研报模式 {report_style!r}")
    if fact_dict.get("user_profile") and announcements and not fact_dict.get("news"):
        fact_dict = {**fact_dict, "announcements": announcements}
    guidance = report_profile_guidance(fact_dict)
    stock_code = fact_dict["stock_code"]
    stock_name = fact_dict["stock_name"]
    base_date = fact_dict["base_date"]
    tech = fact_dict["technical_metrics"]
    fund = fact_dict["fundamental_metrics"]
    summary = radar_results["radar_summary"]
    biz = fact_dict.get("business_profile", {})

    # 1. 解析所属申万行业知识图谱 (层级继承)
    ind_str = biz.get("industry") or biz.get("sector") or ""
    ind_profile = INDUSTRY_ROUTER.resolve(ind_str)

    structured = fact_dict.get("structured_catalysts") or {}
    news, _, _, conflicts = report_evidence(fact_dict)
    catalyst_prompt_text = "\n\n".join([
        *_evidence_paragraphs(fact_dict, announcements),
        *(structured.get("catalyst_narratives") or ()),
    ]) or "当前未取得可引用的公告。"
    if news or conflicts:
        catalyst_prompt_text += "\n\n公告与冲突证据：\n" + json.dumps({
            "news": news,
            "conflicts": conflicts,
        }, ensure_ascii=False, default=str)

    radar_body = render_radar_body(radar_results, profile_guidance=guidance)
    dynamic_factor_card = fact_dict.get("formatted_display", {}).get("dynamic_factor_card") or build_dynamic_quantitative_factor_card(
        tech, fund, stock_code, ind_str
    )
    radar_summary_text = radar_body + f"\n\n{dynamic_factor_card}"

    # 4. 规范化量价展示字段
    fmt_open = fmt_price(tech.get('open'))
    fmt_close = fmt_price(tech.get('close'))
    fmt_high = fmt_price(tech.get('high'))
    fmt_low = fmt_price(tech.get('low'))
    fmt_pres = fmt_price(tech.get('support_resistance', {}).get('p_resistance'))
    fmt_psup = fmt_price(tech.get('support_resistance', {}).get('p_support'))
    vol_info = fmt_volume_and_amount(tech.get('volume', 0), tech.get('close'))

    # --------------------------------------------------------------------------
    # Prompt 架构优化 (Prefix Caching / Prompt Cache 深度优化):
    # 1. 将买方首席分析师角色设定、十一大铁律约束、四大高阶洞察方法论、
    #    买方原生思维链三问推演准则 (Thinking Protocol) 与 Markdown 骨架 Schema
    #    彻底抽取为 100% 静态 System Prompt (>1,024 tokens，完美激活商业 LLM 与本地 vLLM Prefix Cache)
    # 2. 移除任何标的级动态变量（股票代码、名称、基准日等），确保跨全市场标的系统前缀 100% 字节严格对齐
    # 3. 动态标的数据底座（财报、K线、剪刀差矩阵、雷达扫描等）严格置于 user_prompt 尾部 Payload，实现无损性能下缓存命中率飞跃
    # --------------------------------------------------------------------------
    system_prompt = (
        "你是一位顶级买方证券投资机构的资深首席分析师，专注于A股中证800成分股深度研报生成。\n"
        "你的任务是为专业机构投资者撰写客观、严谨、行文流畅、深具产业认知与定量穿透的个股深度研报。\n\n"
        "【核心规范与可读性要求】：\n"
        "1. 【严禁构思草稿与内部工程黑话】：你必须直接以买方首席分析师的成文口吻输出最终研报 Markdown 全文，第一行即为主标题。严禁在正文中直接打印内部工程或方法论标签（严禁出现“无幻觉真实底座”、“M(s,t)”、“给定事实字典”、“给定底座”、“真见顶”、“NEUTRAL”、“表象掩盖穿透”、“跨科目背离张力”、“非显见反向重构”、“二阶机制”、“三问推演”、“专家规则雷达”、“Move_”等工程化字眼），所有深度推演逻辑必须化为自然流畅的买方投研散文；\n"
        "2. 【事实无幻觉】：所有财务数据（收入、利润、EPS、杜邦三因子、净现比）与技术指标必须与给定事实字典严格一致，严禁捏造或模糊篡改；\n"
        "3. 【行业认知与杜邦规律】：必须遵循所给出的申万行业投研知识指引，在分析总资产周转率与现金流净现比时准确归因行业特征（如白酒基酒陈化与合同负债蓄水池，银行看净息差与资产质量），严禁出现外行套话黑名单中的词汇；\n"
        "4. 【估值锚与重大事件逐条落地】：必须在第一章或第二章结合收盘价与每股收益（EPS）估算静态/年化市盈率（PE）等基础估值锚；并在第二章正文中**逐条深入解读**给定的基准日前重大公告与核心新闻，将其分别联系到基本面预期、资金配置风格或行业情绪变化，不得只在末尾附录罗列；若涉及增持/回购，严格区分注销增厚EPS与股权激励利益绑定；\n"
        "5. 【多因子与风控指标完整】：第三部分必须完整呈现指标摘要与技术信号评估，严禁出现空列表、[] 或内部变量名；价格历史分位只描述自身高低区间位置，不得写成估值倍数；\n"
        "6. 【技术防守逻辑一致性】：线下破位时均线为上方阻力，防守底线必须锚定中期自适应防守位；\n"
        "7. 【双视角完备性】：独立设立【4.1 拟建仓观望者视角】与【4.2 在手持仓者视角】，分别给出左侧/右侧入场门槛与严格的风控防线，4.2 节代码反引号必须严密闭合；\n"
        "8. 【产业真实风险】：第五部分风险提示必须结合该行业真实产业变量，彻底消灭模板套话；\n"
        "9. 【合规中立】：严禁出现非法买卖指令词（如“买入评级”、“强烈推荐”、“目标价”、“稳赚”、“包赚不赔”等），采用中立客观的情景假设；\n"
        "10. 【正文起点】：直接从 '# 【MetricLens 深度智能诊断】[标的名称] ([标的代码]) 投研报告' 开始输出，第一行即是标题，严禁任何前置客套或说明。\n"
        "11. 【用词规范】：谨慎使用「量化」，算出的数字称为指标或财务/技术数据。\n\n"
        "【内部静默思考准则（仅在内部思考中执行，勿直接输出标签名）】：\n"
        "- 分析财务指标时，穿透表象剥离行业周期噪音（如重资产折旧、银行高杠杆稳态、白酒陈化沉淀），并将利润表、资产负债表与现金流量表交叉对验，推演后续2~3个季度的经营与估值传导链条；\n"
        "- 分析量价形态时，结合均线拓扑、MACD/RSI 与筹码位置，审慎区分真实放量反转与存量脉冲反抽。\n\n"
        "【研报五大标准章节撰写指引】：\n"
        "- 第一章【核心财务底色与杜邦拆解】：系统拆解杜邦三因子（权益乘数由 1/(1-资产负债率) 推导），交叉验证净利润与现金流净现比及跨科目剪刀差，结合行业特征解读资产周转率，并给出基于收盘价与 EPS 的估值（PE）水平简析。\n"
        "- 第二章【业务格局、重大事件催化与关键量价博弈】：立足法定主营业务与产业竞争格局，**逐条剖析**近期全部历史公告/新闻对估值预期与市场情绪的具体影响；结合成交量能、均线排列、MACD 与 RSI 研判当前量价博弈格局。\n"
        "全部重大利空和重大利好均须在第二章正文逐项交代标题、披露时间、来源和核心事实，准确引用公告数字。回购与其他公告分别讨论。"
        "每条必解冲突写成一个自然段，依次交代事件事实与出处、披露与量价反应的先后及观察窗口、可能的归因、确认或失效条件，以及观望者与持仓者各自的应对。"
        "正文使用自然语言，避免规则编号。盘后或停牌后无可观察行情时，明确反应待验证，标题、摘要和双视角都保留这一约束。\n"
        "- 第三章【多因子风控与技术信号评估】：将系统监测到的多因子指标摘要与技术风控信号转化为平实清晰的买方风控评估语言，说明各信号背后的量价触发依据与交易含义，并注意与前文保持严格一致、避免机械重复。\n"
        "- 第四章【投资决策双视角情景指引】：分设 4.1 拟建仓观望者视角（左侧回踩企稳条件与右侧放量突破门槛）与 4.2 在手持仓者视角（短线利润保护阈值与中期防守底线），明确点位击穿后的连锁应对逻辑。\n"
        "- 第五章【潜在风险提示与合规免责声明】：紧密围绕该细分行业真实产业链痛点，推演风险传导路径与潜在估值/盈利冲击，文末附带机构免责声明。\n\n"
        "【研报 Markdown 标准章节骨架规范】：\n"
        "# 【MetricLens 深度智能诊断】[标的名称] ([标的代码]) 投研报告\n\n"
        "> **研究机构**：MetricLens 智能投研系统 | **标的证券**：[标的名称] (`[标的代码]`) | **基准分析日**：`[基准分析日]` | **所属细分行业**：[所属细分行业]\n\n"
        "## 一、 核心财务底色与杜邦拆解\n"
        "## 二、 业务格局、重大事件催化与关键量价博弈\n"
        "## 三、 多因子风控与技术信号评估\n"
        "## 四、 投资决策双视角情景指引\n"
        "### 4.1 拟建仓观望者视角\n"
        "### 4.2 在手持仓者视角\n"
        "## 五、 潜在风险提示与合规免责声明\n"
    )

    tensions_text = fact_dict.get("formatted_display", {}).get("tensions_summary")
    if not tensions_text and "quantitative_tensions" in fact_dict:
        tensions_text = render_tensions_summary(fact_dict["quantitative_tensions"])
    elif not tensions_text:
        tensions_text = "- 跨科目财报剪刀差: 报告期内主要科目同比扩张平稳，未见极端跨表剪刀差背离。\n- 量价背离与动量张力: 常态量价运行。"

    user_prompt = f"""
请基于以下 100% 真实的股票底座事实字典、重大信披公告、申万行业投研图谱与专家规则雷达检测结果，严格按照系统指令中的 Markdown 章节骨架直接撰写该标的的深度投研诊断报告：

【标的基本信息与法定业务画像】
- 股票代码: `{stock_code}` | 股票名称: `{stock_name}` | 基准分析日: `{base_date}`
- 官方细分行业: {ind_str or 'A股核心成分股'} (申万认知图谱匹配: {ind_profile.get('matched_name', '通用')})
- 法定主营业务: {biz.get('main_business', '中证800核心成分股')}
- 法定公司简介: {biz.get('introduction', '具备稳定的市场地位与商业经营壁垒')}

【申万行业投研认知图谱指引 (行业专业性约束)】
- 杜邦分析行业规律: {ind_profile.get('dupont_guide')}
- 现金流与净现比归因: {ind_profile.get('cashflow_guide')}
- 行业核心跟踪指标: {', '.join(ind_profile.get('core_metrics', []))}
- 行业真实专属风险: {', '.join(ind_profile.get('specific_risks', []))}
- 严禁出现的外行套话黑名单: {', '.join(ind_profile.get('blacklist_terms', []))}

{catalyst_prompt_text}

【基本面深度财务底色 (法定四大表科目与杜邦拆解)】
- 报告期时限口径: `{fund.get('report_period_name', '最新报告期')}` (基准日前最近披露期: `{fund.get('report_period', '')}`)
- 营业总收入: `{fund.get('total_revenue_billion', 0.0)}` 亿元 | 归母净利润: `{fund.get('net_profit_billion', 0.0)}` 亿元
- 扣非净利润: `{fund.get('deduct_netprofit_billion', 0.0)}` 亿元 | 经营活动现金流净额: `{fund.get('operating_cash_flow_billion', 0.0)}` 亿元
- 现金流净现比 (CFO/净利润): `{fund.get('cash_to_netprofit_ratio', 0.0)}`
- 基本每股收益 (EPS): `{fund.get('eps', 0.0)}` 元 ({fund.get('report_period_name', '报告期累计')}法定口径)
- 杜邦加权 ROE: `{fund.get('dupont_roe_pct', 0.0)}%`
- 销售净利率: `{fund.get('net_profit_margin_pct', 0.0)}%` (结合所属行业盈利壁垒与终端溢价能力客观解读)
- 总资产周转率: `{fund.get('asset_turnover', 0.0)}` 次 (结合所属行业资本密集度、生产运营周期与营运资金客观解读)
- 权益乘数: `{fund.get('equity_multiplier', 0.0)}` 倍 (由资产负债率 `{fund.get('debt_ratio_pct', 0.0)}%` 经公式 1/(1-资产负债率) 推导得出)
- 销售毛利率: `{fund.get('gross_margin_pct', 0.0)}%`

【技术面指标与均线攻防角色】
- 最新收盘价: `{fmt_close}` 元 | 开盘价: `{fmt_open}` 元 | 最高价: `{fmt_high}` 元 | 最低价: `{fmt_low}` 元
- 成交量与成交额: `{vol_info['wan_shou']}` ({vol_info['shares_raw']})，当日成交额约 `{vol_info['turnover_billion']}`
- 均线拓扑: `{tech['ma_system']['alignment']}` | MA5: `{fmt_price(tech['ma_system']['ma5'])}` 元 | MA20: `{fmt_price(tech['ma_system']['ma20'])}` 元 | MA60: `{fmt_price(tech['ma_system']['ma60'])}` 元
- MA20 相对角色定位: {tech['ma_system'].get('ma20_role', '关键趋势均线')}
- 建议防守锚点: {tech['ma_system'].get('defense_anchor', '阶段自适应防守底线')}
- MACD 指标: DIF: `{tech['macd']['dif']}` | DEA: `{tech['macd']['dea']}` | 柱状体(Bar): `{tech['macd']['bar']}` | 状态: {tech['macd'].get('status', '')}
- 震荡指标: RSI14: `{tech['oscillators']['rsi14']}`
- 自适应通道: 阶段阻力位(P_res): `{fmt_pres}` 元 | 阶段自适应防守位(P_sup): `{fmt_psup}` 元
- 价格位置与波动: 3年价格历史分位数 `{tech['quant_profiles'].get('price_percentile_3y', 50.0)}%` | 60日年化波动率 `{tech['quant_profiles'].get('annualized_volatility_60d_pct', 30.0)}%` | 5日/20日量比 `{tech['quant_profiles'].get('volume_5d_to_20d_ratio', 1.0)}`

【财务与量价跨科目交叉验证指标】
{tensions_text}

【多因子风控与技术信号摘要】
- 综合态势: `{summary['final_posture']}` (偏空警示: {summary['bearish_signals_count']}, 偏多确认: {summary['bullish_signals_count']}, 高风险形态提示: {summary['traps_count']})
- 信号详情:
{radar_summary_text}
"""
    if guidance:
        user_prompt += (
            "\n按以下画像分别校准 4.1 的确认门槛和 4.2 的防守纪律。两节都写明适用的风险约束，"
            "用画像的冲突判断原则结合已核实的事件和技术位说明后续验证条件。"
            "将该画像的行为盲区落到本案可核对的信号上。正文逐项覆盖所有 P0 事件，"
            "采用中立情景表述，文末保留免责声明和研究用途说明。\n"
            + json.dumps(guidance, ensure_ascii=False)
        )

    try:
        response = client.chat.completions.create(
            model=model_name,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ],
            temperature=0.15
        )
        report_text = response.choices[0].message.content.strip()
        
        # 1. 过滤思考标签与自我构思草稿
        if "</think>" in report_text:
            clean_text = report_text.split("</think>")[-1].strip()
        else:
            clean_text = re.sub(r'<think>[\s\S]*?</think>', '', report_text).strip()
        
        # 2. 截取自真实正文主标题开头的文本 (从首个主标题出现处开始)
        title_matches = list(re.finditer(rf'^#\s+【MetricLens.*$', clean_text, re.M))
        if title_matches:
            real_start = title_matches[0].start()
            clean_text = clean_text[real_start:].strip()
        elif "# 【MetricLens" in clean_text:
            clean_text = clean_text[clean_text.find("# 【MetricLens"):].strip()

        # 确保包含标准机构元数据头
        if "> **研究机构**" not in clean_text:
            inst_header = f"\n\n> **研究机构**：MetricLens 智能投研系统 | **核心数据底座**：上交所题二标准·中证800无幻觉真实底座 M(s,t)  \n> **标的证券**：{stock_name} (`{stock_code}`) | **基准分析日**：`{base_date}`  \n> **所属细分行业**：{ind_str or 'A股核心成分股'} | **报告性质**：中立投研诊断报告\n\n"
            first_nl = clean_text.find("\n")
            if first_nl != -1:
                clean_text = clean_text[:first_nl] + inst_header + clean_text[first_nl:].lstrip()

        # 3. 基础校验：必须包含核心章节、双视角与免责声明，且必须包含实质量价事实数值，杜绝草稿混入
        has_sections = (
            ("一、" in clean_text or "## 一" in clean_text) and
            ("二、" in clean_text or "## 二" in clean_text) and
            ("四、" in clean_text or "## 四" in clean_text)
        )
        has_dual = (
            ("拟建仓观望者" in clean_text or "观望者" in clean_text) and
            ("在手持仓者" in clean_text or "持仓者" in clean_text)
        )
        has_disclaimer = ("免责声明" in clean_text or "合规声明" in clean_text or "风险提示" in clean_text)
        matched_drafts = [dw for dw in ["可以写：", "可以写:", "思考如下", "我的思路如下", "草稿：", "草稿:"] if dw in clean_text]
        is_draft = bool(matched_drafts)
        has_essential_facts = (
            ("收盘" in clean_text or "点位" in clean_text or "元" in clean_text) and
            ("净利润" in clean_text or "营收" in clean_text or "ROE" in clean_text) and
            ("支撑" in clean_text or "均线" in clean_text or "阻力" in clean_text)
        )
        
        if has_sections and has_dual and has_disclaimer and not is_draft and has_essential_facts and len(clean_text) > 1500:
            if not fact_dict.get("news"):
                # Legacy callers still expect material disclosures in the body.
                from fact_checker import _matched_event_ids, _substantive_text

                raw = announcements or fact_dict.get("announcements") or ()
                events = {}
                for item in raw:
                    event = summarize_announcement(item, tech.get("close"))
                    if event["priority"] == "P0":
                        event_id = item.get("event_id") or event["title"]
                        events[event_id] = {**event, "event_id": event_id,
                                            "excerpt": item.get("excerpt") or (item.get("content") or "")[:240]}
                covered = set().union(*(_matched_event_ids(_substantive_text(text), events)
                                        for _, _, _, text in report_paragraphs(clean_text)))
                missing = [_event_paragraph(event, event["p0_directions"])
                           for event_id, event in events.items() if event_id not in covered]
                clean_text = _append_to_chapter(clean_text, "events", "\n\n".join(missing))
            return _with_profile_header(clean_text, guidance) if guidance else clean_text
        else:
            print(f"[!] Qwen LLM output was a draft or missing essential facts (is_draft={is_draft}, matched_drafts={matched_drafts}, has_facts={has_essential_facts}, len={len(clean_text)}), falling back to high-fidelity template.")
    except Exception as e:
        print(f"[!] Qwen LLM API generation error: {e}, falling back to deterministic template.")

    # 兜底降级至确定性高保真模板
    if announcements and not fact_dict.get("news"):
        fact_dict = {**fact_dict, "announcements": announcements}
    return generate_report_markdown(fact_dict, radar_results=radar_results)

def generate_report_markdown(
    fact_dict: Dict[str, Any], radar_results: Optional[Dict[str, Any]] = None, *, report_style: str = "full",
) -> str:
    """
    基于事实字典 M(s,t)、申万行业知识图谱与 ExpertRadar 规则扫描，生成确定性无幻觉专业研报
    """
    if report_style not in {"full", "concise"}:
        raise ValueError(f"未知研报模式 {report_style!r}")
    stock_code = fact_dict["stock_code"]
    stock_name = fact_dict["stock_name"]
    base_date = fact_dict["base_date"]
    guidance = report_profile_guidance(fact_dict)

    if radar_results is None:
        radar = ExpertRadar()
        news, _, _, conflicts = report_evidence(fact_dict)
        radar_args = {"conflicts": conflicts, "news_snapshot": news} if news or conflicts else {}
        if guidance:
            radar_args["user_profile"] = fact_dict["user_profile"]
        try:
            radar_results = radar.scan(stock_code, base_date, **radar_args)
        except ImportError:
            radar_results = _empty_radar()

    if report_style == "concise":
        return _concise_report(fact_dict, radar_results)

    tech = fact_dict["technical_metrics"]
    fund = fact_dict["fundamental_metrics"]
    biz = fact_dict.get("business_profile", {})
    summary = radar_results["radar_summary"]

    # 1. 行业知识图谱解析
    ind_str = biz.get("industry") or biz.get("sector") or ""
    ind_profile = INDUSTRY_ROUTER.resolve(ind_str)

    # 2. 格式化数值字段
    fmt_open = fmt_price(tech.get('open'))
    fmt_close = fmt_price(tech.get('close'))
    fmt_high = fmt_price(tech.get('high'))
    fmt_low = fmt_price(tech.get('low'))
    fmt_pres = fmt_price(tech.get('support_resistance', {}).get('p_resistance'))
    fmt_psup = fmt_price(tech.get('support_resistance', {}).get('p_support'))
    vol_info = fmt_volume_and_amount(tech.get('volume', 0), tech.get('close'))
    cfo_ratio = fund.get("cash_to_netprofit_ratio", 0.0)

    radar_body = render_radar_body(radar_results, profile_guidance=guidance)
    dynamic_card = fact_dict.get("formatted_display", {}).get("dynamic_factor_card") or build_dynamic_quantitative_factor_card(
        tech, fund, stock_code, ind_str
    )
    moves_markdown = radar_body + f"\n\n{dynamic_card}\n"

    catalyst_narratives = (fact_dict.get("structured_catalysts") or {}).get("catalyst_narratives") or []
    news_catalyst_text = "\n\n".join([*_evidence_paragraphs(fact_dict), *catalyst_narratives])
    watcher_evidence, holder_evidence = _perspective_evidence(fact_dict)

    # 5. 双视角指引与攻防锚点
    wait_text = summary["dual_perspective_guidance"]["wait_and_see"]
    hold_text = summary["dual_perspective_guidance"]["holding"]
    ma_sys = tech.get('ma_system', {})
    defense_str = ma_sys.get('defense_anchor', f"阶段自适应防守底线 ({fmt_psup} 元)")
    ma20_role = ma_sys.get('ma20_role', '趋势均线')

    # 6. 行业专属风险提炼 (结合申万认知图谱)
    spec_risks = ind_profile.get("specific_risks", [])
    if spec_risks:
        risk_bullets = []
        for i, r in enumerate(spec_risks[:3]):
            clean_r = r.strip().rstrip("。")
            if "批价" in clean_r:
                tag = "终端价格体系与渠道利差"
                desc = "若核心单品市场批发价出现倒挂，渠道利差持续收缩将压制经销商打款与蓄水意愿"
            elif "商务" in clean_r or "场景" in clean_r:
                tag = "高端消费场景复苏节奏"
                desc = "商务宴请与政务消费场景复苏节奏若不及预期，可能制约高端品类动销释放"
            elif "库存" in clean_r or "去库" in clean_r:
                tag = "渠道社会库存消化周期"
                desc = "若社会库存消化不及预期，部分区域可能面临阶段性降价甩货或渠道去库压力"
            elif "价格战" in clean_r or "内卷" in clean_r or "价格竞争" in clean_r or "产能过剩" in clean_r:
                tag = "产业链产能与价格博弈"
                desc = clean_r if not clean_r.endswith("风险") else clean_r[:-2] + "可能加剧并压降盈利中枢"
            elif "关税" in clean_r or "贸易" in clean_r or "海外" in clean_r:
                tag = "海外地缘与贸易壁垒"
                desc = clean_r if not clean_r.endswith("风险") else clean_r[:-2] + "可能对海外出口交付构成扰动"
            elif "息差" in clean_r or "NIM" in clean_r:
                tag = "资产端与负债端息差收窄"
                desc = clean_r if not clean_r.endswith("风险") else clean_r[:-2] + "可能持续压制净利息收入"
            elif "坏账" in clean_r or "不良" in clean_r or "债务" in clean_r:
                tag = "重点领域信贷资产质量"
                desc = clean_r if not clean_r.endswith("风险") else clean_r[:-2] + "可能增加拨备计提与资产重分类压力"
            else:
                tag = f"行业特定经营变量"
                desc = clean_r
            
            # 消除 tag 与 desc 的词面重叠
            if desc.startswith(tag):
                desc = desc[len(tag):].lstrip("与、:： ")
            desc = desc.rstrip("。") + "。"
            risk_bullets.append(f"{i+1}. **{tag}**：{desc}")
        risk_text = "\n".join(risk_bullets)
    else:
        risk_text = "1. **产业周期波动**：宏观经济增长动能放缓与下游终端需求走弱可能导致主营业务增速承压。\n2. **行业竞争加剧**：同质化产能竞争或价格调整可能压缩产品毛利率水平。"

    # 动态分析销售净利率与毛利壁垒
    npm_val = fund.get('net_profit_margin_pct', 0.0)
    gross_val = fund.get('gross_margin_pct', 0.0)
    is_financial = any(w in ind_str for w in ["银行", "证券", "保险", "非银金融"])
    if is_financial:
        npm_desc = f"销售净利率为 `{npm_val}%`，反映金融中介资产负债息差管理与综合成本收益结构；"
    elif npm_val > 25.0:
        npm_desc = f"销售净利率为 `{npm_val}%`（销售毛利率 `{gross_val}%`），体现出极深的商业壁垒与终端品牌溢价能力；"
    elif npm_val > 10.0:
        npm_desc = f"销售净利率为 `{npm_val}%`（销售毛利率 `{gross_val}%`），保持良好的行业盈利中枢与经营稳健性；"
    elif npm_val > 0.0:
        npm_desc = f"销售净利率为 `{npm_val}%`（销售毛利率 `{gross_val}%`），受上下游价格传导与行业竞争格局压制；"
    else:
        npm_desc = f"销售净利率为 `{npm_val}%`（销售毛利率 `{gross_val}%`），当期盈利受周期谷底、减值计提或需求承压呈现阶段性收缩；"

    # 动态分析杠杆与负债边界
    debt_val = fund.get('debt_ratio_pct', 0.0)
    em_val = fund.get('equity_multiplier', 1.0)
    if is_financial:
        debt_desc = f"资产负债率为 `{debt_val}%`，对应权益乘数为 `{em_val}` 倍。属于金融机构法定高负债运作稳态，核心依赖负债端流动性管理与资本充足率约束。"
    elif debt_val < 30.0:
        debt_desc = f"资产负债率为 `{debt_val}%`，对应权益乘数为 `{em_val}` 倍（由公式 1/(1-资产负债率) 推导得出）。资产负债结构极度健康，偿债防御安全垫厚实。"
    elif debt_val < 60.0:
        debt_desc = f"资产负债率为 `{debt_val}%`，对应权益乘数为 `{em_val}` 倍（由公式 1/(1-资产负债率) 推导得出）。资产负债结构处于中枢稳健区间，财务风险受控。"
    else:
        debt_desc = f"资产负债率为 `{debt_val}%`，对应权益乘数为 `{em_val}` 倍（由公式 1/(1-资产负债率) 推导得出）。杠杆水平处于相对高位，需密切关注债务期限结构与现金流偿付防御能力。"

    # 动态提炼估值底色支撑与持仓托底逻辑（坚决杜绝虚构增持与回购）
    has_buyback = False
    if catalyst_narratives:
        for nar in catalyst_narratives:
            if any(k in nar for k in ["回购", "增持", "注销", "安全垫"]):
                has_buyback = True
                break

    roe_val = fund.get('dupont_roe_pct', 0.0)
    if has_buyback:
        fund_support_text = "回购或增持的影响取决于实际执行、资金来源及股份用途，需与同期其他公告一起判断"
        fund_hold_text = "结合回购或增持进展、同期风险披露和实际量价复核持仓风险"
    elif roe_val > 15.0:
        fund_support_text = f"公司内生加权 ROE 高达 `{roe_val}%`，充沛的现金流造血能力构筑了中长期估值底色"
        fund_hold_text = "行业龙头极深的护城河与高资本回报率构筑了坚实的内生安全垫，持仓者无需在探底阶段盲目恐慌杀跌"
    elif roe_val > 5.0:
        fund_support_text = f"主营业务保持稳定运行，内生加权 ROE 为 `{roe_val}%`，估值中枢受行业基本面支撑"
        fund_hold_text = "标的估值处于历史合理区间，持仓者应保持战略定力并遵循右侧风控纪律"
    else:
        fund_support_text = f"当期业绩受行业周期调整影响，左侧需以深度价值分位与边际改善信号作为安全边际评估依据"
        fund_hold_text = "标的当前处于周期磨底阶段，持仓者应严格遵循量价风控纪律，防范下行风险"

    clean_main_biz = biz.get('main_business', 'A股核心成分股业务').strip().rstrip('。') + '。'
    if guidance:
        watcher_evidence = "\n\n".join(filter(None, (
            watcher_evidence, _profile_perspective_text(guidance, "1"),
        )))
        holder_evidence = "\n\n".join(filter(None, (
            holder_evidence, _profile_perspective_text(guidance, "2"),
        )))
        watcher_conditions = (
            f"- **观察价位**：对照支撑位 `{fmt_psup}` 元和阻力位 `{fmt_pres}` 元，"
            "核对回踩能否企稳，以及突破后收盘与成交量能否支持判断。"
        )
        holder_conditions = (
            f"- **防守参考**：以 `{defense_str}` 为参考。若收盘跌破防线或反弹在阻力位 `{fmt_pres}` 元受阻，"
            "复核尾部风险与原有持仓假设。"
        )
    else:
        watcher_conditions = (
            f"- **基本面底色支持**：{fund_support_text}；技术面上，左侧仍需密切关注阶段自适应防守底线 `{fmt_psup}` 元的承接力度；\n"
            f"- **右侧确认条件**：{wait_text}\n"
            f"- **估值与技术保护**：在均线系统处于 `{tech['ma_system']['alignment']}` 格局且未发生结构性放量转折前，观望者严禁盲目左侧追高或轻信盘中脉冲假突破。"
        )
        holder_conditions = (
            f"- **基本面托底逻辑**：{fund_hold_text}；\n"
            f"- **持仓策略基调**：{hold_text}\n"
            f"- **刚性底线防守**：建议持仓者以 `{defense_str}` 作为刚性防守底线。若上方反弹触及阻力位 `{fmt_pres}` 元受阻，可结合雷达预警执行阶梯式减仓或止盈。"
        )

    report_md = f"""# 【MetricLens 深度智能诊断】{stock_name} ({stock_code}) 投研报告

> **研究机构**：MetricLens 智能投研系统 | **核心数据底座**：上交所题二标准·中证800无幻觉真实底座 M(s,t)  
> **标的证券**：{stock_name} (`{stock_code}`) | **基准分析日**：`{base_date}`  
> **所属细分行业**：{ind_str or 'A股核心成分股'} | **报告性质**：中立投研诊断报告  

---

## 一、 核心财务底色与杜邦拆解

基于最新法定披露报告 ({fund.get('report_period_name', '最新报告期')}，报告期截至 {fund.get('report_period', '')}) 的杜邦三因子穿透分析显示：
- **营业总收入与盈利体量**：实现营业总收入 `{fund.get('total_revenue_billion', 0.0)}` 亿元，归母净利润 `{fund.get('net_profit_billion', 0.0)}` 亿元（扣非归母净利润 `{fund.get('deduct_netprofit_billion', 0.0)}` 亿元），经营活动产生的现金流量净额 `{fund.get('operating_cash_flow_billion', 0.0)}` 亿元，对应现金流净现比 (CFO/净利润) 为 `{cfo_ratio:.2f}`，法定基本每股收益 (EPS) 为 `{fund.get('eps', 0.0)}` 元（{fund.get('report_period_name', '报告期累计')}法定口径）；
- **资本回报率 (加权 ROE)**：最新为 `{fund.get('dupont_roe_pct', 0.0)}%`，完整由销售净利率、总资产周转率与权益乘数三者乘积严格闭环驱动；
- **销售盈利壁垒 (净利率)**：{npm_desc}
- **营运周转效率与资产特性**：总资产周转率为 `{fund.get('asset_turnover', 0.0)}` 次。{ind_profile.get('dupont_guide', '资产周转反映企业资产运营效率。')}
- **现金流质量与渠道蓄水池归因**：净现比为 `{cfo_ratio:.2f}`。{ind_profile.get('cashflow_guide', '经营现金流受回款账期与营运资金变动影响。')}
- **财务安全边界 (杠杆与负债)**：{debt_desc}

---

## 二、 业务格局、重大事件催化与关键量价博弈

**法定主营业务画像**：公司法定主营业务涵盖：{clean_main_biz}
{news_catalyst_text}

截至 `{base_date}`，标的技术指标结构如下：
1. **日 K 线与均线拓扑**：最新开盘价 `{fmt_open}` 元，盘中最高价 `{fmt_high}` 元，最低价 `{fmt_low}` 元，最终收盘于 `{fmt_close}` 元，当日成交量为 `{vol_info['wan_shou']}`（`{vol_info['shares_raw']}`），当日成交额约为 `{vol_info['turnover_billion']}`。
2. **多周期均线系统**：
   - 5 日均线 (MA5)：`{fmt_price(tech['ma_system']['ma5'])}` 元；
   - 20 日均线 (MA20)：`{fmt_price(tech['ma_system']['ma20'])}` 元；
   - 60 日均线 (MA60)：`{fmt_price(tech['ma_system']['ma60'])}` 元；
   - 均线排列形态判定为：`{tech['ma_system']['alignment']}`；
   - MA20 攻防角色：{ma20_role}。
3. **动能与震荡指标**：
   - MACD(12, 26, 9)：DIF 轴 `{tech['macd']['dif']}`，DEA 轴 `{tech['macd']['dea']}`，红绿柱能 `{tech['macd']['bar']}`；
   - 相对强弱指标 (RSI14)：当前为 `{tech['oscillators']['rsi14']}`。
4. **支撑阻力与价格、波动、量比**：
   - 阶段自适应强阻力位 (P_res)：`{fmt_pres}` 元；
   - 阶段自适应防守底线 (P_sup)：`{fmt_psup}` 元；
   - 3年价格历史分位数：`{tech['quant_profiles'].get('price_percentile_3y', 50.0)}%`，60日年化波动率：`{tech['quant_profiles'].get('annualized_volatility_60d_pct', 30.0)}%`，近5日/20日量比：`{tech['quant_profiles'].get('volume_5d_to_20d_ratio', 1.0)}`。

---

## 三、 专家规则雷达

规则雷达扫描结果与指标摘要如下：

{moves_markdown}

---

## 四、 投资决策双视角情景指引 (课题二核心规范)

### 4.1 拟建仓观望者视角（入场门槛与安全边际）

{watcher_evidence}

{watcher_conditions}

### 4.2 在手持仓者视角（动态风控与退出纪律）

{holder_evidence}

{holder_conditions}

---

## 五、 潜在风险提示与合规免责声明

{risk_text}
4. **技术破位共振风险**：若大盘情绪走弱带动标的有效跌破关键防守位 `{fmt_psup}` 元，可能引发技术形态止损盘共振加速下行。

【免责声明】  
本报告由 MetricLens 智能投研系统依据公开披露信息、历史行情与财务报表自动生成，仅供高校教学与学术研讨参考。报告中的指标、规则推演与双视角情景指引均为中立分析，不构成任何具体的投资建议、买卖指令或收益承诺。投资者据此操作，风险自负。
"""
    report_md = report_md.strip()
    return _with_profile_header(report_md, guidance) if guidance else report_md
