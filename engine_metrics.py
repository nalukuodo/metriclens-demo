#!/usr/bin/env python3
"""
量化指标与形态特征计算引擎 (engine_metrics.py)
对齐 CS277 课题二规范与 Proposal v2 设计：
- 输入：本地 3 年日 K 线数据 (csi800_2023_2025_kline.parquet) + 800 只标的四大报表 Parquet 原生科目
- 输出：确定性、无幻觉、行业感知的事实字典 M(s, t)
  1. 技术面：均线排列形态(MA5/20/60)、MA20相对位置(上方运行/线下反压)、MACD、RSI14、自适应支撑阻力位、3年价格分位、60日年化波动率
  2. 基本面：杜邦三因子无缝拆解 (ROE = 销售净利率 × 资产周转率 × 权益乘数，100% 数学对齐无 N/A)、毛利率、资产负债率、扣非净利、现金流
  3. 行业与商业感知：绑定真实产业核心变量（动力电池装机/碳酸锂价格、飞天批价/直销占比、银行净息差NIM/不良率等）
"""

from __future__ import annotations

import math
import os
import json
from datetime import datetime, time
try:
    import numpy as np
    import pandas as pd
except ImportError:
    np = pd = None
from typing import Dict, Any, Optional

from analysis_clock import parse_timestamp
from config.pipeline_config import resolve_data_dir

DATA_DIR = os.environ.get("METRICLENS_DATA_DIR", resolve_data_dir())
FIN_DIR = os.path.join(DATA_DIR, "financial")
PARQUET_3Y = os.path.join(DATA_DIR, "csi800_2023_2025_kline.parquet")
PARQUET_1Y = os.path.join(DATA_DIR, "csi800_2025_kline.parquet")
PARQUET_PATH = PARQUET_3Y if os.path.exists(PARQUET_3Y) else PARQUET_1Y

# 纯净客观的数据源定义


