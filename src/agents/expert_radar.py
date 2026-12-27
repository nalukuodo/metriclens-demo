"""
专家分析模式规则雷达 (Expert Moves Radar) - src/agents/expert_radar.py
将全样本量化检验与统计学审计（Wilcoxon + 5% 缩尾均值）实证通过的核心模式封装为多层防御与线索雷达：
1. 第一梯队 (Tier 1): 硬规则。技术形态在最近 20 个交易日内回看，仅基准日仍成立时进入硬规则。
2. 第三梯队 (Tier 3): 经典陷阱拦截器。同样只在基准日仍成立时拦截。
3. 第二梯队 (Tier 2): 财报同比由上年同期科目计算；近失、已解除信号和状态指标单独列出。
"""

from __future__ import annotations

import os
import json
import argparse
from typing import Dict, Any, List, Optional

from analysis_clock import parse_timestamp
from config.pipeline_config import resolve_data_dir
from user_profile import format_profile_guidance

try:
    import pandas as pd
    import numpy as np
except ModuleNotFoundError as exc:
    if exc.name not in {"pandas", "numpy"}:
        raise
    pd = None

LOOKBACK_BARS = 20
DIVIDEND_INDUSTRY_KEYS = ("银行", "煤炭", "公用事业")
_CLOCK_GATES = {
    "UNPRICED_POST_CLOSE_SHOCK": "盘后重大公告尚无可观察的交易反应",
    "TRADING_RESTRICTED_EVENT": "涨跌停封板或停牌限制可成交性",
}
_NEWS_TRAPS = {
    "P0_NEGATIVE_LOW_VOL_BOUNCE": "仅凭缩量反弹判断重大利空的风险已经解除",
    "P0_POSITIVE_LOW_VOL_PULLBACK": "仅凭缩量回撤判断重大利好已经失效",
}


def _num(value) -> Optional[float]:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except TypeError:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _yoy_pct(curr, prev) -> Optional[float]:
    current = _num(curr)
    previous = _num(prev)
    if current is None or previous is None or abs(previous) < 1e-6:
        return None
    return (current - previous) / abs(previous) * 100.0


def _pick(row, *keys) -> Optional[float]:
    if row is None:
        return None
    index = getattr(row, "index", None)
    for key in keys:
        if index is not None and key not in index:
            continue
        value = _num(row.get(key) if hasattr(row, "get") else row[key])
        if value is not None:
            return value
    return None


def _is_dividend_industry(industry: str) -> bool:
    text = industry or ""
    return any(key in text for key in DIVIDEND_INDUSTRY_KEYS)


def _is_leverage_exempt(industry: str) -> bool:
    text = industry or ""
    return ("银行" in text) or ("保险" in text)

