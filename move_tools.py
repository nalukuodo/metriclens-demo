"""
专家分析动作工具箱与调用协议 (move_tools.py)
对应 Workflow Stage 3 (Move Tool Calling):
- 封装 8 组经过全样本（中证800全量3年时序与3200份财报）Wilcoxon与缩尾检验的实证专家分析工具 Schema
- 供本地 Qwen3.8-27B-FP8 (vLLM) 或云端 API 自主决策调用
- 执行 Tool Call 并返回严谨的因果推演约束框架 M* 与实证统计置信度
"""

from typing import List, Dict, Any, Optional

MOVE_TOOLS_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "analyze_dividend_crowding_peak",
            "description": "【Move 6.1 实证强避险】当高股息红利类股票前期涨幅过大(如60日涨幅>25%)但财报净利增速低平(<5%)出现筹码过度拥挤、溢价利差收窄时调用。用于推演抱团瓦解与阴跌补跌风险。",
            "parameters": {
                "type": "object",
                "properties": {
                    "stock_code": {"type": "string", "description": "股票代码"},
                    "net_profit_yoy": {"type": "number", "description": "最新归母净利润同比增速(%)"},
                    "prior_60d_return": {"type": "number", "description": "公告前60日涨幅(%)"}
                },
                "required": ["stock_code"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "analyze_top_divergence_breakout_trap",
            "description": "【Move 8.1 实证强避险】当股价创下 60 日新高但成交量显著衰竭(量能低于前高75%)且伴随显著长上影线时调用。用于推演主力拉高动能耗尽、假突破诱多与顶背离抛压风险。",
            "parameters": {
                "type": "object",
                "properties": {
                    "stock_code": {"type": "string", "description": "股票代码"},
                    "close_price": {"type": "number", "description": "当前收盘价"},
                    "upper_shadow_pct": {"type": "number", "description": "上影线占股价比例(%)"}
                },
                "required": ["stock_code"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "analyze_fixed_asset_depreciation_flood",
            "description": "【Move 1.3 实证稳健防雷】当重资产/科技制造企业固定资产大幅扩张(>20%)而在建工程转固导致刚性折旧爆发、销售毛利率显著下滑(>2%)时调用。用于推演固定资产负杠杆与中线业绩阴跌风险。",
            "parameters": {
                "type": "object",
                "properties": {
                    "fixed_asset_yoy": {"type": "number", "description": "固定资产同比增速(%)"},
                    "gross_margin_drop": {"type": "number", "description": "毛利率较前期下滑百分点"}
                }
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "analyze_cyclical_turnaround_inflection",
            "description": "【Move 3.2 实证强进攻】当大宗周期龙头公司处于行业极度绝境、扣非大幅亏损(>5000万)但当期亏损较上期明显收窄(大亏减亏拐点)时调用。用于论证周期破净筑底、最差时刻已过的困境反转逻辑。",
            "parameters": {
                "type": "object",
                "properties": {
                    "deduct_netprofit_curr": {"type": "number", "description": "当期扣非净利润(万元)"},
                    "deduct_netprofit_prev": {"type": "number", "description": "上期扣非净利润(万元)"}
                }
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "analyze_chip_resistance_breakdown",
            "description": "【Move 8.4A 二阶门禁真见顶】当股价在密集筹码峰上沿(80%分位数)放量长上影滞涨后，次日(T1)收盘价跌破 T0 最低价或失守 MA5 均线时调用。用于确认真见顶确立并执行果断避险平仓。",
            "parameters": {
                "type": "object",
                "properties": {
                    "breakdown_type": {"type": "string", "description": "跌破类型: 破T0最低价 或 跌破MA5"}
                }
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "trap_breakout_catcher",
            "description": "【Move 8.2 高危陷阱拦截器】当价格看似放量大阳线突破布林带或收敛通道时调用。实证证明在 A 股存量博弈中假突破洗盘亏损率高达 62.1% (p=0.0000)。用于发出严厉追高陷阱警告！",
            "parameters": {
                "type": "object",
                "properties": {
                    "bandwidth": {"type": "number", "description": "布林通道宽度"},
                    "volume_ratio": {"type": "number", "description": "放量倍数"}
                }
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "trap_second_fake_rebound",
            "description": "【Move 8.4B 假反包陷阱拦截器】当长上影滞涨次日出现所谓的'放量仙人指路反包'时调用。实证测试胜率仅 31.7%，T+20 中位数暴亏 -7.00% (p=0.0002)。用于拦截'仙人指路主升'冲动！",
            "parameters": {
                "type": "object",
                "properties": {
                    "rebound_ratio": {"type": "number", "description": "反包实体收复比例"}
                }
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "analyze_financial_statement_divergence",
            "description": "【Tier 2 多空辩论线索】当发现财报出现'研发资本化/应收与现金流背离(Move 1.1)'、'合同负债蓄水池枯竭(Move 2.1)'或'买量成本侵蚀净利率(Move 2.2)'时调用。用于交由大模型深入查阅附注定性辩论。",
            "parameters": {
                "type": "object",
                "properties": {
                    "divergence_type": {"type": "string", "description": "背离类型: Move_1.1 / Move_2.1 / Move_2.2 / Move_3.1"},
                    "detail_findings": {"type": "string", "description": "财报异常科目特征"}
                },
                "required": ["divergence_type"]
            }
        }
    }
]

def execute_move_tool(tool_name: str, arguments: dict, fact_dict: dict, radar_results: Optional[dict] = None) -> Dict[str, Any]:
    """
    执行大模型调用的专家分析动作工具，返回带有统计学实证支撑的因果逻辑约束框架 M*
    """
    tech = fact_dict.get("technical_metrics", {})
    fund = fact_dict.get("fundamental_metrics", {})
    close = tech.get("close", 0.0)

    if tool_name == "analyze_dividend_crowding_peak":
        return {
            "move_id": "Move_6.1",
            "title": "红利资产拥挤度见顶与溢价利差收窄 (实证强避险)",
            "posture": "SHORT",
            "evidence": "中证800全样本 446 次测试，中位数超额 -2.49%，避险胜率 58.1%，Wilcoxon Z=+2.437 (p=0.0148)",
            "core_logic": "防御类高股息资产在缺乏业绩弹性驱动下出现资金过度抱团拉升，股息率性价比被严重压缩至极值，极易引发抱团松动与补跌下杀。",
            "watcher_rule": "【观望者防线】绝对禁止在抱团高位盲目将红利当避风港买入，需耐心等待估值利差修复至历史均值附近。",
            "holder_rule": "【持仓者策略】股息溢价已被前期涨幅过度透支，建议果断逢高止盈兑现，降低防御性仓位敞口。"
        }
    elif tool_name == "analyze_top_divergence_breakout_trap":
        return {
            "move_id": "Move_8.1",
            "title": "高位量价顶背离与假突破诱多 (实证强避险)",
            "posture": "SHORT",
            "evidence": "中证800全样本 625 次测试，中位数超额 -1.75%，避险胜率 56.6%，Wilcoxon Z=+2.498 (p=0.0125)",
            "core_logic": f"标的现价 `{close}` 创阶段新高但量能大幅缩量，且伴随明显长上影线。量价出现背离，显示主力缺乏向上推升意愿，多为诱多出货。",
            "watcher_rule": "【观望者防线】严禁在缩量长上影形态下冲动追高，必须等待有效放量站稳上影线高点上方方可右侧观察。",
            "holder_rule": "【持仓者策略】立即收紧动态跟踪止盈线，将 5 日均线设为第一防线，跌破则优先平仓规避回撤。"
        }
    elif tool_name == "analyze_fixed_asset_depreciation_flood":
        return {
            "move_id": "Move_1.3",
            "title": "重资产转固折旧洪峰与固定资产负杠杆 (稳健防雷)",
            "posture": "SHORT",
            "evidence": "中证800全样本 497 次测试，中位数超额 -1.24%，避险胜率 55.5%，稳健规避利润侵蚀期阴跌",
            "core_logic": "大额在建工程集中转固导致固定资产陡增，折旧费用激增且新产能未完全释放，毛利率显著受挫，形成固定资产负杠杆效应。",
            "watcher_rule": "【观望者防线】产能消化期通常持续 2~4 个季度，切忌过早左侧抄底，需等待单季毛利率企稳回升。",
            "holder_rule": "【持仓者策略】利润端将面临刚性折旧压力，若持仓成本偏高，应利用反弹机会逐步腾挪仓位。"
        }
    elif tool_name == "analyze_cyclical_turnaround_inflection":
        return {
            "move_id": "Move_3.2",
            "title": "周期绝境大亏减亏与困境反转拐点 (实证强进攻)",
            "posture": "LONG",
            "evidence": "中证800全样本 200 次测试，T+20 原始均值超额 +2.19%，中位数超额 +1.02%，看多胜率 54.0% (p=0.0559)",
            "core_logic": "符合大宗周期经典的'至暗时刻已过'逆向投资逻辑：深度破净叠加单季亏损明显收窄，行业出清与供需边际改善确立。",
            "watcher_rule": "【观望者防线】可在控制仓位前提下左侧分批布局，逢低吸纳，享受行业供给侧出清后的盈利弹性重估。",
            "holder_rule": "【持仓者策略】周期最底部阶段已基本度过，坚守底仓并依托破净支撑位持有，不可在反转初期盲目割肉。"
        }
    elif tool_name == "analyze_chip_resistance_breakdown":
        return {
            "move_id": "Move_8.4A",
            "title": "密集筹码峰滞涨破位确认 (二阶真见顶)",
            "posture": "SHORT",
            "evidence": "二阶门禁判定，T1跌破T0最低点或MA5，滤除 70% 假信号，中位数超额稳健负偏态",
            "core_logic": "在历史密集成交区受阻后次日迅速失守短期均线，套牢盘抛压确立，主力试盘失败转入下行波段。",
            "watcher_rule": "【观望者防线】阻力位套牢盘严重压制，绝对不可盲目介入，等待回撤到底部支撑区间。",
            "holder_rule": "【持仓者策略】二阶确认已击穿防守位，必须坚决执行止损或减仓风控，切忌抱有侥幸心理。"
        }
    elif tool_name == "trap_breakout_catcher":
        return {
            "move_id": "Move_8.2",
            "title": "传统通道大阳线突破诱多陷阱 (高危拦截)",
            "posture": "TRAP_WARNING",
            "evidence": "全样本测试 1,548 次，亏损率高达 62.1%，T+20 平均超额 -1.44% (t=-8.549, p=0.0000)",
            "core_logic": "放量突破之后回落的比例较高，不宜把单日突破当成趋势确认。",
            "watcher_rule": "【观望者防线】绝对严禁在放量大阳线当日追高！必须等待 2~3 个交易日缩量回踩不破方可轻仓试探。",
            "holder_rule": "【持仓者策略】若手中持有该标的，大阳线冲高反而是绝佳的高抛止盈窗口，谨防次日反手洗盘。"
        }
    elif tool_name == "trap_second_fake_rebound":
        return {
            "move_id": "Move_8.4B",
            "title": "仙人指路假反包诱多陷阱 (高危拦截)",
            "posture": "TRAP_WARNING",
            "evidence": "实测胜率仅 31.7%，亏损率高达 68.3%，T+20 中位数暴亏 -7.00% (Wilcoxon p=0.0002)",
            "core_logic": "长上影滞涨后次日的所谓放量反包，在弱市中有近七成为主力制造流动性以便在更高位置二次出货的陷阱。",
            "watcher_rule": "【观望者防线】严禁将反包形态作为主升浪介入依据，极高概率成为山顶接盘者。",
            "holder_rule": "【持仓者策略】利用反包冲高的第二高点果断离场，兑现利润或斩断风险。"
        }
    elif tool_name == "analyze_financial_statement_divergence":
        dtype = arguments.get("divergence_type", "Move_1.1")
        return {
            "move_id": dtype,
            "title": f"财报科目微观背离深度辩论 ({dtype})",
            "posture": "DEBATE_PROMPT",
            "evidence": "财报微观数据异动，交由大模型深入查阅附注定性辩论",
            "core_logic": arguments.get("detail_findings", "财报经营现金流与营业收入/净利润出现明显背离。"),
            "watcher_rule": "【观望者防线】审视财报附注中坏账计提与真实销售回款，防范财务质量瑕疵。",
            "holder_rule": "【持仓者策略】关注下一期季报/年报现金流改善情况，若恶化需降低中线仓位。"
        }
    else:
        # 通用保底工具
        p_sup = tech.get("support_resistance", {}).get("p_support", 0.0)
        p_res = tech.get("support_resistance", {}).get("p_resistance", 0.0)
        return {
            "move_id": "MOVE_GENERAL",
            "title": "综合技术通道与基本面估值中枢研判",
            "posture": "NEUTRAL",
            "evidence": "常态化量价与估值指标",
            "core_logic": f"股价在支撑位 `{p_sup}` 与阻力位 `{p_res}` 之间震荡整固，均线系统处于中性过渡阶段。",
            "watcher_rule": f"建议观望为主，下方关注支撑位 `{p_sup}` 的回踩企稳情况。",
            "holder_rule": f"持股观察，上方以阻力位 `{p_res}` 作为动态止盈目标。"
        }
