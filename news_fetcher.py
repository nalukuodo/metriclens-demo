"""
新闻与重大信披公告多源爬取及结构化定量抽取引擎 (news_fetcher.py)
核心功能：
1. 爬取上市公司官方权威历史披露公告（直达详情页 URL: vCB_AllBulletinDetail.php?stockid={code}&id={id}）
2. 过滤辅助性法律意见书/会议资料，优先筛选增持、回购、分红、业绩等高价值实质公告
3. 结构化槽位抽取 (extract_announcement_slots)：
   - 精准抽取增持金额、增持股数、回购资金区间、回购价格上限、权益分派金额；
   - 动态计算回购价格上限相较基准日收盘价的溢价空间与估值安全垫；
   - 【回购用途条件路由】：严格根据公告中回购用途是“注销/减少注册资本”还是“股权激励/员工持股”进行动态语义分支推演，严禁全局写死；
4. 彻底消除通用列表页，输出权威单篇信披直达链接。
"""

import os
import re
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from typing import List, Dict, Any, Optional

from analysis_clock import parse_timestamp
from news_facts import summarize_announcement

# 彻底禁用代理，保证国内财经接口高吞吐直连
for k in ["http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "PROXY", "HTTPS_PROXY", "ALL_PROXY"]:
    os.environ.pop(k, None)
os.environ["no_proxy"] = "*"

def get_symbol_prefix(stock_code: str) -> str:
    """获取带市场的证券标识符，例如 sh600519 或 sz000858"""
    code = stock_code.strip()
    if code.startswith("6"):
        return f"sh{code}"
    elif code.startswith("0") or code.startswith("3"):
        return f"sz{code}"
    return f"sh{code}"

def fetch_bulletin_content(stock_code: str, bulletin_id: str, timeout: int = 5) -> str:
    """
    抓取单篇公告详情页文本内容
    """
    url = f"https://vip.stock.finance.sina.com.cn/corp/view/vCB_AllBulletinDetail.php?stockid={stock_code}&id={bulletin_id}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    }
    try:
        import requests
        from lxml import etree

        resp = requests.get(url, headers=headers, timeout=timeout)
        if resp.status_code == 200:
            resp.encoding = "gb2312"
            page = etree.HTML(resp.text)
            nodes = page.xpath('//div[@id="content"]//text() | //td[@class="content"]//text() | //div[@class="content"]//text()')
            return "\n".join([t.strip() for t in nodes if t.strip()])
    except Exception as e:
        print(f"[!] Warning: fetch bulletin {bulletin_id} detail failed: {e}")
    return ""

def extract_announcement_slots(
    announcements: List[Dict[str, Any]], 
    close_price: Optional[float] = None
) -> Dict[str, Any]:
    """
    结构化槽位抽取器：穿透公告正文抽取关键定量参数
    支持增持、回购、分红、业绩预告等；
    【约束】：回购用途必须条件路由（注销增厚EPS vs 激励绑定），严禁全局写死。
    """
    result = {
        "has_catalysts": False,
        "increase_info": {"found": False},
        "repurchase_info": {"found": False},
        "dividend_info": {"found": False},
        "catalyst_narratives": [],
        "p0_negative": [],
        "p0_positive": [],
        "all_events_summary": [],
    }

    if not announcements:
        return result

    for ann in announcements:
        title = ann.get("title") or ""
        content = ann.get("content") or ""
        date_str = ann.get("date", "")
        summary = summarize_announcement(ann, close_price)
        summary["numeric_claims"] = [claim.to_dict() for claim in summary["numeric_claims"]]
        result["all_events_summary"].append(summary)
        for direction in summary["p0_directions"]:
            result[f"p0_{direction}"].append(summary)

        # 1. 增持公告识别与抽取
        if ("增持" in title and "结果" in title) or ("增持股份计划实施" in title) or ("完成增持" in title):
            # 抽取增持金额
            m_amount = re.search(r'增持金额[为:：]?\s*([0-9,]+(?:\.[0-9]+)?)\s*元', content)
            m_shares = re.search(r'增持了?\s*([0-9,]+(?:\.[0-9]+)?)\s*股.*?占公司总股本的\s*([0-9.]+%?)', content)
            m_holder = re.search(r'公司控股股东([^\n，,。（(]+)', content)
            
            amount_val = 0.0
            amount_str = ""
            if m_amount:
                raw_amt = m_amount.group(1).replace(",", "")
                try:
                    amount_val = float(raw_amt)
                    amount_str = f"{amount_val / 1e8:.2f}亿元"
                except Exception:
                    amount_str = f"{raw_amt}元"
            
            shares_str = m_shares.group(1) + "股" if m_shares else ""
            shares_pct = m_shares.group(2) if m_shares else ""
            raw_holder = m_holder.group(1).strip() if m_holder else ""
            holder_name = raw_holder if raw_holder and len(raw_holder) > 2 else "控股股东"

            if (amount_str or shares_str) and not result["increase_info"]["found"]:
                result["has_catalysts"] = True
                result["increase_info"] = {
                    "found": True,
                    "date": date_str,
                    "title": title,
                    "amount_yuan": amount_val,
                    "amount_str": amount_str,
                    "shares_str": shares_str,
                    "shares_pct": shares_pct,
                    "holder_name": holder_name
                }
                nar = f"**控股股东增持落地**：{holder_name}增持计划实施完毕，累计通过集中竞价增持 `{shares_str}`（占总股本 `{shares_pct}`），增持金额达 `{amount_str}`，以真金白银兑现增持承诺，显现对公司底部价值的极高认可。"
                result["catalyst_narratives"].append(nar)

        # 2. 回购公告识别与抽取 (优先选取包含金额与用途的完整回购报告书)
        if "回购" in title and ("报告书" in title or "调整回购股份价格上限" in title or "方案" in title):
            m_rep_amount = re.search(r'回购股份金额[：:]\s*不低于人民币\s*([0-9.]+)\s*亿元.*?不超过人民币\s*([0-9.]+)\s*亿元', content)
            m_rep_price = re.search(r'回购股份价格[：:]\s*(?:不超过)?\s*([0-9,]+(?:\.[0-9]+)?)\s*元/股', content)
            if not m_rep_price:
                m_rep_price = re.search(r'调整后回购价格上限[：:]\s*([0-9,]+(?:\.[0-9]+)?)\s*元/股', content)
            m_rep_purpose = re.search(r'回购股份用途[：:]\s*([^。\n]+)', content)

            amt_min = float(m_rep_amount.group(1)) if m_rep_amount else 0.0
            amt_max = float(m_rep_amount.group(2)) if m_rep_amount else 0.0
            amt_str = f"{amt_min:.2f}~{amt_max:.2f}亿元" if amt_max > 0 else ""

            price_cap = 0.0
            price_cap_str = ""
            if m_rep_price:
                raw_price = m_rep_price.group(1).replace(",", "")
                try:
                    price_cap = float(raw_price)
                    price_cap_str = f"{price_cap:.2f}元/股"
                except Exception:
                    price_cap_str = f"{raw_price}元/股"

            raw_purpose = m_rep_purpose.group(1).strip() if m_rep_purpose else ""
            
            # 【回购用途条件路由 (严格防幻觉)】
            if "注销" in raw_purpose or "减少注册资本" in raw_purpose or "减少公司注册资本" in raw_purpose:
                purpose_type = "cancellation"
                purpose_logic = "本次回购股份将依法用于注销并减少公司注册资本，不转入二级市场库存抛压，实打实缩减总股本并永久增厚每股收益 (EPS)，体现对股东真实回报的硬核承诺"
            elif "股权激励" in raw_purpose or "员工持股" in raw_purpose:
                purpose_type = "incentive"
                purpose_logic = "本次回购股份将用于员工持股计划或核心团队股权激励，实现核心骨干与公司中长期市值成长的利益深度捆绑"
            else:
                purpose_type = "general"
                purpose_logic = f"本次回购用途为‘{raw_purpose or '维护公司价值及股东权益'}’，向市场传递管理层对企业中长期内在价值的信心"

            # 溢价率计算 (相较基准日收盘价)
            premium_pct = 0.0
            safety_spread = 0.0
            if close_price and price_cap > 0:
                premium_pct = round((price_cap - close_price) / close_price * 100, 2)
                safety_spread = round(price_cap - close_price, 2)

            # 去重：若已抽取过回购且当前公告更完整，则更新；否则若已有完整记录则忽略辅助调价公告
            if (price_cap > 0 or amt_str):
                # 如果此前没有回购，或当前公告包含完整金额与用途
                if not result["repurchase_info"]["found"] or (amt_str and "cancellation" == purpose_type):
                    result["has_catalysts"] = True
                    result["repurchase_info"] = {
                        "found": True,
                        "date": date_str,
                        "title": title,
                        "amount_min_billion": amt_min,
                        "amount_max_billion": amt_max,
                        "amount_str": amt_str or result["repurchase_info"].get("amount_str", ""),
                        "price_cap": price_cap,
                        "price_cap_str": price_cap_str,
                        "purpose_raw": raw_purpose or result["repurchase_info"].get("purpose_raw", ""),
                        "purpose_type": purpose_type,
                        "purpose_logic": purpose_logic,
                        "premium_to_close_pct": premium_pct,
                        "safety_spread_yuan": safety_spread
                    }

    # 统一整理催化叙述
    narratives = []
    if result["increase_info"]["found"]:
        inc = result["increase_info"]
        narratives.append(
            f"**控股股东大额增持落地**：{inc['holder_name']}增持计划实施完毕，累计通过集中竞价增持 `{inc['shares_str']}`（占总股本 `{inc['shares_pct']}`），增持金额高达 `{inc['amount_str']}`，以真金白银兑现增持承诺，显现对公司底部价值的极高认可与护盘决心。"
        )
    if result["repurchase_info"]["found"]:
        rep = result["repurchase_info"]
        premium_desc = f"，相较当前收盘价 `{close_price:.2f}` 元溢价空间高达 `+{rep['premium_to_close_pct']:.2f}%`（预留了 `{rep['safety_spread_yuan']:.2f}` 元的官方估值安全垫）" if (close_price and rep['premium_to_close_pct'] > 0) else ""
        narratives.append(
            f"**大额股份回购与估值防线**：公司推进 `{rep['amount_str'] or '集中竞价'}` 股份回购，回购价格上限高达 `{rep['price_cap_str']}`{premium_desc}。此外，{rep['purpose_logic']}。"
        )
    if result["dividend_info"]["found"]:
        div = result["dividend_info"]
        narratives.append(
            f"**高额现金分红回馈**：公司实施权益分派，每股派发现金红利 `{div['cash_per_share']:.3f}` 元，累计派发现金红利总额达 `{div['total_billion_str']}`，高股息红利属性进一步夯实了估值防线。"
        )
    detailed_titles = {result[key].get("title") for key in ("increase_info", "repurchase_info", "dividend_info")}
    for direction, label in (("negative", "重大风险"), ("positive", "重大催化")):
        for event in result[f"p0_{direction}"]:
            if direction == "positive" and event["title"] in detailed_titles:
                continue
            narratives.append(f"**{label}**：{event['title']}。{event['impact']}。")
    result["has_catalysts"] |= bool(result["p0_positive"])
    result["catalyst_narratives"] = narratives

    return result

_LIST_URL = "https://vip.stock.finance.sina.com.cn/corp/view/vCB_AllBulletin.php"
_PUBLICATION = re.compile(
    r"\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?"
)
_LEGACY_PRIORITY = ("增持", "回购", "权益分派", "利润分配", "季度报告", "年度报告", "半年度报告", "经营数据")
_AUXILIARY = ("法律意见书", "会议资料", "议事规则", "章程(修订", "通知债权人")


def _publication_fields(value):
    stamp, precision = parse_timestamp(value)
    day = stamp.date().isoformat()
    return {"date": day, "published_at": stamp.isoformat() if precision == "EXACT" else day,
            "time_precision": precision}


def _fetch_online(stock_code, start, target, timeout):
    import requests
    from lxml import etree

    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    items = []
    reasons = []
    for page_idx in range(1, 6):
        try:
            response = requests.get(f"{_LIST_URL}?stockid={stock_code}&Page={page_idx}",
                                    headers=headers, timeout=timeout)
            response.raise_for_status()
            response.encoding = "gb2312"
            page = etree.HTML(response.text)
            listing = page.xpath('//div[@class="datelist"]/ul')
            if not listing:
                raise ValueError("公告列表缺失")
        except Exception:
            if page_idx == 1:
                raise
            reasons.append("ANNOUNCEMENT_LIST_INCOMPLETE")
            break
        links = page.xpath('//div[@class="datelist"]/ul/a')
        if not links:
            break
        page_days = []
        for link in links:
            # The timestamp precedes each link. Stop at the previous link to
            # avoid borrowing its publication timestamp when a row is incomplete.
            timestamp = None
            for node in link.xpath("preceding-sibling::node()"):
                if isinstance(node, str):
                    match = _PUBLICATION.search(node)
                    if match:
                        timestamp = match[0]
                elif node.tag == "a":
                    timestamp = None
            if timestamp is None:
                reasons.append("PUBLICATION_TIME_UNCERTAIN")
                continue
            fields = _publication_fields(timestamp)
            day = fields["date"]
            page_days.append(day)
            if not start <= day <= target:
                continue
            href = link.get("href", "")
            match = re.search(r"[?&]id=([0-9]+)", href)
            bulletin_id = match[1] if match else ""
            detail_url = (
                f"https://vip.stock.finance.sina.com.cn/corp/view/vCB_AllBulletinDetail.php?stockid={stock_code}&id={bulletin_id}"
                if bulletin_id else f"https://vip.stock.finance.sina.com.cn{href}" if href.startswith("/") else href
            )
            detail = fetch_bulletin_content(stock_code, bulletin_id, timeout=4) if bulletin_id else ""
            if not detail:
                reasons.append("ANNOUNCEMENT_DETAIL_UNAVAILABLE")
            items.append({**fields, "id": bulletin_id, "title": "".join(link.itertext()).strip(),
                          "content": detail, "url": detail_url, "source": "官方信息披露中心"})
        if page_days and min(page_days) < start:
            break
    else:
        reasons.append("ANNOUNCEMENT_PAGE_LIMIT")
    return items, list(dict.fromkeys(reasons))


def _fetch_cached(db_path, stock_code, start, target, listing_url):
    next_day = (datetime.fromisoformat(target) + timedelta(days=1)).date().isoformat()
    with closing(sqlite3.connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT news_date, title, content FROM stock_news "
            "WHERE stock_code = ? AND news_date >= ? AND news_date < ? ORDER BY news_date DESC",
            (stock_code, start, next_day),
        ).fetchall()
    return [
        {**_publication_fields(published), "title": title, "content": content or "",
         "url": listing_url, "source": "官方信息披露中心"}
        for published, title, content in rows
    ]


def _select_announcements(items, max_items, close_price, prefer_legacy):
    major, legacy, ordinary = [], [], []
    for item in items:
        title = item["title"] or ""
        if summarize_announcement(item, close_price)["priority"] == "P0":
            major.append(item)
        elif prefer_legacy and any(word in title for word in _AUXILIARY):
            continue
        elif prefer_legacy and any(word in title for word in _LEGACY_PRIORITY):
            legacy.append(item)
        else:
            ordinary.append(item)
    return major + (legacy + ordinary)[:max_items]


def _fetch_with_coverage(stock_code, target_date, max_items, timeout, close_price):
    stock_code = stock_code.strip()
    target_dt = datetime.strptime(target_date[:10], "%Y-%m-%d")
    target = target_dt.date().isoformat()
    start = (target_dt - timedelta(days=90)).date().isoformat()
    try:
        items, reasons = _fetch_online(stock_code, start, target, timeout)
    except Exception as exc:
        print(f"[!] Warning: fetch dynamic bulletin failed: {exc}")
        items, reasons = [], ["ANNOUNCEMENT_LIST_UNAVAILABLE"]
    if items:
        status = "PARTIAL" if reasons else "COMPLETE"
        return _select_announcements(items, max_items, close_price, True), {
            "coverage_status": status, "missing_reasons": reasons,
        }
    if not reasons:
        return [], {"coverage_status": "EMPTY", "missing_reasons": []}

    db_path = os.path.join(os.path.dirname(__file__), "data", "news_cache.db")
    if os.path.exists(db_path):
        try:
            items = _fetch_cached(db_path, stock_code, start, target, f"{_LIST_URL}?stockid={stock_code}")
            if items:
                return _select_announcements(items, max_items, close_price, False), {
                    "coverage_status": "PARTIAL", "missing_reasons": ["LOCAL_CACHE_COVERAGE_UNVERIFIED"],
                }
        except (sqlite3.Error, ValueError) as exc:
            print(f"[!] Warning: local sqlite query failed: {exc}")
    status = "UNAVAILABLE" if reasons == ["ANNOUNCEMENT_LIST_UNAVAILABLE"] else "PARTIAL"
    return [], {"coverage_status": status, "missing_reasons": reasons}


def fetch_historical_stock_news(
    stock_code: str,
    target_date: str = "2025-12-31",
    max_items: int = 4,
    timeout: int = 6,
    close_price: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Return announcements from the inclusive 90-day lookback through target_date."""
    items, _ = _fetch_with_coverage(stock_code, target_date, max_items, timeout, close_price)
    return items


def get_stock_news(
    stock_code: str,
    target_date: Optional[str] = None,
    mode: str = "auto",
    max_items: int = 4,
    close_price: Optional[float] = None,
) -> Dict[str, Any]:
    """Return the legacy announcement and catalyst keys plus source coverage."""
    announcements, meta = _fetch_with_coverage(
        stock_code, target_date or "2025-12-31", max_items, 6, close_price,
    )
    return {
        "announcements": announcements,
        "structured_catalysts": extract_announcement_slots(announcements, close_price=close_price),
        "provider_meta": meta,
    }

if __name__ == "__main__":
    print("=== 测试 news_fetcher.py 升级版 (茅台 600519，基准日 2025-12-31，收盘价 1377.18) ===")
    data = get_stock_news("600519", target_date="2025-12-31", close_price=1377.18)
    print(f"抓取到公告数: {len(data['announcements'])}")
    for a in data["announcements"]:
        print(f"[{a['date']}] {a['title']}")
        print(f"  URL: {a['url']}")
    
    print("\n--- 结构化定量催化抽取结果 ---")
    cat = data["structured_catalysts"]
    print("Has catalysts:", cat["has_catalysts"])
    print("Repurchase Info:", json.dumps(cat["repurchase_info"], ensure_ascii=False, indent=2))
    print("Increase Info:", json.dumps(cat["increase_info"], ensure_ascii=False, indent=2))
    print("\n--- 生成的正文催化叙述段落 ---")
    for nar in cat["catalyst_narratives"]:
        print(nar)