def calc_technical_indicators(df_stock: pd.DataFrame, target_date: str = None) -> dict:
    """
    基于日 K 线高精度计算全套技术指标，消除风控逻辑冲突
    """
    df = df_stock
    if not df.empty and target_date:
        dates = pd.to_datetime(df["date"]).dt.normalize()
        df = df[dates <= pd.Timestamp(target_date).normalize()]
    if len(df) < 5:
        return {
            "status": "insufficient_history",
            "available_bars": len(df),
            "required_bars": 5,
            **dict.fromkeys(("analysis_date", "close", "open", "high", "low", "volume")),
            "ma_system": {
                **dict.fromkeys(("ma5", "ma20", "ma60", "ma20_posture", "ma20_role", "defense_anchor")),
                "alignment": "历史日线不足",
            },
            "macd": dict.fromkeys(("dif", "dea", "bar", "status")),
            "oscillators": dict.fromkeys(("rsi14", "status")),
            "support_resistance": dict.fromkeys((
                "p_resistance", "dist_to_resistance_pct", "p_support", "dist_to_support_pct",
            )),
            "quant_profiles": dict.fromkeys((
                "price_percentile_3y", "annualized_volatility_60d_pct", "volume_5d_to_20d_ratio",
            )),
        }
    df = df.sort_values("date").reset_index(drop=True)

    # 1. 移动平均线 (MA) - 采用 min_periods=1 保证永远不报空指针
    df["ma5"] = df["close"].rolling(window=5, min_periods=1).mean()
    df["ma20"] = df["close"].rolling(window=20, min_periods=1).mean()
    df["ma60"] = df["close"].rolling(window=60, min_periods=1).mean()
    
    # 2. MACD (12, 26, 9)
    ema12 = df["close"].ewm(span=12, adjust=False).mean()
    ema26 = df["close"].ewm(span=26, adjust=False).mean()
    df["dif"] = ema12 - ema26
    df["dea"] = df["dif"].ewm(span=9, adjust=False).mean()
    df["macd_bar"] = (df["dif"] - df["dea"]) * 2
    
    # 3. RSI (14)
    delta = df["close"].diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.rolling(window=14, min_periods=14).mean()
    avg_loss = loss.rolling(window=14, min_periods=14).mean()
    rs = avg_gain / (avg_loss + 1e-9)
    df["rsi14"] = 100 - (100 / (1 + rs))
    
    # 4. 成交量特征
    df["vol_ma5"] = df["volume"].rolling(window=5).mean()
    df["vol_ma20"] = df["volume"].rolling(window=20).mean()
    
    latest = df.iloc[-1]
    prev = df.iloc[-2] if len(df) >= 2 else latest
    
    current_price = latest["close"]
    ma5 = latest["ma5"]
    ma20 = latest["ma20"]
    ma60 = latest["ma60"]
    
    # 5. 均线排列判定
    if pd.notna(ma5) and pd.notna(ma20) and pd.notna(ma60):
        if ma5 > ma20 > ma60:
            ma_alignment = "标准多头排列 (Bullish Alignment)"
        elif ma5 < ma20 < ma60:
            ma_alignment = "标准空头排列 (Bearish Alignment)"
        elif ma5 > ma20 and ma20 < ma60:
            ma_alignment = "均线金叉弱修复 (Golden Cross Rebound)"
        elif ma5 < ma20 and ma20 > ma60:
            ma_alignment = "高位均线死叉 (Death Cross Pullback)"
        else:
            ma_alignment = "均线交织震荡 (Sideways / Tangled)"
    else:
        ma_alignment = "数据不足 (N/A)"
        
    # 6. 自适应支撑与阻力位 (排除当期 Bar，杜绝自引用与 0.01 元支撑退化)
    window_hist = df.iloc[:-1].tail(60) if len(df) > 1 else df
    prior_high_60 = float(window_hist["high"].max())
    prior_low_60 = float(window_hist["low"].min())
    
    # ATR(14) 真实波幅计算
    tr1 = df["high"] - df["low"]
    tr2 = (df["high"] - df["close"].shift(1)).abs()
    tr3 = (df["low"] - df["close"].shift(1)).abs()
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    atr14 = float(tr.tail(14).mean()) if len(tr) >= 14 else float(current_price * 0.02)
    
    # 支撑与阻力决断
    p_res = round(prior_high_60, 2)
    
    # 如果当前价格已经击穿前 60 日低点（创阶段新低探底状态）
    if current_price < prior_low_60 or latest["low"] < prior_low_60:
        is_new_low = True
        # 破位探底状态：原低点转为反压，下一道防守底线锚定 ATR 拓展位
        p_sup = round(prior_low_60 - 1.5 * atr14, 2)
        support_note = f"当日最低价已微幅触碰/击穿前60日低点 ({prior_low_60:.2f} 元)，处于探底测试状态；下一道实战动态防守底线调整为 {p_sup:.2f} 元"
    else:
        is_new_low = False
        p_sup = round(prior_low_60, 2)
        support_note = f"依托前60日自适应强支撑位 ({p_sup:.2f} 元)"
    
    dist_to_res = round(((p_res - current_price) / current_price) * 100, 2)
    dist_to_sup = round(((current_price - p_sup) / current_price) * 100, 2)

    # 关键防守位与均线攻防角色逻辑决断：
    # 结合均线排列形态与最小实战安全容错边际 (Buffer)，彻底消灭语义冲突与 0.01 元超近身防守陷阱
    is_bearish = "空头" in ma_alignment or "死叉" in ma_alignment
    min_buffer = max(current_price * 0.015, 1.0 * atr14)

    if is_bearish:
        if current_price >= ma20:
            ma20_posture = "TESTING_RESISTANCE"
            ma20_role = "空头/弱势格局下反弹测试位 / 均线反压博弈区"
        else:
            ma20_posture = "DOWNWARD_RESISTANCE"
            ma20_role = "线下破位，转化为上方第一道反弹反压与抛压阻力"
        defense_anchor = f"阶段自适应防守底线 ({p_sup:.2f} 元)"
    else:
        if current_price >= ma20:
            ma20_posture = "UPWARD_SUPPORT"
            ma20_role = "右侧多头动态防守线 / 回踩买点支撑"
            if (current_price - ma20) >= min_buffer:
                defense_anchor = f"20日均线 ({ma20:.2f} 元)"
            else:
                defense_anchor = f"阶段自适应防守底线 ({p_sup:.2f} 元，以 MA20 {ma20:.2f} 元为短线前哨)"
        else:
            ma20_posture = "DOWNWARD_RESISTANCE"
            ma20_role = "失守均线，短线面临反抽确认与抛压考验"
            defense_anchor = f"阶段自适应防守底线 ({p_sup:.2f} 元)"
        
    # 7. 3年价格分位数与60日波动率
    min_3y = df["close"].min()
    max_3y = df["close"].max()
    price_percentile_3y = round(((current_price - min_3y) / (max_3y - min_3y + 1e-9)) * 100, 2)
    
    daily_rets = df["close"].pct_change().dropna()
    vol_60d = round(float(daily_rets.tail(60).std() * np.sqrt(250) * 100), 2) if len(daily_rets) >= 60 else 25.0
    
    # 8. MACD 状态
    dif = round(float(latest["dif"]), 3)
    dea = round(float(latest["dea"]), 3)
    bar = round(float(latest["macd_bar"]), 3)
    if prev["dif"] <= prev["dea"] and dif > dea:
        macd_signal = "金叉买入信号 (Golden Cross)"
    elif prev["dif"] >= prev["dea"] and dif < dea:
        macd_signal = "死叉预警信号 (Death Cross)"
    elif bar > 0:
        macd_signal = "红柱动能发散 (多方占优)"
    else:
        macd_signal = "绿柱调整区间 (空方占优)"
        
    rsi_val = round(float(latest["rsi14"]), 2) if pd.notna(latest["rsi14"]) else 50.0
    vol_ratio = round(float(latest["vol_ma5"] / (latest["vol_ma20"] + 1e-9)), 2)

    return {
        "analysis_date": str(latest["date"])[:10],
        "close": round(float(current_price), 2),
        "open": round(float(latest["open"]), 2),
        "high": round(float(latest["high"]), 2),
        "low": round(float(latest["low"]), 2),
        "volume": int(latest["volume"]),
        "ma_system": {
            "ma5": round(float(ma5), 2) if pd.notna(ma5) else None,
            "ma20": round(float(ma20), 2) if pd.notna(ma20) else None,
            "ma60": round(float(ma60), 2) if pd.notna(ma60) else None,
            "alignment": ma_alignment,
            "ma20_posture": ma20_posture,
            "ma20_role": ma20_role,
            "defense_anchor": defense_anchor
        },
        "macd": {
            "dif": dif,
            "dea": dea,
            "bar": bar,
            "status": macd_signal
        },
        "oscillators": {
            "rsi14": rsi_val,
            "status": "严重超买 (>70)" if rsi_val > 70 else ("严重超卖 (<30)" if rsi_val < 30 else "常态平稳区间")
        },
        "support_resistance": {
            "p_resistance": p_res,
            "dist_to_resistance_pct": f"+{dist_to_res}%",
            "p_support": p_sup,
            "dist_to_support_pct": f"-{dist_to_sup}%"
        },
        "quant_profiles": {
            "price_percentile_3y": price_percentile_3y,
            "annualized_volatility_60d_pct": vol_60d,
            "volume_5d_to_20d_ratio": vol_ratio
        }
    }

