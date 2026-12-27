#!/usr/bin/env python3
"""
MetricLens 主执行入口 (main.py)
上证信息（SSEINFO）课题二的六步个股诊断流程
- 阶段 1: 用户意图与标的解析 (QueryRouter)
- 阶段 2: 确定性量化底座构建 (EngineMetrics -> M(s, t))
- 阶段 3: 全样本实证规则雷达扫描与模型动作决策 (ExpertRadar & Move Tool Calling)
- 阶段 4: 双视角专业研报智能合成 (配置的生成模型或本地模板)
- 阶段 5: 受控沙盒事实核验与合规交付 (FactChecker -> NFR 事实保真率 & 零违规断言)
- 阶段 6: 结构化导出与 Benchmark 评测闭环
"""

import os
import sys
import json
import argparse
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, Optional

from query_router import QueryRouter
from analysis_clock import AnalysisCutoff, parse_timestamp, resolve_analysis_cutoff
from engine_metrics import DATA_DIR, build_ground_truth_fact, get_kline_df
from event_conflicts import build_conflict_matrix, build_event_window_features, classify_event_clock
from news_facts import build_news_snapshot
from src.agents.expert_radar import ExpertRadar
from move_tools import MOVE_TOOLS_SCHEMA, execute_move_tool
from report_generator import (
    _empty_radar, generate_llm_report_with_qwen, generate_report_markdown, repair_report_sections,
)
from fact_checker import verify_portfolio_brief, verify_report_facts
from news_fetcher import extract_announcement_slots, get_stock_news
from portfolio_analyzer import analyze_three_pools, normalize_stock_code, render_three_pool_brief
from user_profile import PRESET_PROFILES, resolve_user_profile, run_interactive_quiz
from config.pipeline_config import (
    DEFAULT_LLM_BASE_URL, 
    DEFAULT_LLM_MODEL, 
    DEFAULT_LLM_API_KEY, SUPPORTED_ABLATION_MODES,
    check_llm_health
)

try:
    from openai import OpenAI
    HAS_OPENAI_SDK = True
except ImportError:
    HAS_OPENAI_SDK = False

def generate_stock_charts(*args, **kwargs):
    try:
        from chart_generator import generate_stock_charts as render
    except ImportError:
        return None
    return render(*args, **kwargs)


def convert_markdown_to_pdf(*args, **kwargs):
    from src.utils.pdf_generator import convert_markdown_to_pdf as render

    return render(*args, **kwargs)


def _event_window_rows(stock_code):
    """Read the same daily bars used by Stage 2, with optional data backends."""
    try:
        frame = get_kline_df()
    except (FileNotFoundError, ImportError):
        return []
    return frame[frame["code"] == stock_code].to_dict("records")


def _attach_conflicts(fact, snapshot, clock_enabled, window_enabled):
    tech = fact["technical_metrics"]
    state = {
        **(fact.get("trading_state") or {}),
        "cutoff": snapshot.cutoff,
    }
    observed_date = tech.get("analysis_date")
    if observed_date is None and tech.get("status") != "insufficient_history":
        observed_date = snapshot.cutoff.market_bar_date
    if observed_date and snapshot.cutoff.market_bar_date:
        observed_date = min(observed_date, snapshot.cutoff.market_bar_date)
    state.setdefault("market_bar_date", observed_date)
    windows = {}
    if window_enabled and snapshot.events and state["market_bar_date"]:
        rows = fact.get("kline_rows")
        if rows is None:
            rows = _event_window_rows(snapshot.stock_code)
        if rows:
            windows = {
                event.event_id: build_event_window_features(event, rows, fact.get("benchmark_rows"), state)
                for event in snapshot.events
            }

    fact["news"]["event_clock_states"] = {
        event.event_id: classify_event_clock(event, snapshot.cutoff, state) if clock_enabled else "DISABLED"
        for event in snapshot.events
    }
    conflicts = [
        item.to_dict() for item in build_conflict_matrix(
            snapshot, tech, windows, state, enable_clock=clock_enabled, enable_window=window_enabled,
        )
    ]
    fact.setdefault("quantitative_tensions", {})["news_technical_conflicts"] = conflicts
    return conflicts