class ExpertRadar:
    """
    专家模式规则雷达：
    输入标的代码及基准分析日，自动关联行情 K 线与最新披露财报，
    执行分层模式扫描，输出结构化判决字典与大模型多空辩论上下文。
    """
    def __init__(self, data_root: Optional[str] = None):
        if data_root is None:
            self.data_dir = resolve_data_dir()
        else:
            root = os.path.abspath(data_root)
            nested = os.path.join(root, "data")
            if os.path.exists(os.path.join(root, "csi800_2023_2025_kline.parquet")) or os.path.basename(root) == "data":
                self.data_dir = root
            elif os.path.isdir(nested):
                self.data_dir = nested
            else:
                self.data_dir = root

        kline_3y = os.path.join(self.data_dir, "csi800_2023_2025_kline.parquet")
        kline_1y = os.path.join(self.data_dir, "csi800_2025_kline.parquet")
        self.kline_file = kline_3y if os.path.exists(kline_3y) else kline_1y
        self.fin_dir = os.path.join(self.data_dir, "financial")
        self.profiles_path = os.path.join(self.data_dir, "stock_profiles.json")
        self._kline_df = None
        self._profiles = None

    def _load_kline(self, stock_code: str) -> pd.DataFrame:
        """按需加载指定股票的历史日 K 线"""
        stock_code = str(stock_code).zfill(6)
        if self._kline_df is None:
            if not os.path.exists(self.kline_file):
                return pd.DataFrame()
            self._kline_df = pd.read_parquet(self.kline_file)
            self._kline_df['code'] = self._kline_df['code'].astype(str).str.zfill(6)
            self._kline_df['date'] = pd.to_datetime(self._kline_df['date'])

        sub = self._kline_df[self._kline_df['code'] == stock_code].copy()
        sub = sub.sort_values('date').reset_index(drop=True)
        return sub

    def _load_financials(self, stock_code: str) -> pd.DataFrame:
        """加载该标的已落盘的财务报表并按公告披露日 NOTICE_DATE 对齐"""
        stock_code = str(stock_code).zfill(6)
        f_bs = os.path.join(self.fin_dir, f"{stock_code}_balance_sheet.parquet")
        f_pr = os.path.join(self.fin_dir, f"{stock_code}_profit_sheet.parquet")
        f_cf = os.path.join(self.fin_dir, f"{stock_code}_cash_flow.parquet")

        if not (os.path.exists(f_bs) and os.path.exists(f_pr)):
            return pd.DataFrame()

        try:
            df_bs = pd.read_parquet(f_bs)
            df_pr = pd.read_parquet(f_pr)
            df_cf = pd.read_parquet(f_cf) if os.path.exists(f_cf) else pd.DataFrame()
        except Exception:
            return pd.DataFrame()

        if df_bs.empty or df_pr.empty:
            return pd.DataFrame()

        df_bs['REPORT_DATE'] = pd.to_datetime(df_bs['REPORT_DATE'])
        df_pr['REPORT_DATE'] = pd.to_datetime(df_pr['REPORT_DATE'])
        if 'NOTICE_DATE' in df_bs.columns:
            df_bs['NOTICE_DATE'] = pd.to_datetime(df_bs['NOTICE_DATE'])

        m = pd.merge(df_bs, df_pr, on='REPORT_DATE', suffixes=('', '_pr'))
        if not df_cf.empty and 'REPORT_DATE' in df_cf.columns:
            df_cf['REPORT_DATE'] = pd.to_datetime(df_cf['REPORT_DATE'])
            m = pd.merge(m, df_cf, on='REPORT_DATE', suffixes=('', '_cf'))

        m = m.sort_values('REPORT_DATE').reset_index(drop=True)
        return m

    def _industry_of(self, stock_code: str) -> str:
        if self._profiles is None:
            self._profiles = {}
            if os.path.exists(self.profiles_path):
                try:
                    with open(self.profiles_path, "r", encoding="utf-8") as handle:
                        self._profiles = json.load(handle)
                except Exception:
                    self._profiles = {}
        record = self._profiles.get(str(stock_code).zfill(6), {})
        return str(record.get("industry") or "")

    @staticmethod
    def _prior_year_row(frame: pd.DataFrame, report_date):
        if frame is None or frame.empty or report_date is None or pd.isna(report_date):
            return None
        target = pd.Timestamp(report_date) - pd.DateOffset(years=1)
        exact = frame[frame["REPORT_DATE"] == target]
        if not exact.empty:
            return exact.iloc[-1]
        same_month = frame[
            (frame["REPORT_DATE"].dt.year == target.year)
            & (frame["REPORT_DATE"].dt.month == target.month)
        ]
        if same_month.empty:
            return None
        return same_month.iloc[-1]

    def _place_latest(self, indexes: List[int], dates, last_index: int, active: list, cleared: list, build):
        if not indexes:
            return
        hit = indexes[-1]
        payload = build(hit)
        payload["trigger_date"] = str(dates[hit])
        if hit == last_index:
            active.append(payload)
            return
        payload["status"] = "CLEARED"
        payload["guidance"] = f"近20日曾触发（{dates[hit]}），当前已解除。" + payload.get("guidance", "")
        cleared.append(payload)

    def _scan_price_volume(self, k_window: pd.DataFrame, results: Dict[str, Any]) -> None:
        """最近 20 个交易日回看。基准日仍成立才进硬规则或陷阱，更早的命中记为已解除。"""
        if k_window is None or len(k_window) < 60:
            return
        dates = pd.to_datetime(k_window["date"]).dt.strftime("%Y-%m-%d").tolist()
        close = k_window["close"].to_numpy(dtype=float)
        high = k_window["high"].to_numpy(dtype=float)
        low = k_window["low"].to_numpy(dtype=float)
        open_ = k_window["open"].to_numpy(dtype=float)
        volume = k_window["volume"].to_numpy(dtype=float)
        count = len(close)
        ma20_volume = pd.Series(volume).rolling(20).mean().to_numpy()
        ma20_close = pd.Series(close).rolling(20).mean().to_numpy()
        std20 = pd.Series(close).rolling(20).std().to_numpy()
        upper = ma20_close + 2.0 * std20
        lower = ma20_close - 2.0 * std20
        ma5 = pd.Series(close).rolling(5).mean().to_numpy()

        hits_81, near_81 = [], []
        hits_82, hits_84a, hits_84b, near_84 = [], [], [], []
        start = max(60, count - LOOKBACK_BARS)
        for i in range(start, count):
            is_high = close[i] >= np.max(close[i - 60:i])
            peak_slice = volume[max(0, i - 60):max(1, i - 5)]
            peak = np.max(peak_slice) if len(peak_slice) else volume[i]
            vol_div = volume[i] < peak * 0.75
            shadow = (high[i] - max(close[i], open_[i])) / close[i] if close[i] else 0.0
            shadow_ok = shadow > 0.015
            passed = [name for name, ok in (
                ("创60日新高", is_high),
                ("量能低于前高75%", vol_div),
                ("上影线超过收盘价1.5%", shadow_ok),
            ) if ok]
            failed = [name for name, ok in (
                ("创60日新高", is_high),
                ("量能低于前高75%", vol_div),
                ("上影线超过收盘价1.5%", shadow_ok),
            ) if not ok]
            if len(passed) == 3:
                hits_81.append(i)
            elif len(passed) == 2:
                near_81.append((i, passed, failed, shadow))

            if i >= 1 and np.isfinite(upper[i - 1]) and np.isfinite(ma20_close[i - 1]) and ma20_close[i - 1] > 0:
                bandwidth = (upper[i - 1] - lower[i - 1]) / ma20_close[i - 1]
                price_break = close[i] > upper[i - 1]
                vol_break = np.isfinite(ma20_volume[i]) and volume[i] > 1.8 * ma20_volume[i]
                if bandwidth < 0.12 and price_break and vol_break:
                    hits_82.append((i, bandwidth, upper[i - 1]))

            i0 = i - 1
            history = close[max(0, i0 - 120):i0]
            if len(history) >= 20 and np.isfinite(ma20_volume[i0]):
                at_resistance = close[i0] >= np.percentile(history, 80)
                long_shadow = (high[i0] - close[i0]) > 0.02 * close[i0]
                heavy_volume = volume[i0] > 1.5 * ma20_volume[i0]
                weak_close = close[i0] <= open_[i0] * 1.005
                if at_resistance and long_shadow and heavy_volume and weak_close:
                    broke = (close[i] < low[i0]) or (np.isfinite(ma5[i]) and close[i] < ma5[i])
                    if broke:
                        hits_84a.append((i, i0))
                    else:
                        near_84.append((i, i0))
                if at_resistance and long_shadow and heavy_volume:
                    body_top = max(open_[i0], close[i0])
                    shadow_mid = body_top + 0.5 * (high[i0] - body_top)
                    if close[i] >= shadow_mid and np.isfinite(ma20_volume[i]) and volume[i] > ma20_volume[i]:
                        hits_84b.append((i, shadow_mid))

        self._place_latest(
            hits_81, dates, count - 1, results["tier1_hard_gating"], results["recent_cleared"],
            lambda i: {
                "move_id": "Move_8.1",
                "name": "高位量价顶背离与假突破诱多",
                "posture": "SHORT",
                "action": "VETO_OR_TIGHTEN_STOP",
                "evidence": "中位数超额 -1.75%, 避险胜率 56.6%, Wilcoxon Z=+2.498 (p=0.0125)",
                "metric_trigger": (
                    f"{dates[i]} 创60日新高({close[i]:.2f})，量能低于前高75%，"
                    f"上影线 {(high[i] - max(close[i], open_[i])) / close[i]:.2%}"
                ),
                "guidance": "主力拉高动能衰竭并出现滞涨抛压，观望者严禁追高，持仓者建议收紧动态止盈止损线。",
            },
        )
        if near_81 and not hits_81:
            i, passed, failed, shadow = near_81[-1]
            results["near_misses"].append({
                "move_id": "Move_8.1",
                "name": "高位量价顶背离近失",
                "trigger_date": dates[i],
                "metric_trigger": f"{dates[i]} 已满足{'、'.join(passed)}，未满足{'、'.join(failed)}（上影线 {shadow:.2%}）",
                "hypothesis_prompt": (
                    f"【条件近失 Move 8.1】{dates[i]} 三条里已满足{'、'.join(passed)}，"
                    f"尚未满足{'、'.join(failed)}。上影线为 {shadow:.2%}，硬规则门槛是 1.5%。"
                ),
            })

        self._place_latest(
            [item[0] for item in hits_82], dates, count - 1,
            results["tier3_trap_warnings"], results["recent_cleared"],
            lambda i, _hits=hits_82: {
                "move_id": "Move_8.2",
                "name": "传统收敛通道大阳线突破陷阱",
                "posture": "TRAP_WARNING",
                "risk_level": "CRITICAL",
                "evidence": "全样本测试 1,548 次，亏损率高达 62.1%，T+20 平均超额 -1.44% (t=-8.549, p=0.0000)",
                "metric_trigger": next(
                    f"{dates[idx]} 布林带宽 {bw:.3f} 且放量突破上轨 {close[idx]:.2f} > {band:.2f}"
                    for idx, bw, band in _hits if idx == i
                ),
                "guidance": "【高危拦截】这种放量大阳线突破之后回落的比例较高，不宜把单日突破当成趋势确认。",
            },
        )
        self._place_latest(
            [item[0] for item in hits_84a], dates, count - 1,
            results["tier1_hard_gating"], results["recent_cleared"],
            lambda i, _hits=hits_84a: {
                "move_id": "Move_8.4A",
                "name": "密集筹码峰滞涨破位确认 (真见顶)",
                "posture": "SHORT",
                "action": "HARD_EXIT_SIGNAL",
                "evidence": "中位数超额 -0.45%~-1.70%, 二阶破位过滤了 70% 假信号",
                "metric_trigger": next(
                    f"{dates[idx]} 收盘 {close[idx]:.2f} 跌破 {dates[i0]} 最低价 {low[i0]:.2f} 或 MA5 {ma5[idx]:.2f}"
                    for idx, i0 in _hits if idx == i
                ),
                "guidance": "二阶门禁判定确认形成真见顶，套牢盘阻力确立，持仓者宜果断降低风险敞口。",
            },
        )
        if near_84 and not hits_84a:
            i, i0 = near_84[-1]
            results["near_misses"].append({
                "move_id": "Move_8.4A",
                "name": "筹码峰长上影滞涨，尚未破位确认",
                "trigger_date": dates[i],
                "metric_trigger": f"{dates[i0]} 已现筹码峰放量长上影，{dates[i]} 尚未跌破前低或 MA5",
                "hypothesis_prompt": (
                    f"【条件近失 Move 8.4A】{dates[i0]} 触及筹码峰并放出长上影，"
                    f"{dates[i]} 收盘 {close[i]:.2f} 仍未跌破前低 {low[i0]:.2f} 或 MA5。"
                ),
            })
        self._place_latest(
            [item[0] for item in hits_84b], dates, count - 1,
            results["tier3_trap_warnings"], results["recent_cleared"],
            lambda i, _hits=hits_84b: {
                "move_id": "Move_8.4B",
                "name": "仙人指路假反包诱多陷阱",
                "posture": "TRAP_WARNING",
                "risk_level": "CRITICAL",
                "evidence": "实测胜率仅 31.7%，亏损率 68.3%，T+20 中位数暴亏 -7.00% (Wilcoxon p=0.0002)",
                "metric_trigger": next(
                    f"{dates[idx]} 放量反包站上上影线中枢 {mid:.2f}"
                    for idx, mid in _hits if idx == i
                ),
                "guidance": "【高危拦截】68.3% 的所谓仙人指路反包纯属主力二次拉高诱多出货，切勿盲目作为主升浪介入！",
            },
        )

    def _growth(self, row, prior, explicit_key: str, *level_keys) -> Optional[float]:
        computed = _yoy_pct(_pick(row, *level_keys), _pick(prior, *level_keys))
        if computed is not None:
            return computed
        if row is not None and explicit_key in getattr(row, "index", []):
            return _num(row[explicit_key])
        return None

    @staticmethod
    def _gross_margin(income, cost) -> Optional[float]:
        if income is None or cost is None or income <= 0:
            return None
        return (income - cost) / income * 100.0

    def _scan_fundamentals(self, df_fin: pd.DataFrame, df_k: pd.DataFrame, industry: str, target_dt, results: Dict[str, Any]) -> Optional[float]:
        """用同一报告月的上年同期计算同比。算不出就记缺失，不用 0 充数。"""
        if df_fin is None or df_fin.empty or "REPORT_DATE" not in df_fin.columns:
            return None
        work = df_fin.copy()
        if "NOTICE_DATE" in work.columns:
            work = work[work["NOTICE_DATE"].notna() & (work["NOTICE_DATE"] <= target_dt)]
        else:
            work = work[work["REPORT_DATE"] <= target_dt]
        if work.empty:
            return None
        work = work.sort_values("REPORT_DATE").reset_index(drop=True)
        row = work.iloc[-1]
        prior_year = self._prior_year_row(work, row["REPORT_DATE"])
        previous = work.iloc[-2] if len(work) >= 2 else None

        income = _pick(row, "TOTAL_OPERATE_INCOME", "OPERATE_INCOME")
        income_y = _pick(prior_year, "TOTAL_OPERATE_INCOME", "OPERATE_INCOME")
        cost = _pick(row, "OPERATE_COST")
        cost_y = _pick(prior_year, "OPERATE_COST")
        net_profit = _pick(row, "PARENT_NETPROFIT", "NETPROFIT")
        cfo = _pick(row, "NETCASH_OPERATE")
        rev_yoy = self._growth(row, prior_year, "TOTAL_OPERATE_INCOME_YOY", "TOTAL_OPERATE_INCOME", "OPERATE_INCOME")
        cost_yoy = self._growth(row, prior_year, "OPERATE_COST_YOY", "OPERATE_COST")
        np_yoy = self._growth(row, prior_year, "PARENT_NETPROFIT_YOY", "PARENT_NETPROFIT", "NETPROFIT")
        fixed_yoy = self._growth(row, prior_year, "FIXED_ASSET_YOY", "FIXED_ASSET", "FIXED_ASSETS")
        contract_yoy = self._growth(row, prior_year, "CONTRACT_LIAB_YOY", "CONTRACT_LIAB", "CONTRACT_LIABILITIES")
        ar_yoy = self._growth(
            row, prior_year, "ACCOUNTS_RECEIVABLE_YOY",
            "ACCOUNTS_RECE", "ACCOUNTS_RECEIVABLE", "NOTE_ACCOUNTS_RECEIVABLE",
        )
        margin = self._gross_margin(income, cost)
        margin_y = self._gross_margin(income_y, cost_y)

        assets = _pick(row, "TOTAL_ASSETS")
        liabilities = _pick(row, "TOTAL_LIABILITIES")
        debt_ratio = (liabilities / assets * 100.0) if assets and assets > 0 and liabilities is not None else None

        notice = row["NOTICE_DATE"] if "NOTICE_DATE" in row.index and pd.notna(row["NOTICE_DATE"]) else row["REPORT_DATE"]
        if np_yoy is not None and not df_k.empty:
            before_notice = df_k[df_k["date"] <= pd.Timestamp(notice)]
            if len(before_notice) >= 60:
                price_now = float(before_notice["close"].iloc[-1])
                price_past = float(before_notice["close"].iloc[-60])
                ret_60d = (price_now - price_past) / (price_past + 1e-9)
                if ret_60d > 0.25 and np_yoy < 5.0:
                    if _is_dividend_industry(industry):
                        results["tier1_hard_gating"].append({
                            "move_id": "Move_6.1",
                            "name": "红利资产拥挤度见顶与溢价利差收窄",
                            "posture": "SHORT",
                            "action": "VETO_OVERBOUGHT_DIVIDEND",
                            "trigger_date": str(pd.Timestamp(notice))[:10],
                            "evidence": "中位数超额 -2.49%, 避险胜率 58.1%, Wilcoxon Z=+2.437 (p=0.0148)",
                            "metric_trigger": f"净利润同比 {np_yoy:.1f}%，公告前60日涨幅 {ret_60d:.1%}，行业属于银行/煤炭/公用事业",
                            "guidance": "高股息防御资产在资金抱团后出现严重筹码拥挤，股息率性价比已收窄至极值，提防抱团解体与阴跌补跌。",
                        })
                    else:
                        results["tier2_llm_hypotheses"].append({
                            "move_id": "Move_Trend_Heat",
                            "name": "低增长叠加短期涨幅过大",
                            "hypothesis_prompt": (
                                f"【趋势线索】归母净利润同比 {np_yoy:.1f}%，公告前60日涨幅 {ret_60d:.1%}。"
                                f"所属行业「{industry or '未分类'}」不在银行、煤炭、公用事业，不按红利拥挤解释，按趋势过热跟踪。"
                            ),
                        })

        if fixed_yoy is not None and margin is not None and margin_y is not None and fixed_yoy > 20.0 and (margin_y - margin) > 2.0:
            results["tier1_hard_gating"].append({
                "move_id": "Move_1.3",
                "name": "重资产转固折旧洪峰与固定资产负杠杆",
                "posture": "SHORT",
                "action": "DEFENSIVE_VETO",
                "trigger_date": str(row["REPORT_DATE"])[:10],
                "evidence": "中位数超额 -1.24%, 避险胜率 55.5%, 稳健躲避利润侵蚀阴跌",
                "metric_trigger": f"固定资产同比 {fixed_yoy:.1f}%，毛利率 {margin:.1f}% ，较上年同期下降 {margin_y - margin:.1f} 个百分点",
                "guidance": "在建工程集中转固产生巨额刚性折旧，行业产能未能及时消化导致利润承压，观望者宜推迟左侧买入。",
            })

        deduct = _pick(row, "DEDUCT_PARENT_NETPROFIT")
        if deduct is None:
            deduct = net_profit
        prev_deduct = _pick(previous, "DEDUCT_PARENT_NETPROFIT")
        if prev_deduct is None:
            prev_deduct = _pick(previous, "PARENT_NETPROFIT", "NETPROFIT")
        if deduct is not None and prev_deduct is not None and deduct < -5e7 and deduct > prev_deduct:
            results["tier1_hard_gating"].append({
                "move_id": "Move_3.2",
                "name": "周期绝境大亏减亏与困境反转拐点",
                "posture": "LONG",
                "action": "ACCELERATION_OPPORTUNITY",
                "trigger_date": str(row["REPORT_DATE"])[:10],
                "evidence": "T+20 原始均值超额 +2.19%, 中位数超额 +1.02%, 看多胜率 54.0% (p=0.0559)",
                "metric_trigger": f"扣非净利润 {deduct / 1e8:.2f} 亿元，上一期 {prev_deduct / 1e8:.2f} 亿元，亏损收窄",
                "guidance": "符合大宗周期最差时刻已过的重估逻辑，观望者可列入右侧跟踪池。",
            })

        if (
            net_profit is not None and cfo is not None and ar_yoy is not None and rev_yoy is not None
            and net_profit > 1e7 and cfo < 0.4 * net_profit and (ar_yoy - rev_yoy) > 15.0
        ):
            results["tier2_llm_hypotheses"].append({
                "move_id": "Move_1.1",
                "name": "应收账款激增与经营现金流背离",
                "hypothesis_prompt": (
                    f"【多空辩论线索 Move 1.1】净利润 {net_profit / 1e8:.2f} 亿元，经营现金流 {cfo / 1e8:.2f} 亿元（不及净利润40%），"
                    f"应收账款同比 {ar_yoy:.1f}%，营业收入同比 {rev_yoy:.1f}%。"
                ),
            })

        if contract_yoy is not None and contract_yoy < -20.0:
            ar_text = f"应收账款同比 {ar_yoy:+.1f}%。" if ar_yoy is not None else "应收账款同比缺少上年同期科目，未纳入判断。"
            results["tier2_llm_hypotheses"].append({
                "move_id": "Move_2.1",
                "name": "合同负债蓄水池下滑",
                "hypothesis_prompt": (
                    f"【多空辩论线索 Move 2.1】合同负债较上年同期 {contract_yoy:.1f}%。{ar_text}"
                    "下游预收款收缩，需评估渠道蓄水池是否失效。"
                ),
            })

        margin_now = (net_profit / income * 100.0) if net_profit is not None and income and income > 0 else None
        net_profit_y = _pick(prior_year, "PARENT_NETPROFIT", "NETPROFIT")
        margin_then = (net_profit_y / income_y * 100.0) if net_profit_y is not None and income_y and income_y > 0 else None
        if (
            margin_now is not None and margin_then is not None and cost_yoy is not None and rev_yoy is not None
            and margin_then > 5.0 and (margin_then - margin_now) > 3.0 and cost_yoy > rev_yoy + 5.0
        ):
            results["tier2_llm_hypotheses"].append({
                "move_id": "Move_2.2",
                "name": "营业成本增速超越营收致净利率下滑",
                "hypothesis_prompt": (
                    f"【多空辩论线索 Move 2.2】营业成本同比 {cost_yoy:.1f}%，营业收入同比 {rev_yoy:.1f}%，"
                    f"净利率自 {margin_then:.1f}% 降至 {margin_now:.1f}%。"
                ),
            })

        if np_yoy is not None and margin is not None and margin_y is not None and np_yoy > 80.0 and margin <= margin_y - 0.5:
            results["tier2_llm_hypotheses"].append({
                "move_id": "Move_3.1",
                "name": "周期极峰净利暴增与毛利率回落",
                "hypothesis_prompt": (
                    f"【多空辩论线索 Move 3.1】归母净利润同比 {np_yoy:.1f}%，"
                    f"毛利率 {margin:.1f}% ，上年同期 {margin_y:.1f}%。"
                ),
            })
        return debt_ratio

    def _append_factor_clues(self, k_window: pd.DataFrame, industry: str, debt_ratio: Optional[float], results: Dict[str, Any]) -> None:
        if k_window is None or k_window.empty:
            return
        close = k_window["close"].astype(float)
        last = float(close.iloc[-1])
        span = float(close.max() - close.min())
        percentile = (last - float(close.min())) / (span + 1e-9) * 100.0
        returns = close.pct_change().dropna()
        volatility = float(returns.tail(60).std() * np.sqrt(250) * 100.0) if len(returns) >= 60 else None
        if percentile > 75.0:
            results["factor_clues"].append({
                "move_id": "Factor_Valuation",
                "name": "历史价格处于高分位",
                "metric_trigger": f"3年价格分位 {percentile:.2f}%",
                "hypothesis_prompt": (
                    f"【状态指标】3年价格历史分位为 {percentile:.2f}%，高于 75%。"
                    "这是该股自身近三年高低价区间中的位置，不是市盈率或市净率。"
                    "硬规则未触发时，仍需单独说明价格处于自身三年区间高位。"
                ),
            })
        if volatility is not None and volatility > 35.0:
            results["factor_clues"].append({
                "move_id": "Factor_Volatility",
                "name": "高波动博弈",
                "metric_trigger": f"60日年化波动率 {volatility:.2f}%",
                "hypothesis_prompt": (
                    f"【状态指标】60日年化波动率 {volatility:.2f}%，高于 35%。"
                    "这是高波动博弈，不是常规平稳波动。"
                ),
            })
        if debt_ratio is not None and debt_ratio > 70.0 and not _is_leverage_exempt(industry):
            results["factor_clues"].append({
                "move_id": "Factor_Leverage",
                "name": "高杠杆运行",
                "metric_trigger": f"资产负债率 {debt_ratio:.2f}%",
                "hypothesis_prompt": (
                    f"【状态指标】资产负债率 {debt_ratio:.2f}% 高于 70%。"
                    "该行业不适用银行杠杆豁免，需要关注偿债流动性。"
                ),
            })

    def _scan_news(self, results, conflicts, news_snapshot, wait_guidance, hold_guidance):
        news = news_snapshot.to_dict() if hasattr(news_snapshot, "to_dict") else (news_snapshot or {})
        events = {event["event_id"]: event for event in news.get("events", [])}
        summary = {}
        for direction, label in (("negative", "利空"), ("positive", "利好")):
            key = f"p0_{direction}_ids"
            event_ids = list(dict.fromkeys([
                *news.get(key, []),
                *(event_id for event_id, event in events.items() if direction in (
                    event.get("p0_directions") or ((event.get("direction"),) if event.get("priority") == "P0" else ())
                )),
            ]))
            summary[key] = event_ids
            if not event_ids:
                continue
            titles = "、".join(events.get(event_id, {}).get("title") or event_id for event_id in event_ids)
            name = f"P0 {label}必写"
            guidance = f"逐项说明{label}公告的已披露事实、对股价的可能影响和待确认条件。"
            results["tier1_hard_gating"].append({
                "move_id": f"P0_{direction.upper()}_MUST_WRITE",
                "name": name,
                "posture": "NEUTRAL",
                "metric_trigger": titles,
                "evidence": titles,
                "guidance": guidance,
                "action": guidance,
                "event_ids": event_ids,
            })
            wait_guidance.append(f"观察 P0 {label}（{titles}）披露后的量价与关键价位。")
            hold_guidance.append(f"复核 P0 {label}（{titles}）对持仓判断的影响及验证条件。")

        conclusions = []
        for item in conflicts or ():
            conflict = item.to_dict() if hasattr(item, "to_dict") else item
            kind = conflict["kind"]
            features = conflict.get("feature_summary") or {}
            claims = "。".join(conflict.get("required_claims") or [_CLOCK_GATES.get(kind, kind)])
            title = features.get("event_title")
            conclusion = f"{title}｜{claims}" if title else claims
            conclusions.append(conclusion)

            checks = conflict.get("next_checks") or ()
            invalidation = conflict.get("invalidation_conditions") or ()
            follow_up = "，".join(dict.fromkeys([*checks, *invalidation]))
            watcher = conflict.get("watcher_guidance") or follow_up
            holder = conflict.get("holder_guidance") or follow_up
            if watcher:
                wait_guidance.append(f"{conclusion}。{watcher}。")
            if holder:
                hold_guidance.append(f"{conclusion}。{holder}。")

            entry = {
                "move_id": kind,
                "name": _CLOCK_GATES.get(kind, claims),
                "metric_trigger": conclusion,
                "evidence": features.get("trading_restriction") or conclusion,
                "conflict_id": conflict.get("conflict_id"),
                "event_ids": conflict.get("event_ids", ()),
            }
            if kind in _CLOCK_GATES or conflict.get("clock_state") == "TRADING_RESTRICTED":
                guidance = "。".join(dict.fromkeys(filter(None, (claims, watcher, holder, follow_up))))
                results["tier1_hard_gating"].append({
                    **entry, "posture": "NEUTRAL", "action": guidance, "guidance": guidance,
                })

            hypothesis = "结合公告内容、同期行业与大盘表现、其他公告及量价变化，逐项检验可能的解释。"
            if conflict.get("confounded"):
                hypothesis += "同一窗口存在重叠事件，需要逐项核对披露先后和反应时段。"
            if follow_up:
                hypothesis += f"后续核验 {follow_up}。"
            results["tier2_llm_hypotheses"].append({
                **entry, "hypothesis_prompt": hypothesis, "next_checks": checks,
                "invalidation_conditions": invalidation,
            })

            forbidden = list(conflict.get("forbidden_inferences") or ())
            if kind in _NEWS_TRAPS:
                forbidden.append(_NEWS_TRAPS[kind])
            if conflict.get("direction") == "positive" and (
                kind == "UNPRICED_POST_CLOSE_SHOCK" or kind.startswith("P0_POSITIVE_")
            ):
                forbidden.append("仅凭利好后的高开确认趋势反转")
            if forbidden:
                results["tier3_trap_warnings"].append({
                    **entry, "guidance": "避免" + "、".join(dict.fromkeys(forbidden)) + "。",
                })

        summary["news_technical_conflicts"] = list(dict.fromkeys(conclusions))
        return summary

    def scan(
        self, stock_code: str, target_date: str = "2025-12-31", *, conflicts=None, news_snapshot=None,
        user_profile=None,
    ) -> Dict[str, Any]:
        """
        全量扫描指定标的在 target_date 当下的三层模式特征
        """
        stock_code = str(stock_code).zfill(6)
        has_news_input = conflicts is not None or news_snapshot is not None
        if conflicts is not None and user_profile is not None:
            conflicts = tuple(conflicts)

        results = {
            "stock_code": stock_code,
            "target_date": parse_timestamp(target_date)[0].date().isoformat(),
            "tier1_hard_gating": [],
            "tier3_trap_warnings": [],
            "tier2_llm_hypotheses": [],
            "recent_cleared": [],
            "near_misses": [],
            "factor_clues": [],
            "radar_summary": {}
        }

        missing_data = None
        if pd is not None:
            target_dt = pd.Timestamp(target_date)
            try:
                df_k = self._load_kline(stock_code)
            except ImportError:
                if not has_news_input and user_profile is None:
                    raise
                df_k = pd.DataFrame()
            df_fin = self._load_financials(stock_code)
            industry = self._industry_of(stock_code)
            k_window = df_k[df_k["date"] <= target_dt].copy() if not df_k.empty else df_k
            self._scan_price_volume(k_window, results)
            debt_ratio = self._scan_fundamentals(df_fin, k_window, industry, target_dt, results)
            if df_fin.empty:
                missing_data = (
                    "缺少三大报表",
                    "【数据缺口】未找到 data/financial 下该股票的资产负债表、利润表与现金流量表。"
                    "合同负债、固定资产同比和红利行业规则本次没有参与扫描。",
                )
        elif has_news_input or user_profile is not None:
            missing_data = ("缺少 pandas 或 numpy", "日线与财报模式未参与扫描。")
        else:
            raise ImportError("ExpertRadar 的日线与财报扫描需要 pandas 和 numpy")

        if missing_data:
            results["factor_clues"].append({
                "move_id": "Factor_Financial_Missing",
                "name": "财务模式未扫描",
                "metric_trigger": missing_data[0],
                "hypothesis_prompt": missing_data[1],
            })
        if pd is not None:
            self._append_factor_clues(k_window, industry, debt_ratio, results)

        # -------------------------------------------------------------
        # 3. 统计汇总与双视角指引合成
        # -------------------------------------------------------------
        tier1 = results["tier1_hard_gating"]
        traps = results["tier3_trap_warnings"]
        tier2 = results["tier2_llm_hypotheses"]

        bear_count = sum(1 for m in tier1 if m["posture"] == "SHORT")
        bull_count = sum(1 for m in tier1 if m["posture"] == "LONG")
        trap_count = len(traps)

        final_posture = "NEUTRAL"
        if bear_count > 0 or trap_count > 0:
            final_posture = "DEFENSIVE"
        elif bull_count > 0 and bear_count == 0:
            final_posture = "OFFENSIVE"

        # 双视角指导生成
        wait_guidance = []
        hold_guidance = []

        if trap_count > 0:
            trap_names = "、".join([t["name"] for t in traps])
            wait_guidance.append(f"触发高危拦截规则（{trap_names}），严禁受盘面大阳线或反包诱导冲动追高！")
            hold_guidance.append(f"处于高危形态窗口，谨防诱多拉高出货，建议依托成本线或均线设立止损。")

        for m in tier1:
            if m["posture"] == "SHORT":
                wait_guidance.append(f"硬核防线拦截（{m['name']}）：暂缓左侧建仓，等待右侧风险释放完毕。")
                hold_guidance.append(f"硬核防线预警（{m['name']}）：建议严格执行止盈止损计划，下调风险敞口。")
            elif m["posture"] == "LONG":
                wait_guidance.append(f"进攻模式确认（{m['name']}）：基本面/反转共振，可纳入右侧关注池分批布局。")
                hold_guidance.append(f"持有信心加分（{m['name']}）：困境减亏确立，可保持底仓并动态跟踪。")

        news_summary = self._scan_news(results, conflicts, news_snapshot, wait_guidance, hold_guidance) if has_news_input else {}
        if not wait_guidance:
            wait_guidance.append("规则雷达未检测到第一梯队极端单向信号，继续跟踪价格位置与技术指标。")
        if not hold_guidance:
            hold_guidance.append("规则雷达未触发一票否决避险规则，维持既有持仓风控纪律。")

        dual_guidance = {"wait_and_see": " ".join(wait_guidance), "holding": " ".join(hold_guidance)}
        if user_profile is not None:
            profile_guidance = format_profile_guidance(
                user_profile, conflicts, p0_negative=bool(news_summary.get("p0_negative_ids")),
            )
            gates = " ".join(profile_guidance["risk_constraints"].values())
            for key, calibration in (("wait_and_see", "watcher_calibration"), ("holding", "holder_calibration")):
                dual_guidance[key] += " " + " ".join(filter(None, (
                    "画像适配（" + profile_guidance["profile_summary"] + "）",
                    gates, profile_guidance[calibration], profile_guidance["conflict_bias"],
                )))
            dual_guidance["profile_guidance"] = profile_guidance

        results["radar_summary"] = {
            "bearish_signals_count": bear_count,
            "bullish_signals_count": bull_count,
            "traps_count": len(traps),
            "hypotheses_count": len(tier2),
            "near_miss_count": len(results["near_misses"]),
            "cleared_count": len(results["recent_cleared"]),
            "factor_clue_count": len(results["factor_clues"]),
            "final_posture": final_posture,
            **news_summary,
            "dual_perspective_guidance": dual_guidance
        }

        return results