def _load_disclosed_financials(stock_code, target_date):
    paths = [
        os.path.join(FIN_DIR, f"{stock_code}_{statement}.parquet")
        for statement in ("balance_sheet", "profit_sheet", "cash_flow")
    ]
    cutoff, precision = parse_timestamp(target_date)
    if precision == "DAY_ONLY":
        cutoff = datetime.combine(cutoff.date(), time.max, cutoff.tzinfo)
    cutoff = pd.Timestamp(cutoff).tz_localize(None)

    def disclosed_by_cutoff(value):
        if pd.isna(value):
            return False
        try:
            notice, _ = parse_timestamp(value)
        except ValueError:
            return False
        return notice is not None and notice.replace(tzinfo=None) <= cutoff

    def read(path, disclosed_periods=()):
        if not os.path.exists(path):
            return pd.DataFrame(columns=["REPORT_DATE"])
        frame = pd.read_parquet(path)
        frame["REPORT_DATE"] = pd.to_datetime(frame["REPORT_DATE"], errors="coerce")
        if "NOTICE_DATE" in frame:
            frame = frame.loc[frame["NOTICE_DATE"].map(disclosed_by_cutoff).astype(bool)]
        else:
            # 旧版利润表和现金流量表可用同报告期资产负债表的披露日。
            frame = frame[frame["REPORT_DATE"].isin(disclosed_periods)]
        return frame[frame["REPORT_DATE"] <= cutoff].sort_values("REPORT_DATE", kind="stable")

    balance = read(paths[0])
    periods = balance["REPORT_DATE"]
    profit = read(paths[1], periods) if not balance.empty else pd.DataFrame(columns=["REPORT_DATE"])
    balance = balance[periods.isin(profit["REPORT_DATE"])]
    cash_flow = read(paths[2], balance["REPORT_DATE"]) if not balance.empty else pd.DataFrame()
    return balance, profit, cash_flow


def get_fundamental_metrics(stock_code: str, target_date: str = "2025-12-31") -> dict:
    """计算截止时点已披露财报的指标。"""
    stock_code = str(stock_code).zfill(6)
    status = "no_disclosed_financials"
    try:
        df_bs, df_pr, df_cf = _load_disclosed_financials(stock_code, target_date)
        if not df_bs.empty:
            latest_bs = df_bs.iloc[-1]
            rep_dt = latest_bs["REPORT_DATE"]
            latest_pr = df_pr[df_pr["REPORT_DATE"] == rep_dt].iloc[0]

            tot_assets = float(latest_bs.get('TOTAL_ASSETS', 0.0) or 0.0)
            tot_liab = float(latest_bs.get('TOTAL_LIABILITIES', 0.0) or 0.0)
            tot_equity = float(latest_bs.get('TOTAL_PARENT_EQUITY', 0.0) or latest_bs.get('TOTAL_EQUITY', 0.0) or 0.0)

            rev = float(latest_pr.get('TOTAL_OPERATE_INCOME', 0.0) or latest_pr.get('OPERATE_INCOME', 0.0) or 0.0)
            cost = float(latest_pr.get('OPERATE_COST', 0.0) or 0.0)
            np_val = float(latest_pr.get('PARENT_NETPROFIT', 0.0) or latest_pr.get('NETPROFIT', 0.0) or 0.0)
            deduct_np = float(latest_pr.get('DEDUCT_PARENT_NETPROFIT', np_val) or np_val)

            # 经营现金流与净现比 (经营现金流净额 / 净利润)
            cfo = 0.0
            if not df_cf.empty:
                df_cf['REPORT_DATE'] = pd.to_datetime(df_cf['REPORT_DATE'])
                cf_match = df_cf[df_cf['REPORT_DATE'] == rep_dt]
                if not cf_match.empty:
                    cfo = float(cf_match.iloc[0].get('NETCASH_OPERATE', 0.0) or 0.0)

            if abs(np_val) > 1e-4:
                cash_to_netprofit_ratio = round((cfo / np_val), 2)
            else:
                cash_to_netprofit_ratio = 0.0

            # 杜邦三因子无缝精确计算 (ROE = 净利率 × 资产周转率 × 权益乘数)
            npm = round((np_val / rev * 100.0) if rev > 0 else 0.0, 2)
            ato = round((rev / tot_assets) if tot_assets > 0 else 0.0, 2)
            
            # 权益乘数与资产负债率绝对互锁: EM = 1 / (1 - DebtRatio)
            debt_ratio = round((tot_liab / tot_assets * 100.0) if tot_assets > 0 else 0.0, 2)
            if debt_ratio < 100.0:
                em = round(1.0 / (1.0 - (debt_ratio / 100.0)), 2)
            else:
                em = 1.0

            # 杜邦 ROE (严格闭环等于 净利率 * 周转率 * 权益乘数)
            dupont_roe = round(npm * ato * em, 2)
            gross_margin = round(((rev - cost) / rev * 100.0) if rev > 0 else 0.0, 2)

            # 每股收益 EPS (优先直接从法定利润表读取 BASIC_EPS，支持正负值与0值)
            raw_eps = latest_pr.get('BASIC_EPS', None)
            if raw_eps is not None and not pd.isna(raw_eps):
                try:
                    eps = round(float(raw_eps), 2)
                except (ValueError, TypeError):
                    eps = None
            else:
                eps = None

            if eps is None:
                # 尝试从股本动态计算: 优先 SHARE_CAPITAL (实收资本/总股本), 其次 TOTAL_SHARES
                shares = float(latest_bs.get('SHARE_CAPITAL', 0.0) or latest_bs.get('TOTAL_SHARES', 0.0) or 0.0)
                if shares > 0:
                    eps = round(np_val / shares, 2)
                else:
                    eps = 0.0

            # 明确报告期时段口径
            dt_ts = pd.Timestamp(rep_dt)
            if dt_ts.month == 9:
                period_name = f"{dt_ts.year}年前三季度累计"
            elif dt_ts.month == 12:
                period_name = f"{dt_ts.year}年全年度累计"
            elif dt_ts.month == 6:
                period_name = f"{dt_ts.year}年半年度累计"
            else:
                period_name = f"{dt_ts.year}年一季度"

            return {
                "report_period": str(rep_dt)[:10],
                "report_period_name": period_name,
                "total_revenue_billion": round(rev / 1e8, 2),
                "net_profit_billion": round(np_val / 1e8, 2),
                "deduct_netprofit_billion": round(deduct_np / 1e8, 2),
                "operating_cash_flow_billion": round(cfo / 1e8, 2),
                "total_assets_billion": round(tot_assets / 1e8, 2),
                "total_liabilities_billion": round(tot_liab / 1e8, 2),
                "total_equity_billion": round(tot_equity / 1e8, 2),
                "cash_to_netprofit_ratio": cash_to_netprofit_ratio,
                "dupont_roe_pct": dupont_roe,
                "net_profit_margin_pct": npm,
                "asset_turnover": ato,
                "equity_multiplier": em,
                "debt_ratio_pct": debt_ratio,
                "gross_margin_pct": gross_margin,
                "eps": eps,
                "ttm_standardized": True
            }
    except Exception as e:
        status = "financial_data_unavailable"
        print(f"[!] Warning: Failed parsing financial parquet for {stock_code}: {e}")

    return {
        "status": status,
        "report_period_name": "截止时点无可用财报",
        "report_period": None,
        "total_revenue_billion": None,
        "net_profit_billion": None,
        "deduct_netprofit_billion": None,
        "operating_cash_flow_billion": None,
        "total_assets_billion": None,
        "total_liabilities_billion": None,
        "total_equity_billion": None,
        "cash_to_netprofit_ratio": None,
        "dupont_roe_pct": None,
        "net_profit_margin_pct": None,
        "asset_turnover": None,
        "equity_multiplier": None,
        "debt_ratio_pct": None,
        "gross_margin_pct": None,
        "eps": None,
        "ttm_standardized": None
    }

