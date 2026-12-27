#!/usr/bin/env python3
"""
申万行业投研知识图谱路由引擎 (config/industry_kb.py)
实现“31个一级行业基类兜底 + 重点二级/三级特化覆写”的层级继承（Fallback）机制。
解析股票所属申万行业，动态提供：
1. 杜邦三因子行业拆解指引与周转率/杠杆规律豁免说明 (dupont_guide)
2. 现金流与净现比行业归因指引 (cashflow_guide)
3. 细分赛道最核心的 3 个基本面/经营跟踪指标 (core_metrics)
4. 细分赛道专属真实风险点 (specific_risks)
5. 外行套话黑名单 (blacklist_terms)
"""

import os
import json
from typing import Dict, Any, Optional

DEFAULT_KB_PATH = os.path.join(os.path.dirname(__file__), "sw_industry_kb.json")

class IndustryKnowledgeRouter:
    """
    申万行业投研认知路由与层级继承器
    """
    def __init__(self, kb_path: Optional[str] = None):
        self.kb_path = kb_path or DEFAULT_KB_PATH
        self.kb_data = {}
        self._load_kb()

    def _load_kb(self):
        if os.path.exists(self.kb_path):
            try:
                with open(self.kb_path, "r", encoding="utf-8") as f:
                    self.kb_data = json.load(f)
            except Exception as e:
                print(f"[!] Warning: Failed loading industry kb from {self.kb_path}: {e}")
                self.kb_data = {}

    def resolve(self, industry_str: str) -> Dict[str, Any]:
        """
        按照 sw_l3 -> sw_l2 -> sw_l1 -> default 顺序层级继承匹配
        """
        if not industry_str:
            return self._get_fallback_profile("A股核心成分股")

        clean_ind = industry_str.strip()
        
        # 1. 精确匹配完整字段（如 "食品饮料 / 白酒"）
        if clean_ind in self.kb_data:
            res = dict(self.kb_data[clean_ind])
            res["matched_level"] = "L2_SPECIALIZED"
            res["matched_name"] = clean_ind
            return res

        # 2. 尝试层级切分匹配
        parts = [p.strip() for p in clean_ind.split("/") if p.strip()]
        if len(parts) >= 2:
            l1, l2 = parts[0], parts[1]
            # 尝试 "L1 / L2"
            key_l2 = f"{l1} / {l2}"
            if key_l2 in self.kb_data:
                res = dict(self.kb_data[key_l2])
                res["matched_level"] = "L2_SPECIALIZED"
                res["matched_name"] = key_l2
                return res
            # 尝试单 L2
            if l2 in self.kb_data:
                res = dict(self.kb_data[l2])
                res["matched_level"] = "L2_SPECIALIZED"
                res["matched_name"] = l2
                return res
            # 回退匹配一级 L1 基类
            if l1 in self.kb_data:
                res = dict(self.kb_data[l1])
                res["matched_level"] = "L1_BASE"
                res["matched_name"] = l1
                return res
        elif len(parts) == 1:
            l1 = parts[0]
            if l1 in self.kb_data:
                res = dict(self.kb_data[l1])
                res["matched_level"] = "L1_BASE"
                res["matched_name"] = l1
                return res

        # 3. 模糊前缀匹配 (例如 "食品饮料-白酒" 或 "计算机软件")
        for k in self.kb_data:
            if "/" in k:
                sub_k = k.split("/")[1].strip()
                if sub_k in clean_ind or clean_ind in sub_k:
                    res = dict(self.kb_data[k])
                    res["matched_level"] = "L2_SPECIALIZED"
                    res["matched_name"] = k
                    return res
        for k in self.kb_data:
            if "/" not in k:
                if k in clean_ind or clean_ind in k:
                    res = dict(self.kb_data[k])
                    res["matched_level"] = "L1_BASE"
                    res["matched_name"] = k
                    return res

        # 4. 兜底通用制造业/消费型配置
        return self._get_fallback_profile(clean_ind)

    def _get_fallback_profile(self, ind_name: str) -> Dict[str, Any]:
        return {
            "matched_level": "DEFAULT_FALLBACK",
            "matched_name": ind_name,
            "dupont_guide": "制造业/通用行业遵循典型的 ROE 杜邦三因子拆解，重点关注终端销售净利率、总资产周转率及适度杠杆配置对资本回报的驱动作用。",
            "cashflow_guide": "关注主营业务获现能力（收现比与净现比），重点排查应收账款与存货资金占用情况。",
            "core_metrics": ["主营业务收入及归母净利润增速", "毛利率与期间费用率走势", "经营活动现金流净额及存货周转天数"],
            "specific_risks": ["宏观经济周期波动与下游终端需求走弱", "行业同质化竞争加剧引发价格战", "原材料价格波动侵蚀产品毛利率"],
            "blacklist_terms": []
        }

if __name__ == "__main__":
    router = IndustryKnowledgeRouter()
    print("=== 测试 1: 白酒特化 ===")
    r1 = router.resolve("食品饮料 / 白酒")
    print(r1["matched_level"], r1["matched_name"])
    print(r1["dupont_guide"][:80])
    print(r1["blacklist_terms"])

    print("\n=== 测试 2: 城商行 (回退一级基类) ===")
    r2 = router.resolve("银行 / 城商行")
    print(r2["matched_level"], r2["matched_name"])
    print(r2["core_metrics"])

    print("\n=== 测试 3: 动力电池特化 ===")
    r3 = router.resolve("电力设备 / 电池")
    print(r3["matched_level"], r3["matched_name"])
    print(r3["specific_risks"])

