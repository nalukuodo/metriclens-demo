"""
意图识别与标的路由模块 (query_router.py)
对应 Workflow Stage 1:
- 支持接收自然语言（如: "请问 600519 茅台怎么样，当前值得关注还是持仓卖出？"）
- 支持接收标准股票代码 (如: "600519", "000858")
- 支持直接解析 FinReportBench 的标准 Query Card JSON
"""

import os
import re
import json
from typing import Dict, Any

from analysis_clock import resolve_analysis_cutoff
from user_profile import resolve_user_profile

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
STOCKS_CSV = os.path.join(DATA_DIR, "csi800_stocks.csv")

class QueryRouter:
    def __init__(self, stocks_csv: str = STOCKS_CSV):
        self.stocks_map = {}
        # 1. 优先从已纳入 Git 的 stock_profiles.json 中加载 800 只标的字典
        profiles_json = os.path.join(DATA_DIR, "stock_profiles.json")
        if os.path.exists(profiles_json):
            try:
                import json
                with open(profiles_json, "r", encoding="utf-8") as f:
                    p_data = json.load(f)
                    for code, info in p_data.items():
                        if isinstance(info, dict) and "name" in info:
                            self.stocks_map[str(code).zfill(6)] = str(info["name"])
            except Exception:
                pass

        # 2. 如果存在 stocks_csv 则合并更新
        if os.path.exists(stocks_csv):
            try:
                import pandas as pd

                df = pd.read_csv(stocks_csv, dtype={"code": str})
                for _, row in df.iterrows():
                    self.stocks_map[str(row["code"]).zfill(6)] = str(row["name"])
            except Exception:
                pass

    def route(self, query_input: Any, *, as_of=None, edition=None, user_profile=None,
              quiz_answers=None) -> Dict[str, Any]:
        card = query_input if isinstance(query_input, dict) else {}
        if isinstance(query_input, dict):
            result = self._parse_benchmark_card(card)
        else:
            result = self._route_text(query_input)

        as_of = as_of if as_of is not None else card.get("as_of")
        edition = edition if edition is not None else card.get("edition")
        target_date = card.get("target_date") or (result["target_date"] if as_of is None else None)
        cutoff = resolve_analysis_cutoff(target_date, as_of=as_of, edition=edition).to_dict()
        result.update(
            target_date=cutoff["requested_date"],
            requested_date=cutoff["requested_date"],
            as_of=cutoff["as_of"],
            edition=cutoff["edition"],
            cutoff=cutoff,
            user_profile=resolve_user_profile(user_profile, quiz_answers),
        )
        return result

    def _route_text(self, query_input: Any) -> Dict[str, Any]:
        """
        解析输入意图，输出标准数据契约:
        {
            "stock_code": "600519",
            "stock_name": "贵州茅台",
            "target_date": "2025-12-31",
            "user_intent": "全面诊断",
            "requested_perspectives": ["watcher", "holder"]
        }
        """
        text = str(query_input).strip()

        # 2. 如果直接传入股票代码 (6位数字，支持前后接汉字)
        match_code = re.search(r"(?:^|[^\d])([0368]\d{5})(?:[^\d]|$)", text)
        if match_code:
            code = match_code.group(1)
            name = self.stocks_map.get(code, "A股标的")
            return {
                "stock_code": code,
                "stock_name": name,
                "raw_query": text,
                "target_date": "2025-12-31",
                "requested_perspectives": ["watcher", "holder"]
            }

        # 3. 如果包含股票简称（优先完全包含全名，避免前缀误伤）
        # 比如 "宁德时代" 必须匹配 300750，而不是被 "时代电气" 抢占
        for code, name in self.stocks_map.items():
            if name in text:
                return {
                    "stock_code": code,
                    "stock_name": name,
                    "raw_query": text,
                    "target_date": "2025-12-31",
                    "requested_perspectives": ["watcher", "holder"]
                }

        # 其次尝试前 2~3 个字匹配
        for code, name in self.stocks_map.items():
            if len(name) >= 3 and name[:3] in text:
                return {
                    "stock_code": code,
                    "stock_name": name,
                    "raw_query": text,
                    "target_date": "2025-12-31",
                    "requested_perspectives": ["watcher", "holder"]
                }

        # 默认兜底示例（贵州茅台）
        return {
            "stock_code": "600519",
            "stock_name": self.stocks_map.get("600519", "贵州茅台"),
            "raw_query": text,
            "target_date": "2025-12-31",
            "requested_perspectives": ["watcher", "holder"]
        }

    def _parse_benchmark_card(self, card: dict) -> Dict[str, Any]:
        query_text = card.get("query", "")
        res = self._route_text(query_text)
        res["benchmark_task_id"] = card.get("task_id", "custom")
        res["target_report_type"] = card.get("target_report_type", "comment_report")
        return res

if __name__ == "__main__":
    router = QueryRouter()
    print("Test 1 (Code):", router.route("请帮我分析 000858 这个票"))
    print("Test 2 (Name):", router.route("宁德时代最近怎么样，适合建仓吗？"))
    print("Test 3 (Default):", router.route("600519"))