def _populate_news(fact_dict, stock_code, cutoff, mode, news_mode, profile,
                   enable_event_clock=None, enable_event_window=None, verbose=False):
    """Use the same time-filtered disclosure evidence for single stocks and pools."""
    target_date = cutoff.requested_date
    attached_news = []
    radar_evidence = {}
    if news_mode != "none" and mode != "A0":
        close = fact_dict["technical_metrics"].get("close")
        fetched = get_stock_news(stock_code, target_date=target_date, mode=news_mode, max_items=4, close_price=close)
        raw = fetched.get("announcements", []) if isinstance(fetched, dict) else fetched
        if mode == "legacy":
            attached_news = raw or []
            fact_dict["structured_catalysts"] = (
                fetched.get("structured_catalysts", {}) if isinstance(fetched, dict)
                else extract_announcement_slots(attached_news, close_price=close)
            )
        else:
            meta = fetched.get("provider_meta") if isinstance(fetched, dict) else None
            snapshot = build_news_snapshot(stock_code, cutoff, raw, meta, close_price=close)
            fact_dict["news"] = snapshot.to_dict()
            attached_news = snapshot.announcements
            fact_dict["structured_catalysts"] = extract_announcement_slots(attached_news, close_price=close)
            if mode in {"A2", "A3"} or profile is not None:
                conflicts = _attach_conflicts(
                    fact_dict, snapshot, enable_event_clock is not False, enable_event_window is not False,
                )
                radar_evidence = {"news_snapshot": fact_dict["news"], "conflicts": conflicts}
        fact_dict["announcements"] = attached_news
        if verbose:
            print(f"  ➔ 取得 {len(attached_news)} 条截止时点内的公告")

    return attached_news, radar_evidence


def _load_portable_market(cutoff):
    """An optional end-of-day market snapshot, with no news from after the cutoff."""
    path = Path(DATA_DIR) / f"portfolio_snapshots_{cutoff.requested_date}.json"
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as source:
        bundle = json.load(source)
    captured, _ = parse_timestamp(bundle["as_of"])
    if captured is None or captured > cutoff.as_of or captured.date().isoformat() != cutoff.requested_date:
        return {}
    return {row["stock_code"]: row for row in bundle["stocks"]}


def _pool_inputs(values):
    if isinstance(values, str):
        return [v.strip() for v in values.split(",") if v.strip()]
    if isinstance(values, dict):
        if any(key in values for key in ("stock_code", "code", "fact_dict")):
            return [values]
        return [dict(snapshot, stock_code=code) for code, snapshot in values.items()]
    return list(values or ())


def _input_code(item):
    if isinstance(item, dict):
        fact = item.get("fact_dict", item)
        item = item.get("stock_code") or fact.get("stock_code") or fact.get("code")
    return normalize_stock_code(item)


def _pool_ablation(item, mode, news_mode):
    """Apply explicit ablations to supplied snapshots as well as loaded ones."""
    if mode != "A0" and news_mode != "none" and mode != "A1":
        return item
    fact = dict(item.get("fact_dict", item))
    fact["ablation_mode"] = "A0" if news_mode == "none" else mode
    tensions = dict(fact.get("quantitative_tensions") or {})
    tensions.pop("news_technical_conflicts", None)
    fact["quantitative_tensions"] = tensions
    fact.pop("conflicts", None)
    if mode == "A0" or news_mode == "none":
        fact["news"] = {"coverage_status": "DISABLED", "events": []}
        fact.pop("news_snapshot", None)
    else:
        for key in ("news", "news_snapshot"):
            if key in fact and fact[key] is not None:
                raw = fact[key].to_dict() if hasattr(fact[key], "to_dict") else fact[key]
                fact[key] = {name: value for name, value in raw.items() if name != "event_clock_states"}
    return {**item, "fact_dict": fact} if "fact_dict" in item else fact


def _write_brief(path, markdown):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as temp:
        pending = Path(temp.name)
        try:
            temp.write(markdown)
        except BaseException:
            pending.unlink(missing_ok=True)
            raise
    try:
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