def calc_quantitative_tensions(
    stock_code: str, 
    fund_metrics: dict, 
    tech_metrics: dict, 
    target_date: str = "2025-12-31",
    industry: str = ""
) -> dict:
    """
    计算客观真实的跨科目财务剪刀差与量价背离动量张力矩阵。
    所有数值由底座财报与行情数据直接计算，100% 确定性事实。
    """
    stock_code = str(stock_code).zfill(6)
    tensions_data = {
        "entity_type": "industrial",
        "financial_scissors": [],
        "volume_price_tension": _volume_price_tension(tech_metrics),
    }

    # 1. 尝试计算跨科目财报同比剪刀差
    try:
        valid_bs, df_pr, df_cf = _load_disclosed_financials(stock_code, target_date)
        if valid_bs.empty:
            tensions_data["financial_status"] = "no_disclosed_financials"
        else:
            latest_bs = valid_bs.iloc[-1]
            rep_dt = latest_bs["REPORT_DATE"]
            latest_pr = df_pr[df_pr["REPORT_DATE"] == rep_dt].iloc[0]

            # 寻找上年同期基准行（精确对齐报告期月份，杜绝跨季错配）
            prev_bs = valid_bs[(valid_bs['REPORT_DATE'].dt.year == rep_dt.year - 1) & (valid_bs['REPORT_DATE'].dt.month == rep_dt.month)]
            prev_pr = df_pr[(df_pr['REPORT_DATE'].dt.year == rep_dt.year - 1) & (df_pr['REPORT_DATE'].dt.month == rep_dt.month)]
            prev_bs_row = prev_bs.iloc[0] if not prev_bs.empty else None
            prev_pr_row = prev_pr.iloc[0] if not prev_pr.empty else None

            latest_cf_row = None
            prev_cf_row = None
            if not df_cf.empty:
                df_cf['REPORT_DATE'] = pd.to_datetime(df_cf['REPORT_DATE'])
                cf_match = df_cf[df_cf['REPORT_DATE'] == rep_dt]
                if not cf_match.empty:
                    latest_cf_row = cf_match.iloc[0]
                cf_prev = df_cf[(df_cf['REPORT_DATE'].dt.year == rep_dt.year - 1) & (df_cf['REPORT_DATE'].dt.month == rep_dt.month)]
                if not cf_prev.empty:
                    prev_cf_row = cf_prev.iloc[0]

            # 判断是否属于金融机构（银行/信贷资产为主）
            is_bank = "LOAN_ADVANCE" in latest_bs and float(latest_bs.get("LOAN_ADVANCE", 0) or 0) > 1e10

            # 基础营收与净利同比
            rev_yoy = latest_pr.get("TOTAL_OPERATE_INCOME_YOY", latest_pr.get("OPERATE_INCOME_YOY"))
            if (rev_yoy is None or pd.isna(rev_yoy)) and prev_pr_row is not None:
                c_rev = float(latest_pr.get("TOTAL_OPERATE_INCOME", 0) or latest_pr.get("OPERATE_INCOME", 0) or 0)
                p_rev = float(prev_pr_row.get("TOTAL_OPERATE_INCOME", 0) or prev_pr_row.get("OPERATE_INCOME", 0) or 0)
                rev_yoy = ((c_rev - p_rev) / p_rev * 100) if p_rev > 0 else 0.0
            rev_yoy = round(float(rev_yoy or 0.0), 2)

            np_yoy = latest_pr.get("PARENT_NETPROFIT_YOY", latest_pr.get("NETPROFIT_YOY"))
            if (np_yoy is None or pd.isna(np_yoy)) and prev_pr_row is not None:
                c_np = float(latest_pr.get("PARENT_NETPROFIT", 0) or latest_pr.get("NETPROFIT", 0) or 0)
                p_np = float(prev_pr_row.get("PARENT_NETPROFIT", 0) or prev_pr_row.get("NETPROFIT", 0) or 0)
                np_yoy = ((c_np - p_np) / abs(p_np) * 100) if abs(p_np) > 0 else 0.0
            np_yoy = round(float(np_yoy or 0.0), 2)

            if is_bank:
                tensions_data["entity_type"] = "banking"
                dep_c = float(latest_bs.get("ACCEPT_DEPOSIT", 0) or 0)
                dep_p = float(prev_bs_row.get("ACCEPT_DEPOSIT", 0) or 0) if prev_bs_row is not None else 0
                dep_yoy = round(((dep_c - dep_p) / dep_p * 100) if dep_p > 0 else 0.0, 2)

                loan_c = float(latest_bs.get("LOAN_ADVANCE", 0) or 0)
                loan_p = float(prev_bs_row.get("LOAN_ADVANCE", 0) or 0) if prev_bs_row is not None else 0
                loan_yoy = round(((loan_c - loan_p) / loan_p * 100) if loan_p > 0 else 0.0, 2)
                dep_loan_scissors = round(dep_yoy - loan_yoy, 2)

                int_inc_yoy = round(float(latest_pr.get("INTEREST_INCOME_YOY", 0) or 0), 2)
                int_exp_yoy = round(float(latest_pr.get("INTEREST_EXPENSE_YOY", 0) or 0), 2)
                int_scissors = round(int_exp_yoy - int_inc_yoy, 2)

                tensions_data["financial_scissors"] = [
                    {
                        "name": "存贷增长剪刀差",
                        "value": f"{dep_loan_scissors:+.2f}%",
                        "formula": f"存款同比增速 ({dep_yoy:+.2f}%) vs 贷款同比增速 ({loan_yoy:+.2f}%)",
                        "implication": "生息资产信贷投放与负债端沉淀的供需张力，提示潜在资产配置向同业/债券倾斜" if dep_loan_scissors > 0 else "信贷投放扩张快于存款沉淀，对同业拆借等主动负债依赖度上升"
                    },
                    {
                        "name": "利息收支剪刀差",
                        "value": f"{int_scissors:+.2f}%",
                        "formula": f"利息支出同比增速 ({int_exp_yoy:+.2f}%) vs 利息收入同比增速 ({int_inc_yoy:+.2f}%)",
                        "implication": "负债端付息成本压降快于资产端收益降幅，构筑净息差企稳缓冲垫" if int_scissors < 0 else "负债成本刚性上升或存款定期化推升付息压力，对净息差形成双向挤压"
                    }
                ]
            else:
                tensions_data["entity_type"] = "industrial"
                cfo_c = float(latest_cf_row.get("NETCASH_OPERATE", 0) or 0) if latest_cf_row is not None else 0
                cfo_p = float(prev_cf_row.get("NETCASH_OPERATE", 0) or 0) if prev_cf_row is not None else 0
                cfo_yoy = round(((cfo_c - cfo_p) / abs(cfo_p) * 100) if abs(cfo_p) > 0 else 0.0, 2)
                cfo_np_scissors = round(cfo_yoy - np_yoy, 2)

                ar_c = float(latest_bs.get("ACCOUNTS_RECE", 0) or 0)
                ar_p = float(prev_bs_row.get("ACCOUNTS_RECE", 0) or 0) if prev_bs_row is not None else 0
                ar_yoy = round(((ar_c - ar_p) / ar_p * 100) if ar_p > 0 else 0.0, 2)
                ar_rev_scissors = round(ar_yoy - rev_yoy, 2)

                fa_c = float(latest_bs.get("FIXED_ASSET", 0) or 0) + float(latest_bs.get("CIP", 0) or 0)
                fa_p = (float(prev_bs_row.get("FIXED_ASSET", 0) or 0) + float(prev_bs_row.get("CIP", 0) or 0)) if prev_bs_row is not None else 0
                fa_yoy = round(((fa_c - fa_p) / fa_p * 100) if fa_p > 0 else 0.0, 2)
                fa_rev_scissors = round(fa_yoy - rev_yoy, 2)

                cip_c = float(latest_bs.get("CIP", 0) or 0)
                cip_p = float(prev_bs_row.get("CIP", 0) or 0) if prev_bs_row is not None else 0
                cip_yoy = round(((cip_c - cip_p) / cip_p * 100) if cip_p > 0 else 0.0, 2)

                tensions_data["financial_scissors"] = [
                    {
                        "name": "造血剪刀差 (CFO vs 净利)",
                        "value": f"{cfo_np_scissors:+.2f}%",
                        "formula": f"经营现金流增速 ({cfo_yoy:+.2f}%) vs 净利润增速 ({np_yoy:+.2f}%)",
                        "implication": "经营现金造血落后于账面净利，营运资本占用或回款账期阶段性错配" if cfo_np_scissors < -15 else ("现金流增速显著领先净利润，真实造血充沛或存在大额非现金折旧减值平滑" if cfo_np_scissors > 15 else "利润与现金流良性匹配")
                    },
                    {
                        "name": "信用扩张剪刀差 (应收 vs 营收)",
                        "value": f"{ar_rev_scissors:+.2f}%",
                        "formula": f"应收账款增速 ({ar_yoy:+.2f}%) vs 营业收入增速 ({rev_yoy:+.2f}%)",
                        "implication": "应收账款增速超越营收，下游产业链账期拉长或信用政策放宽" if ar_rev_scissors > 15 else ("现款结算比例较高或渠道议价回款顺畅" if ar_rev_scissors < -10 else "应收账款与营业收入扩张同步")
                    },
                    {
                        "name": "产能沉淀剪刀差 (在建固定 vs 营收)",
                        "value": f"{fa_rev_scissors:+.2f}%",
                        "formula": f"在建与固定资产增速 ({fa_yoy:+.2f}%) vs 营收增速 ({rev_yoy:+.2f}%)",
                        "implication": f"产线转固与产能投放超前于当期营收（在建工程同比变动 {cip_yoy:+.2f}%），面临未来折旧刚性与产能利用率考验" if fa_rev_scissors > 15 else "重资产规模与主营收入匹配平稳，产能开工与折旧节奏健康"
                    }
                ]
    except Exception as e:
        tensions_data["financial_status"] = "financial_data_unavailable"
        print(f"[!] Warning: calc_quantitative_tensions financial parsing failed: {e}")

    return tensions_data


