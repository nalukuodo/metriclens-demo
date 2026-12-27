"""
MetricLens 智能投研系统配置中心 (pipeline_config.py)
定义模型端点、超时重试策略、合规黑名单与 Benchmark 标的池
"""

import os
import urllib.request
import json
from typing import Dict, Any, Optional

from analysis_clock import EDITION_TIMES

DEFAULT_ABLATION_MODE = "legacy"
SUPPORTED_ABLATION_MODES = ("legacy", "A0", "A1", "A2", "A3")
DEFAULT_EVENT_CLOCK_ENABLED = False
DEFAULT_EVENING_CUTOFF_TIME = EDITION_TIMES["evening"]

DEFAULT_LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "http://127.0.0.1:8003/v1")
DEFAULT_LLM_MODEL = os.environ.get("LLM_MODEL_NAME", "qwen38")
DEFAULT_LLM_API_KEY = os.environ.get("LLM_API_KEY", "EMPTY")

_PROJECT_DATA_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "data"))


def resolve_data_dir() -> str:
    """默认使用随仓库交付的样例，可指定独立的行情与财务数据目录。"""
    return os.environ.get("METRICLENS_DATA_DIR") or _PROJECT_DATA_DIR


# 上交所题二合规黑名单词汇（严禁在报告中出现此类诱导或绝对化表述）
ILLEGAL_RECOMMENDATION_WORDS = [
    "强烈推荐", "买入评级", "强力买入", "目标价", "稳赚", "必涨", "翻倍牛股",
    "抄底必胜", "包赚不赔", "绝对收益", "明日涨停", "无脑入场"
]

# Benchmark 跨行业与形态十股代表池
BENCHMARK_STOCKS = [
    {"code": "600519", "name": "贵州茅台", "type": "消费核心白马 / ROE均值回归与渠道承压"},
    {"code": "601398", "name": "工商银行", "type": "高股息红利 / 拥挤度与利差防御"},
    {"code": "600028", "name": "中国石化", "type": "大宗周期龙头 / 周期峰谷波动"},
    {"code": "300750", "name": "宁德时代", "type": "新能源重资产制造 / 转固折旧负杠杆"},
    {"code": "002594", "name": "比亚迪",   "type": "制造出海与一体化 / 成本剪刀差扩张"},
    {"code": "603179", "name": "新泉股份", "type": "成长制造 / 通道与筹码博弈检验"},
    {"code": "000001", "name": "平安银行", "type": "金融破净资产 / 周期筑底反转"},
    {"code": "601088", "name": "中国神华", "type": "煤炭能源 / 红利溢价利差收窄"},
    {"code": "600030", "name": "中信证券", "type": "高Beta非银金融 / 顶背离假突破测试"},
    {"code": "002475", "name": "立讯精密", "type": "消费电子硬件制造 / 去库补库拐点"}
]

def check_llm_health(
    base_url: str = DEFAULT_LLM_BASE_URL,
    timeout: int = 5,
    api_key: Optional[str] = None,
) -> bool:
    """快速检查 LLM 服务（本地 vLLM 或商业 API）是否健康响应"""
    models_url = f"{base_url.rstrip('/')}/models"
    headers = {"User-Agent": "MetricLens-Probe"}
    key = api_key if api_key is not None else os.environ.get("LLM_API_KEY", DEFAULT_LLM_API_KEY)
    if key and key != "EMPTY":
        headers["Authorization"] = f"Bearer {key}"
    try:
        req = urllib.request.Request(models_url, headers=headers)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode('utf-8'))
                return bool(data.get("data"))
    except Exception:
        return False
    return False