class MetricLensPipeline:
    def __init__(
        self, 
        model_name: Optional[str] = None, 
        api_key: Optional[str] = None, 
        base_url: Optional[str] = None
    ):
        self.router = QueryRouter()
        self.radar = ExpertRadar()
        
        self.model_name = model_name or DEFAULT_LLM_MODEL
        self.api_key = api_key or DEFAULT_LLM_API_KEY
        self.base_url = base_url or DEFAULT_LLM_BASE_URL
        
        self.client = None
        if HAS_OPENAI_SDK:
            try:
                self.client = OpenAI(api_key=self.api_key, base_url=self.base_url, timeout=1800.0)
            except Exception as e:
                print(f"[!] Warning: Failed to initialize OpenAI client: {e}")

    def run(
        self, 
        user_query: str, 
        target_date: str = "2025-12-31", 
        news_mode: str = "auto", 
        verbose: bool = True,
        export_pdf: bool = True,
        *,
        as_of=None,
        edition=None,
        ablation_mode: str = "legacy",
        enable_event_clock=None,
        enable_event_window=None,
        user_profile=None,
        quiz_answers=None,
        report_style="full",
    ) -> Dict[str, Any]:
        """
        端到端全链路运行
        - news_mode: "auto" (自动判定), "realtime" (实时抓取), "historical" (抓取基准日资讯), "none" (关闭)
        """
        if verbose:
            print("\n" + "="*70)
            print(f"🚀 [MetricLens Pipeline] 启动智能诊断分析: '{user_query}'")
            print("="*70)

        # ----------------------------------------------------
        # Stage 1: 意图与实体抽取 (Query Routing)
        # ----------------------------------------------------
        if verbose:
            print("\n🔹 [Stage 1/5] 意图解析与标的路由...")
        if ablation_mode not in {"legacy", "A0", "A1", "A2", "A3"}:
            raise ValueError(f"未知消融模式 {ablation_mode!r}")
        if report_style not in {"full", "concise"}:
            raise ValueError(f"未知报告样式 {report_style!r}")
        style_args = {"report_style": report_style} if report_style == "concise" else {}
        query = user_query
        explicit_cutoff = as_of is not None or edition is not None
        if isinstance(query, dict):
            explicit_cutoff = explicit_cutoff or any(query.get(key) is not None for key in ("as_of", "edition"))
            if target_date != "2025-12-31" and not query.get("target_date"):
                query = {**query, "target_date": target_date}
        elif target_date != "2025-12-31":
            query = {"query": query, "target_date": target_date}
        profile_inputs = (
            {"user_profile": user_profile, "quiz_answers": quiz_answers}
            if user_profile is not None or quiz_answers is not None else {}
        )
        routed_task = self.router.route(query, as_of=as_of, edition=edition, **profile_inputs)
        profile = routed_task.get("user_profile")
        profile_args = {"user_profile": profile} if profile is not None else {}
        target_date = routed_task["target_date"]
        cutoff_fields = routed_task["cutoff"]
        cutoff = AnalysisCutoff(
            requested_date=target_date, as_of=parse_timestamp(routed_task["as_of"])[0],
            edition=routed_task["edition"], market_bar_date=cutoff_fields["market_bar_date"],
            timezone=cutoff_fields["timezone"],
        )
        mode = ablation_mode
        if mode == "legacy" and (explicit_cutoff or profile or report_style == "concise"):
            mode = "A3"
        full_verification = mode == "A3" or explicit_cutoff or profile is not None
        stock_code = routed_task["stock_code"]
        stock_name = routed_task["stock_name"]
        if verbose:
            print(f"  ➔ 成功识别标的: {stock_code} ({stock_name}), 基准分析日: {target_date}, 资讯模式: {news_mode}")

        # ----------------------------------------------------
        # Stage 2: 确定性量化底座构建 (Quantitative Grounding)
        # ----------------------------------------------------
        if verbose:
            print("\n🔹 [Stage 2/5] 确定性量化底座计算 (3年无幻觉事实状态字典 M)...")
        try:
            fact_dict = build_ground_truth_fact(stock_code, target_date=target_date, cutoff=cutoff_fields, **profile_args)
        except (ImportError, FileNotFoundError):
            if report_style != "concise":
                raise
            facts = _load_portable_market(cutoff)
            if stock_code not in facts:
                raise ValueError(f"{stock_code} 在 {target_date} 缺少可读行情；请提供该日快照或安装 Parquet 后端")
            fact_dict = {**facts[stock_code], "cutoff": cutoff_fields, **profile_args}
        fact_dict.setdefault("cutoff", cutoff_fields)
        attached_news, radar_evidence = _populate_news(
            fact_dict, stock_code, cutoff, mode, news_mode, profile,
            enable_event_clock, enable_event_window, verbose,
        )
        tech = fact_dict["technical_metrics"]
        fund = fact_dict["fundamental_metrics"]
        if verbose:
            print(f"  ➔ 收盘价: {tech['close']} 元 | 均线状态: {tech['ma_system']['alignment']}")
            print(f"  ➔ 关键区间: 支撑位 [{tech['support_resistance']['p_support']}], 阻力位 [{tech['support_resistance']['p_resistance']}]")
            print(f"  ➔ 杜邦 ROE: {fund.get('dupont_roe_pct', 'N/A')}% | 资产负债率: {fund.get('debt_ratio_pct', 'N/A')}%")

        # ----------------------------------------------------
        # Stage 3: 专家规则雷达扫描与工具调用 (Expert Move Gating)
        # ----------------------------------------------------
        if verbose:
            print(f"\n🔹 [Stage 3/5] 专家分析模式规则雷达扫描 (全样本 Wilcoxon 实证基座)...")
        
        # 3.1 前置执行 ExpertRadar 全量扫描
        market_date = cutoff.market_bar_date
        try:
            radar_results = self.radar.scan(stock_code, target_date=market_date, **radar_evidence, **profile_args)
        except ImportError:
            radar_results = _empty_radar()

        summary = radar_results["radar_summary"]
        if verbose:
            print(f"  ➔ 综合态势: {summary['final_posture']} (避险防雷: {summary['bearish_signals_count']}, 进攻加分: {summary['bullish_signals_count']}, 陷阱拦截: {summary['traps_count']}, 近失: {summary.get('near_miss_count', 0)}, 状态指标: {summary.get('factor_clue_count', 0)})")
            for m in radar_results.get("tier1_hard_gating", ()):
                print(f"     • [Hard Gating] {m['name']} ({m['move_id']}) -> {m['action']}")
            for t in radar_results.get("tier3_trap_warnings", ()):
                print(f"     • [Trap Filter] {t['name']} ({t['move_id']}) -> {t['guidance']}")
            for item in radar_results.get("near_misses", []):
                print(f"     • [Near Miss] {item['name']} -> {item['metric_trigger']}")
            for item in radar_results.get("factor_clues", []):
                print(f"     • [Factor] {item['name']} -> {item['metric_trigger']}")
            for item in radar_results.get("tier2_llm_hypotheses", []):
                print(f"     • [Hypothesis] {item['name']}")

        # 3.2 大模型辅助工具决策
        active_moves = self._perform_tool_calling(fact_dict, radar_results, verbose=verbose)

        # ----------------------------------------------------
        # Stage 4: 双视角专业研报智能合成 (Report Generation)
        # ----------------------------------------------------
        if verbose:
            print(f"\n🔹 [Stage 4/5] 智能研报合成 (对齐课题二规范: 观望者 vs 持仓者双视角)...")
        
        is_llm_online = self.client is not None and check_llm_health(self.base_url)
        if is_llm_online and self.client:
            if verbose:
                print(f"  ➔ 本地推理引擎在线 ({self.base_url}, {self.model_name})，驱动 Qwen3.8-27B 深度合成...")
            raw_report = generate_llm_report_with_qwen(fact_dict, radar_results, self.client, self.model_name, announcements=attached_news, **style_args)
        else:
            if verbose:
                print(f"  ➔ 本地大模型未在线或不可达，无缝切换为 ExpertRadar 高保真确定性研报模板...")
            raw_report = generate_report_markdown(fact_dict, radar_results=radar_results, **style_args)

        # ----------------------------------------------------
        # Stage 5: 受控事实验证沙盒核验 (Fact-Checking & Delivery)
        # ----------------------------------------------------
        if verbose:
            print("\n🔹 [Stage 5/5] 受控沙盒事实保真度与合规核验 (Fact Verifier Sandbox)...")
        verification_fact = fact_dict
        if not full_verification and mode in {"A1", "A2"}:
            verification_fact = {
                **fact_dict, "news": None,
                "quantitative_tensions": {
                    key: value for key, value in fact_dict.get("quantitative_tensions", {}).items()
                    if key != "news_technical_conflicts"
                },
            }
            verification_fact.pop("conflicts", None)
        verify_res = verify_report_facts(raw_report, verification_fact)
        if report_style == "concise" and not verify_res["verdict_V_R_M"]:
            raw_report = generate_report_markdown(fact_dict, radar_results=radar_results, **style_args)
            verify_res = verify_report_facts(raw_report, verification_fact)
        elif full_verification and not verify_res["verdict_V_R_M"]:
            raw_report = repair_report_sections(
                raw_report, fact_dict, verify_res, client=self.client if is_llm_online else None,
                model_name=self.model_name,
            )
            verify_res = verify_report_facts(raw_report, fact_dict)
        if profile is not None and any(not check["passed"] for check in verify_res["profile_alignment_checks"]):
            raw_report = generate_report_markdown(fact_dict, radar_results=radar_results, **style_args)
            verify_res = verify_report_facts(raw_report, fact_dict)
            failures = [check["reason_code"] for check in verify_res["profile_alignment_checks"] if not check["passed"]]
            if failures:
                raise ValueError("报告未通过投资者画像与风险核验：" + "、".join(dict.fromkeys(failures)))
        nfr = verify_res["nfr_faithfulness_rate_pct"]
        passed = verify_res["verdict_V_R_M"] == 1
        if report_style == "concise" and not passed:
            raise ValueError(f"{stock_code} 精简报告未通过核验：{verify_res.get('repair_targets', [])}")
        
        if verbose:
            print(f"  ➔ 核验终审裁决: {'PASS (V(R,M)=1 全通过)' if passed else 'FAIL (有指标未对齐或违规)'}")
            print(f"  ➔ 数值事实保真率 NFR: {nfr:.1f}% ({verify_res['passed_metrics_count']}/{verify_res['total_metrics_checked']} 项无幻觉)")
            print(f"  ➔ 上交所合规约束: {'合规' if verify_res['compliance']['is_compliant'] else '存在违规词: ' + str(verify_res['compliance']['illegal_words_found'])}")
            print(f"  ➔ 双视角完备性: {'完备' if verify_res['structure']['has_dual_perspective'] else '缺失'}")

        # ----------------------------------------------------
        # 附录一: 资讯与重大公告挂载
        # ----------------------------------------------------
        if report_style == "full" and attached_news:
            header_title = "最新核心资讯与重大事项追踪 (实时爬取)" if news_mode == "realtime" else f"基准日 ({target_date}) 历史公告与重大事项追踪"
            news_md = f"\n\n---\n\n## 附录一：{header_title}\n\n"
            for n in attached_news:
                stamp = n.get("published_at") or n.get("date") or "时间未注明"
                title = n.get("title") or "公告"
                if n.get("url"):
                    title = f"[{title}]({n['url']})"
                news_md += f"- **[{stamp}]** {title} （来源: {n.get('source') or '未注明'}）\n"
            raw_report += news_md
            if verbose:
                print(f"  ➔ 成功挂载 {len(attached_news)} 条资讯动态附录")

        # ----------------------------------------------------
        # 附录二: 价格走势与均线通道图表
        # ----------------------------------------------------
        chart_path = None
        if report_style == "full" and market_date and tech.get("status") != "insufficient_history":
            chart_path = generate_stock_charts(
                stock_code, stock_name, save_dir="reports/figs", target_date=market_date,
            )
        if chart_path and os.path.exists(chart_path):
            rel_chart_path = f"figs/{os.path.basename(chart_path)}"
            chart_embed_md = f"\n\n---\n\n## 附录二：价格走势与均线通道图表\n\n![{stock_name} 走势通道图]({rel_chart_path})\n\n> *图表*：依据本地行情数据绘制。\n"
            raw_report += chart_embed_md
            if verbose:
                print(f"  ➔ 价格走势与均线通道图表已嵌入: {chart_path}")

        # ----------------------------------------------------
        # 结果导出与双格式持久化 (Markdown + 出版级 PDF)
        # ----------------------------------------------------
        out_dir = os.path.join(os.path.dirname(__file__), "reports")
        os.makedirs(out_dir, exist_ok=True)
        report_stem = f"report_{stock_code}" + ("_concise" if report_style == "concise" else "")
        report_file = os.path.join(out_dir, report_stem + ".md")
        _write_brief(Path(report_file), raw_report)

        # 自动编译导出高保真机构级 PDF (可选)
        pdf_file = None
        if export_pdf:
            pdf_file = os.path.join(out_dir, report_stem + ".pdf")
            try:
                convert_markdown_to_pdf(raw_report, pdf_file, base_dir=out_dir)
                if verbose:
                    print(f"  ➔ 机构级排版 PDF 研报已生成: {pdf_file}")
            except Exception as e:
                if verbose:
                    print(f"  ➔ [!] PDF 导出跳过或异常: {e}")
                pdf_file = None

        if verbose:
            print("\n" + "="*70)
            print(f"✅ 诊断报告生成完成并交付！已保存双格式版本:")
            print(f"   • Markdown 研报: {report_file}")
            if pdf_file:
                print(f"   • 机构级 PDF 研报: {pdf_file}")
            print("="*70 + "\n")

        return {
            "stock_code": stock_code,
            "stock_name": stock_name,
            "report_path": report_file,
            "pdf_path": pdf_file,
            "report_content": raw_report,
            "report_markdown": raw_report,
            "fact_dict": fact_dict,
            "verification": verify_res,
            "radar_results": radar_results,
            "active_moves": active_moves
        }

    def _perform_tool_calling(self, fact_dict: dict, radar_results: dict, verbose: bool = False) -> list:
        """
        基于模型决策结合 ExpertRadar 先验进行 Tool Calling
        """
        active_moves = []
        
        # 1. 直接将雷达命中的硬核与陷阱规则映射为执行动作
        for m in radar_results.get("tier1_hard_gating", []):
            mid = m["move_id"]
            if mid == "Move_6.1":
                active_moves.append(execute_move_tool("analyze_dividend_crowding_peak", {}, fact_dict))
            elif mid == "Move_8.1":
                active_moves.append(execute_move_tool("analyze_top_divergence_breakout_trap", {}, fact_dict))
            elif mid == "Move_1.3":
                active_moves.append(execute_move_tool("analyze_fixed_asset_depreciation_flood", {}, fact_dict))
            elif mid == "Move_3.2":
                active_moves.append(execute_move_tool("analyze_cyclical_turnaround_inflection", {}, fact_dict))
            elif mid == "Move_8.4A":
                active_moves.append(execute_move_tool("analyze_chip_resistance_breakdown", {}, fact_dict))

        for t in radar_results.get("tier3_trap_warnings", []):
            tid = t["move_id"]
            if tid == "Move_8.2":
                active_moves.append(execute_move_tool("trap_breakout_catcher", {}, fact_dict))
            elif tid == "Move_8.4B":
                active_moves.append(execute_move_tool("trap_second_fake_rebound", {}, fact_dict))

        for h in radar_results.get("tier2_llm_hypotheses", []):
            active_moves.append(execute_move_tool("analyze_financial_statement_divergence", {
                "divergence_type": h["move_id"],
                "detail_findings": h["hypothesis_prompt"]
            }, fact_dict))

        if not active_moves:
            active_moves.append(execute_move_tool("analyze_general_channel", {}, fact_dict))

        return active_moves

    def run_three_pool(
        self, holdings=(), watchlist=(), candidate_pool=None, *, target_date=None, as_of=None, edition=None,
        user_profile=None, quiz_answers=None, ablation_mode="A3", report_style="concise",
        discover_top_k=3, diversify_discovery: bool = True, news_mode="auto", verbose=True,
    ):
        """Run once per distinct code. Injected M1 snapshots need no market backend or LLM.

        A candidate catalog can supply the evidence for holdings/watchlist codes too.
        When omitted, the universe is the local quote data (or a dated JSON market snapshot).
        """
        if report_style not in {"full", "concise"} or ablation_mode not in SUPPORTED_ABLATION_MODES:
            raise ValueError("无效的 report_style 或 ablation_mode")
        if type(discover_top_k) is not int or discover_top_k < 0:
            raise ValueError("discover_top_k 须为非负整数")
        if not isinstance(diversify_discovery, bool):
            raise ValueError("diversify_discovery 须为布尔值")
        if target_date is None and as_of is None and edition is None:
            as_of = datetime.now(timezone.utc)
        cutoff = resolve_analysis_cutoff(target_date, as_of, edition)
        profile = resolve_user_profile(user_profile, quiz_answers)
        held, watched = _pool_inputs(holdings), _pool_inputs(watchlist)
        candidates = _pool_inputs(candidate_pool)
        supplied = {_input_code(item): item for item in [*candidates, *watched, *held] if isinstance(item, dict)}
        mode = "A3" if ablation_mode == "legacy" else ablation_mode
        market_cache = _load_portable_market(cutoff) if (
            any(not isinstance(item, dict) and _input_code(item) not in supplied for item in held + watched + candidates)
            or (candidate_pool is None and discover_top_k)
        ) else {}
        if candidate_pool is None and discover_top_k:
            try:
                market = get_kline_df()
                known = market.loc[market["date"].astype(str).str[:10] <= cutoff.market_bar_date, "code"]
                candidates = sorted({_input_code(code) for code in known.unique()})
            except (FileNotFoundError, ImportError) as exc:
                if not market_cache:
                    raise ValueError(f"{cutoff.requested_date} 缺少候选行情。可用 --snapshot-file 指定该日股票快照。") from exc
                candidates = sorted(market_cache)

        def snapshot(item):
            code = _input_code(item)
            if code not in supplied:
                if code in market_cache:
                    fact = {**market_cache[code], "cutoff": cutoff.to_dict()}
                else:
                    try:
                        fact = build_ground_truth_fact(code, target_date=cutoff.requested_date, cutoff=cutoff.to_dict())
                    except (ImportError, FileNotFoundError) as exc:
                        raise ValueError(f"{code} 缺少 {cutoff.requested_date} 的行情，请提供该日股票快照。") from exc
                    if "kline_rows" not in fact:
                        fact["kline_rows"] = [r for r in _event_window_rows(code)
                                              if str(r["date"])[:10] <= cutoff.market_bar_date]
                if not any(key in fact for key in ("news", "news_snapshot", "announcements")):
                    _populate_news(fact, code, cutoff, mode, news_mode, None)
                supplied[code] = fact
            return _pool_ablation(supplied[code], mode, news_mode)

        analysis = analyze_three_pools(
            [snapshot(item) for item in held], [snapshot(item) for item in watched],
            [snapshot(item) for item in candidates] if discover_top_k else [],
            target_date=cutoff.requested_date, as_of=cutoff.as_of, edition=cutoff.edition,
            user_profile=profile, discover_top_k=discover_top_k, diversify_discovery=diversify_discovery,
        )
        analysis["report_style"] = report_style
        markdown = render_three_pool_brief(analysis, report_style=report_style)
        verification = verify_portfolio_brief(markdown, analysis)
        if not verification["passed"]:
            raise ValueError("三池速览核验失败：" + "、".join(verification["errors"]))
        directory = Path(__file__).resolve().parent / "reports"
        suffix = "_full" if report_style == "full" else ""
        if not diversify_discovery:
            suffix += "_profile_only"
        path = directory / f"three_pool_{cutoff.requested_date}_{cutoff.edition}{suffix}.md"
        _write_brief(path, markdown)
        if verbose:
            print(f"三池速览已生成：{path}")
        return {**analysis, "report_content": markdown, "report_markdown": markdown,
                "report_path": str(path), "summary_path": str(path), "verification": verification}

    def run_batch(
        self,
        stock_codes: list,
        target_date: str = "2025-12-31",
        news_mode: str = "auto",
        verbose: bool = True,
        *,
        user_profile=None,
        report_style="full",
        as_of=None, edition=None, ablation_mode="legacy",
    ) -> Dict[str, Any]:
        """
        批量流水线生成多标的研报并聚合输出横向对比总览仪表盘 (batch_summary.md)
        """
        out_dir = os.path.join(os.path.dirname(__file__), "reports")
        os.makedirs(out_dir, exist_ok=True)
        results = []
        
        print("\n" + "="*80)
        print(f"📊 [MetricLens Batch Pipeline] 启动多标的投研分析矩阵: 共 {len(stock_codes)} 只核心成分股")
        print("="*80)
        profile_args = {"user_profile": user_profile} if user_profile is not None else {}
        
        run_options = dict(profile_args)
        if as_of is not None:
            run_options["as_of"] = as_of
        if edition is not None:
            run_options["edition"] = edition
        if ablation_mode != "legacy":
            run_options["ablation_mode"] = ablation_mode
        if report_style != "full":
            run_options["report_style"] = report_style
        for idx, code in enumerate(stock_codes):
            print(f"\n>>> 处理标的 [{idx+1}/{len(stock_codes)}]: {code}...")
            try:
                res = self.run(user_query=code, target_date=target_date, news_mode=news_mode, verbose=False,
                               **run_options)
                results.append(res)
                print(f"    ✓ {res['stock_name']} ({res['stock_code']}) 研报生成完毕 | NFR保真率: {res['verification']['nfr_faithfulness_rate_pct']:.1f}%")
            except Exception as e:
                print(f"    ✗ 标的 {code} 处理异常: {e}")

        # 构建横向对比 Markdown 仪表盘
        summary_rows = []
        for r in results:
            c = r["stock_code"]
            n = r["stock_name"]
            f = r["fact_dict"]
            t = f.get("technical_metrics", {})
            b = f.get("fundamental_metrics", {})
            v = r["verification"]
            ind = f.get("business_profile", {}).get("industry", "A股核心成分股")
            
            close_p = t.get("close") or 0.0
            psup = t.get("support_resistance", {}).get("p_support") or 0.0
            status = "PASS" if v["verdict_V_R_M"] == 1 else "FAIL"
            buffer_pct = ((close_p - psup) / close_p * 100) if close_p > 0 else 0.0
            
            stem = f"report_{c}_concise" if report_style == "concise" else f"report_{c}"
            summary_rows.append(
                f"| **{n}** (`{c}`) | {ind} | `{close_p:.2f}` 元 | 支撑 `{psup:.2f}` (`+{buffer_pct:.2f}%`) | ROE `{b.get('dupont_roe_pct', 'N/A')}%` | 负债率 `{b.get('debt_ratio_pct', 'N/A')}%` | `{v['nfr_faithfulness_rate_pct']:.1f}%` ({status}) | [MD]({stem}.md) / [PDF]({stem}.pdf) |"
            )

        passed_count = sum(r["verification"]["verdict_V_R_M"] == 1 for r in results)
        pass_rate = 100 * passed_count / len(stock_codes) if stock_codes else 0.0
        disclaimer_count = sum(
            r["verification"].get("structure", {}).get("has_compliance_disclaimer", False) for r in results
        )
        disclaimer_rate = 100 * disclaimer_count / len(results) if results else 0.0
        summary_md = f"""# 【MetricLens 批量投研诊断总览矩阵】
> **生成时间**：基准分析日 `{target_date}` | **评测样本池**：中证800核心代表性样本 (`{len(results)}` 标的)  
> **数据底座**：上交所题二标准·中证800无幻觉真实底座 $M(s,t)$ | **核验规则**：数值保真率至少 90%，并通过合规与结构核验

---

## 一、 标的横向比价与指标对比表

| 标的证券 | 所属申万细分行业 | 最新收盘价 | 阶段防守底线 (缓冲垫) | 加权 ROE | 资产负债率 | 事实保真率 NFR | 交付文档直达 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
""" + "\n".join(summary_rows) + f"""

---

## 二、 批量质控与合规审查概况

- **全样本测试通过率**：`{passed_count} / {len(stock_codes)}` ({pass_rate:.1f}%)
- **全样本平均 NFR 事实保真率**：`{sum(r['verification']['nfr_faithfulness_rate_pct'] for r in results)/len(results) if results else 0.0:.1f}%`
- **合规免责覆盖率**：`{disclaimer_rate:.1f}%`

*本报告由 MetricLens 智能投研系统自动汇总生成。*
"""
        summary_file = os.path.join(out_dir, "batch_summary.md")
        with open(summary_file, "w", encoding="utf-8") as f:
            f.write(summary_md)

        summary_pdf = os.path.join(out_dir, "batch_summary.pdf")
        try:
            convert_markdown_to_pdf(summary_md, summary_pdf, base_dir=out_dir)
        except Exception as e:
            summary_pdf = None

        print("\n" + "="*80)
        print(f"🎉 批量投研分析完成！总览仪表盘已导出:")
        print(f"   • Markdown 矩阵: {summary_file}")
        if summary_pdf:
            print(f"   • 出版级 PDF 矩阵: {summary_pdf}")
        print("="*80 + "\n")

        return {"results": results, "summary_path": summary_file, "summary_pdf": summary_pdf}