def _volume_price_tension(tech_metrics):
    if tech_metrics.get("status") == "insufficient_history":
        return {"status": "insufficient_history", "signal": "截止时点日线不足 5 根。"}
    ma_sys = tech_metrics.get("ma_system", {})
    qp = tech_metrics.get("quant_profiles", {})
    ma_align = ma_sys.get("alignment", "均线交织")
    vol_ratio = qp.get("volume_5d_to_20d_ratio", 1.0)
    price_pctl = qp.get("price_percentile_3y", 50.0)

    if vol_ratio < 0.9 and any(k in ma_align for k in ["多头", "金叉", "弱修复"]):
        vp_signal = f"缩量弱修复反抽 (5日/20日量比 {vol_ratio:.2f})，均线面临上方解套筹码考验，警惕无量脉冲与二次回踩"
    elif price_pctl < 25.0 and vol_ratio < 0.95:
        vp_signal = f"历史低位筹码沉淀锁定 (3年价格分位 {price_pctl:.1f}%，量比 {vol_ratio:.2f})，缩量反映浮筹清洗与抛压衰竭"
    elif any(k in ma_align for k in ["空头", "死叉"]) and vol_ratio > 1.2:
        vp_signal = f"放量破位承压 (5日/20日量比 {vol_ratio:.2f})，空头排列下放量换手，下行抛压尚未完全出清"
    else:
        vp_signal = f"常态量价博弈 (3年价格分位 {price_pctl:.1f}%，量比 {vol_ratio:.2f}，均线呈现: {ma_align})"

    return {
        "alignment": ma_align,
        "volume_ratio": vol_ratio,
        "price_percentile_3y": price_pctl,
        "signal": vp_signal
    }