def main():
    parser = argparse.ArgumentParser(description="专家分析模式规则雷达 (Expert Radar) CLI")
    parser.add_argument("--code", default="600519", help="股票代码 (如 600519, 000001)")
    parser.add_argument("--date", default="2025-12-31", help="基准分析日 (YYYY-MM-DD)")
    args = parser.parse_args()

    radar = ExpertRadar()
    report = radar.scan(args.code, args.date)

    print("=" * 70)
    print(f"🎯 [Expert Radar 专家规则雷达扫描] 标的: {report['stock_code']} | 基准日: {report['target_date']}")
    print("=" * 70)
    
    summary = report["radar_summary"]
    print(
        f"\n📊 汇总态势: {summary['final_posture']} "
        f"(看空避险: {summary['bearish_signals_count']}, 看多进攻: {summary['bullish_signals_count']}, "
        f"高危陷阱拦截: {summary['traps_count']}, 财报线索: {summary['hypotheses_count']}, "
        f"近失: {summary['near_miss_count']}, 已解除: {summary['cleared_count']}, 状态指标: {summary['factor_clue_count']})"
    )
    
    if report["tier1_hard_gating"]:
        print("\n🚨 [第一梯队：硬规则]")
        for m in report["tier1_hard_gating"]:
            print(f"  • [{m['posture']}] {m['name']} ({m['move_id']})")
            print(f"    - 触发细节: {m['metric_trigger']}")
            print(f"    - 实证证据: {m['evidence']}")
            print(f"    - 研报指引: {m['guidance']}")

    if report["tier3_trap_warnings"]:
        print("\n⚠️ [第三梯队：高危陷阱拦截器 (Trap Filters)]")
        for m in report["tier3_trap_warnings"]:
            print(f"  • [TRAP] {m['name']} ({m['move_id']})")
            print(f"    - 触发指标: {m['metric_trigger']}")
            print(f"    - 统计实证: {m['evidence']}")
            print(f"    - 拦截警示: {m['guidance']}")

    if report["tier2_llm_hypotheses"]:
        print("\n💡 [第二梯队：财报与趋势线索]")
        for h in report["tier2_llm_hypotheses"]:
            print(f"  • {h['name']}: {h['hypothesis_prompt']}")

    if report["near_misses"]:
        print("\n◌ [条件近失]")
        for item in report["near_misses"]:
            print(f"  • {item['name']} ({item['move_id']}): {item['metric_trigger']}")

    if report["recent_cleared"]:
        print("\n↩ [近20日曾触发，当前已解除]")
        for item in report["recent_cleared"]:
            print(f"  • {item['name']} ({item['trigger_date']}): {item['metric_trigger']}")

    if report["factor_clues"]:
        print("\n▣ [状态指标线索]")
        for item in report["factor_clues"]:
            print(f"  • {item['name']}: {item['metric_trigger']}")

    print("\n👥 [课题二规范：双视角操作指引]")
    print(f"  【拟建仓观望者】: {summary['dual_perspective_guidance']['wait_and_see']}")
    print(f"  【在手持仓者】  : {summary['dual_perspective_guidance']['holding']}")
    print("=" * 70)

if __name__ == "__main__":
    main()