def main():
    parser = argparse.ArgumentParser(description="MetricLens 个股智能分析系统主程序")
    parser.add_argument("query", nargs="?", default=None, help="待分析股票代码或名称 (例如: 600519, 茅台)")
    parser.add_argument("--code", default=None, help="股票代码 (例如: 600519)")
    parser.add_argument("--batch", default=None, help="批量分析股票列表 (逗号分隔如 '600519,300750,601398' 或预设 'core5')")
    parser.add_argument("--date", default=None, help="基准分析日期 (YYYY-MM-DD)")
    parser.add_argument("--model", default=DEFAULT_LLM_MODEL, help="主力大模型名称")
    parser.add_argument("--base-url", default=DEFAULT_LLM_BASE_URL, help="大模型服务 API Base URL")
    parser.add_argument("--news-mode", choices=["auto", "realtime", "historical", "none"], default="auto", 
                        help="资讯模式: auto, realtime, historical, none")
    parser.add_argument("--holdings", help="持仓池，逗号分隔的股票代码")
    parser.add_argument("--watchlist", help="自选池，逗号分隔的股票代码")
    parser.add_argument("--discover", type=int, default=0, metavar="K", help="筛选 K 只新观察标的，默认关闭")
    parser.add_argument("--no-diversify-discovery", dest="diversify_discovery", action="store_false",
                        help="新观察股仅按画像契合分排序，用于与默认持仓分散度加权对照")
    parser.add_argument("--snapshot-file", help="三池的已截止股票事实快照 JSON，可作为离线候选池")
    parser.add_argument("--report-style", choices=("full", "concise"), help="单股默认 full，三池默认 concise")
    parser.add_argument("--as-of", help="上海时间，如 2025-12-31T21:00")
    parser.add_argument("--edition", choices=("close", "evening", "legacy_day"))
    parser.add_argument("--ablation-mode", choices=SUPPORTED_ABLATION_MODES)
    profile_options = parser.add_mutually_exclusive_group()
    presets = "、 ".join(f"{profile.name}（{profile.profile_id}）" for profile in PRESET_PROFILES.values())
    profile_options.add_argument(
        "--profile", help=f"按英文 ID 或中文名选择画像。{presets}。"
                          "也支持风险简称 conservative / 保守、balanced / 平衡、aggressive / 激进。",
    )
    profile_options.add_argument("--quiz", action="store_true", help="先完成 8 题性格与投资情境测评，再生成报告")
    args = parser.parse_args()
    try:
        profile = run_interactive_quiz() if args.quiz else resolve_user_profile(args.profile)
    except (ValueError, EOFError) as exc:
        parser.error(str(exc) or "问卷提前结束，请重新运行 --quiz 完成八道题")
    profile_args = {"user_profile": profile} if profile is not None else {}

    pipeline = MetricLensPipeline(model_name=args.model, base_url=args.base_url)

    pool_mode = (any(v is not None for v in (args.holdings, args.watchlist, args.snapshot_file))
                 or args.discover != 0 or not args.diversify_discovery)
    if args.discover < 0:
        parser.error("--discover 须为非负整数")
    if pool_mode and (args.batch or args.code or args.query):
        parser.error("三池参数须单独使用，与 --batch、--code 或单股查询冲突")
    date = args.date or (None if args.as_of else "2025-12-31")
    options = {k: v for k, v in (("as_of", args.as_of), ("edition", args.edition),
               ("ablation_mode", args.ablation_mode), ("report_style", args.report_style)) if v is not None}
    if pool_mode:
        candidates = None
        try:
            if args.snapshot_file:
                with open(args.snapshot_file, encoding="utf-8") as source:
                    payload = json.load(source)
                candidates = payload.get("stocks", payload) if isinstance(payload, dict) else payload
                if isinstance(payload, dict) and payload.get("as_of"):
                    requested = resolve_analysis_cutoff(args.date, args.as_of or (
                        payload["as_of"] if not args.date and not args.edition else None), args.edition)
                    captured, _ = parse_timestamp(payload["as_of"])
                    if captured is None or captured > requested.as_of or captured.date().isoformat() != requested.requested_date:
                        raise ValueError("快照时点与所请求的分析时点不匹配")
                    options["as_of"] = requested.as_of.isoformat()
            pipeline.run_three_pool(_pool_inputs(args.holdings), _pool_inputs(args.watchlist),
                                    candidate_pool=candidates, target_date=args.date,
                                    discover_top_k=args.discover, diversify_discovery=args.diversify_discovery,
                                    news_mode=args.news_mode,
                                    **{"report_style": "concise", **options, **profile_args})
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
    elif args.batch:
        if args.batch in ("core5", "top5"):
            batch_codes = ["600519", "300750", "601398", "002594", "600030"]
        else:
            batch_codes = [c.strip() for c in args.batch.split(",") if c.strip()]
        pipeline.run_batch(batch_codes, target_date=date, news_mode=args.news_mode, **options, **profile_args)
    else:
        target_query = args.code or args.query or "600519"
        pipeline.run(user_query=target_query, target_date=date or "2025-12-31", news_mode=args.news_mode, **options, **profile_args)

if __name__ == "__main__":
    main()