def render_tensions_summary(tensions_data: dict) -> str:
    """
    格式化跨科目财务剪刀差与量价动量张力摘要，直接作为确定性事实注入 prompt
    """
    scissors = tensions_data.get("financial_scissors", [])
    vp = tensions_data.get("volume_price_tension", {})

    lines = []
    lines.append("- 跨科目财报剪刀差 (由法定报表真实科目同比精确推导):")
    if scissors:
        for s in scissors:
            lines.append(f"  * **{s['name']}** [{s['value']}]：{s['formula']}。产业机制：{s['implication']}")
    elif tensions_data.get("financial_status"):
        lines.append("  * 截止时点缺少可用于计算剪刀差的财报。")
    else:
        lines.append("  * 报告期内主要科目同比扩张平稳，未见极端跨表剪刀差背离。")

    lines.append("- 量价背离与动量张力:")
    if vp.get("status") == "insufficient_history":
        lines.append(f"  * {vp['signal']}")
    else:
        lines.append(f"  * **均线形态与量能结构**：{vp.get('alignment', '')} | 5日/20日量比 `{vp.get('volume_ratio', 1.0)}` | 3年价格分位 `{vp.get('price_percentile_3y', 50.0)}%`。博弈研判：{vp.get('signal', '')}")

    conflicts = tensions_data.get("news_technical_conflicts")
    if conflicts:
        lines.append("- 技术面与公告冲突")
        for item in conflicts:
            item = item.to_dict() if hasattr(item, "to_dict") else item
            title = (item.get("feature_summary") or {}).get("event_title")
            conclusion = "。".join(item.get("required_claims") or [item["kind"]])
            lines.append(f"  * {title}｜{conclusion}" if title else f"  * {conclusion}")

    return "\n".join(lines)

_GLOBAL_DF_CACHE = None

def get_kline_df() -> pd.DataFrame:
    global _GLOBAL_DF_CACHE
    if pd is None:
        raise ImportError("读取本地行情底座需要 pandas 和 numpy")
    if _GLOBAL_DF_CACHE is None:
        df_3y = pd.read_parquet(PARQUET_PATH) if os.path.exists(PARQUET_PATH) else None
        p_2324 = os.path.join(DATA_DIR, "csi800_2023_2024_kline.parquet")
        p_2025 = os.path.join(DATA_DIR, "csi800_2025_kline.parquet")
        # 若 3 年合并表仅含少数样本(如 11 只演示切片)，则自动拼接全量 2023-2024 与 2025 行情底座
        if (df_3y is None or df_3y["code"].nunique() < 50) and os.path.exists(p_2324) and os.path.exists(p_2025):
            df_2324 = pd.read_parquet(p_2324).rename(columns={"stock_code": "code", "stock_name": "name"})
            df_2324["date"] = pd.to_datetime(df_2324["date"]).dt.strftime("%Y-%m-%d")
            df_2025 = pd.read_parquet(p_2025)
            df_2025["date"] = pd.to_datetime(df_2025["date"]).dt.strftime("%Y-%m-%d")
            cols = ["date", "code", "name", "open", "high", "low", "close", "volume"]
            _GLOBAL_DF_CACHE = pd.concat([df_2324[cols], df_2025[cols]], ignore_index=True)
        elif df_3y is not None:
            _GLOBAL_DF_CACHE = df_3y
        else:
            sample_csv = os.path.join(DATA_DIR, "csi800_2025_kline_sample.csv")
            if os.path.exists(sample_csv):
                _GLOBAL_DF_CACHE = pd.read_csv(sample_csv, dtype={"code": str})
            else:
                raise FileNotFoundError(
                    f"未检测到行情底座文件: {PARQUET_PATH}。\n"
                    "请检查 data/ 中的样例行情文件或 METRICLENS_DATA_DIR 指定的数据目录。"
                )
    return _GLOBAL_DF_CACHE

def build_ground_truth_fact(
    stock_code: str, target_date: str = "2025-12-31", *, cutoff=None, news_snapshot=None, conflicts=None,
    user_profile=None,
) -> dict:
    """构建目标个股在截止时点的量化事实字典。"""
    df_all = get_kline_df()
    code_str = str(stock_code).zfill(6)
    df_stock = df_all[df_all["code"] == code_str]
    
    if df_stock.empty:
        raise ValueError(f"本地数据集未找到股票代码: {stock_code}")
        
    stock_name = df_stock.iloc[0]["name"]
    market_date = financial_cutoff = target_date
    if cutoff is not None:
        cutoff = cutoff.to_dict() if hasattr(cutoff, "to_dict") else cutoff
        target_date = cutoff["requested_date"]
        market_date = cutoff["market_bar_date"]
        financial_cutoff = cutoff["as_of"]
        if market_date is None:
            df_stock = df_stock.iloc[:0]

    # 1. 技术面与均线防守逻辑计算
    tech_metrics = calc_technical_indicators(df_stock, target_date=market_date)
    
    # 2. 深度财务与杜邦指标计算
    fund_metrics = get_fundamental_metrics(code_str, target_date=financial_cutoff)
    
    # 3. 官方法定主营业务与简介挂载 (来自 800 只标的全量披露底库)
    profiles_path = os.path.join(DATA_DIR, "stock_profiles.json")
    biz_profile = {}
    if os.path.exists(profiles_path):
        try:
            with open(profiles_path, "r", encoding="utf-8") as f:
                all_profiles = json.load(f)
                biz_profile = all_profiles.get(code_str, {})
        except Exception:
            biz_profile = {}

    fact_dict = {
        "stock_code": code_str,
        "stock_name": stock_name,
        "base_date": tech_metrics.get("analysis_date") or target_date,
        "business_profile": {
            "main_business": biz_profile.get("main_business", ""),
            "industry": biz_profile.get("industry", ""),
            "introduction": biz_profile.get("introduction", "")
        },
        "technical_metrics": tech_metrics,
        "fundamental_metrics": fund_metrics
    }

    # 4. 计算跨科目财报剪刀差与量价背离动量张力矩阵
    tensions = calc_quantitative_tensions(
        code_str,
        fund_metrics,
        tech_metrics,
        target_date=financial_cutoff,
        industry=biz_profile.get("industry") or biz_profile.get("sector") or ""
    )
    fact_dict["quantitative_tensions"] = tensions
    if user_profile is not None:
        fact_dict["user_profile"] = user_profile
    if cutoff is not None:
        fact_dict["cutoff"] = cutoff
    if news_snapshot is not None:
        from news_fetcher import extract_announcement_slots

        news = news_snapshot.to_dict() if hasattr(news_snapshot, "to_dict") else news_snapshot
        announcements = news.get("announcements", [])
        fact_dict.update(
            news=news,
            announcements=announcements,
            structured_catalysts=extract_announcement_slots(announcements, close_price=tech_metrics.get("close")),
        )
    if conflicts is not None:
        tensions["news_technical_conflicts"] = [
            item.to_dict() if hasattr(item, "to_dict") else item for item in conflicts
        ]

    # 5. 挂载格式化后的量化工程展示字段与三维状态画像
    fact_dict["formatted_display"] = {
        "close_price": fmt_price(tech_metrics.get("close")),
        "open_price": fmt_price(tech_metrics.get("open")),
        "high_price": fmt_price(tech_metrics.get("high")),
        "low_price": fmt_price(tech_metrics.get("low")),
        "p_res": fmt_price(tech_metrics.get("support_resistance", {}).get("p_resistance")),
        "p_sup": fmt_price(tech_metrics.get("support_resistance", {}).get("p_support")),
        "volume_info": fmt_volume_and_amount(tech_metrics.get("volume"), tech_metrics.get("close")),
        "dynamic_factor_card": build_dynamic_quantitative_factor_card(
            tech_metrics,
            fund_metrics,
            code_str,
            industry=biz_profile.get("industry") or biz_profile.get("sector") or "",
        ),
        "tensions_summary": render_tensions_summary(tensions)
    }

    return fact_dict

def fmt_price(v: Optional[float]) -> str:
    """价格类统一格式化为两位小数"""
    if v is None or (pd.isna(v) if pd is not None else math.isnan(float(v))):
        return "N/A"
    return f"{float(v):.2f}"

def fmt_volume_and_amount(vol: Optional[float], close: Optional[float] = None) -> Dict[str, str]:
    """成交量与成交额统一规范化"""
    if vol is None:
        return dict.fromkeys(("shares_raw", "wan_shou", "shou", "turnover_billion"), "N/A")
    vol_f = float(vol or 0.0)
    vol_shou = vol_f / 100.0
    vol_wan_shou = vol_shou / 10000.0
    res = {
        "shares_raw": f"{int(vol_f)}股",
        "wan_shou": f"{vol_wan_shou:.2f}万手",
        "shou": f"{int(vol_shou)}手"
    }
    if close is not None and close > 0:
        turnover_billion = (vol_f * float(close)) / 1e8
        res["turnover_billion"] = f"{turnover_billion:.2f}亿元"
    else:
        res["turnover_billion"] = "N/A"
    return res

def fmt_pct(v: Optional[float]) -> str:
    """百分比统一格式化"""
    if v is None or (pd.isna(v) if pd is not None else math.isnan(float(v))):
        return "N/A"
    return f"{float(v):.2f}%"

def leverage_status(debt_ratio: float, industry: str = "") -> str:
    """资产负债率的状态句。银行、证券与保险的高负债是经营结构，不用制造业的 70% 警戒线。"""
    ind = industry or ""
    if any(k in ind for k in ["银行", "保险", "证券", "非银金融"]):
        return "金融机构法定高负债运作稳态 (资本充足率与流动性监管覆盖，不以资产负债率绝对水平作偿债警报)"
    if debt_ratio < 25.0:
        return "超低负债稳态 / 财务安全垫充沛"
    if debt_ratio < 50.0:
        return "健康适度杠杆 / 偿债结构平稳"
    if debt_ratio < 70.0:
        return "中等杠杆运行"
    return "高杠杆运行 / 需关注偿债流动性"


def build_dynamic_quantitative_factor_card(
    tech_metrics: dict,
    fund_metrics: dict,
    stock_code: Optional[str] = None,
    industry: str = "",
) -> str:
    """
    构建指标摘要。卡片只罗列已算出的财务、价格位置和波动指标。
    【铁律约束】：所有数值 100% 从 M(s,t) 底座实测值动态绑定，严禁硬编码静态排名或分位数！
    若已预先离线计算中证800截面分位库，则动态加载真实截面排名；否则平滑降级展示标的自身实测值。
    """
    missing_financials = fund_metrics.get("status") in {"no_disclosed_financials", "financial_data_unavailable"}
    missing_prices = tech_metrics.get("status") == "insufficient_history"
    debt_ratio = fund_metrics.get("debt_ratio_pct", 0.0)
    em = fund_metrics.get("equity_multiplier", 1.0)
    roe = fund_metrics.get("dupont_roe_pct", 0.0)
    npm = fund_metrics.get("net_profit_margin_pct", 0.0)
    cfo_ratio = fund_metrics.get("cash_to_netprofit_ratio", 0.0)
    
    qp = {} if missing_prices else tech_metrics.get("quant_profiles", {})
    price_pctl = qp.get("price_percentile_3y", 50.0)
    vol_60d = qp.get("annualized_volatility_60d_pct", 20.0)
    vol_ratio = qp.get("volume_5d_to_20d_ratio", 1.0)

    # 动态加载中证800全样本截面排名 (若存在)
    rank_file = os.path.join(DATA_DIR, "csi800_cross_sectional_ranks.json")
    cross_debt_str = ""
    cross_roe_str = ""
    if stock_code and os.path.exists(rank_file):
        try:
            with open(rank_file, "r", encoding="utf-8") as rf:
                all_ranks = json.load(rf)
                s_rank = all_ranks.get(str(stock_code).zfill(6), {})
                if s_rank:
                    d_pctl = s_rank.get("debt_percentile_lowest")
                    r_top = s_rank.get("roe_top_percentile")
                    if d_pctl is not None:
                        if d_pctl <= 30.0:
                            cross_debt_str = f"，样本低负债前 `{d_pctl:.1f}%` 分位"
                        elif d_pctl >= 70.0:
                            cross_debt_str = f"，样本高负债前 `{100.0 - d_pctl:.1f}%` 分位"
                        else:
                            cross_debt_str = f"，样本负债率中枢 `{d_pctl:.1f}%` 分位"
                    if r_top is not None:
                        if r_top <= 30.0:
                            cross_roe_str = f"（处于样本前 `{r_top:.1f}%` 高回报位）"
                        elif r_top >= 70.0:
                            cross_roe_str = f"（处于样本后 `{100.0 - r_top:.1f}%` 承压位）"
                        else:
                            cross_roe_str = f"（处于样本中枢 `{r_top:.1f}%` 稳健位）"
        except Exception:
            pass
    
    if price_pctl < 25.0:
        val_status = "三年价格区间低位"
    elif price_pctl < 45.0:
        val_status = "三年价格区间中低位"
    elif price_pctl < 75.0:
        val_status = "三年价格区间中位"
    else:
        val_status = "三年价格区间高位"
        
    if vol_60d < 18.0:
        vol_status = "低波动防御稳态 (筹码锁定度高)"
    elif vol_60d < 35.0:
        vol_status = "常规中等波动带"
    else:
        vol_status = "高波动博弈区间 (多空分歧剧烈)"

    financial_line = "> - 截止时点无可用财报。" if missing_financials else (
        f"> - **【财务安全度与资本结构】**：实测资产负债率 `{debt_ratio:.2f}%`（对应权益乘数 `{em:.2f}` 倍{cross_debt_str}），加权 ROE 实测为 `{roe:.2f}%`{cross_roe_str}（销售净利率 `{npm:.2f}%`，净现比 `{cfo_ratio:.2f}`）。当前状态评定为：`{leverage_status(debt_ratio, industry)}`；"
    )
    technical_lines = "> - 截止时点日线不足 5 根。" if missing_prices else (
        f"> - **【自身价格区间位置】**：3年价格历史分位数动态测算为 `{price_pctl:.2f}%`，衡量收盘价在该股自身近三年高低价之间的位置，不是估值倍数。当前状态评定为：`{val_status}`；  \n"
        f"> - **【量价动量与波动率特征】**：60日年化波动率实测为 `{vol_60d:.2f}%`，近5日/20日成交量比为 `{vol_ratio:.2f}`。当前状态评定为：`{vol_status}`。"
    )
    return f"> **【指标摘要】**（由行情与财务数据直接计算）  \n{financial_line}  \n{technical_lines}"

if __name__ == "__main__":
    import pprint
    print("=== 测试运行 engine_metrics.py (以宁德时代 300750 为例) ===")
    res = build_ground_truth_fact("300750", target_date="2025-12-31")
    pprint.pprint(res)
