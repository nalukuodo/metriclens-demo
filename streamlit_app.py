"""Public Streamlit demo for the MetricLens defense."""

import re

import streamlit as st

import demo_engine
from user_profile import ASSESSMENT_QUESTIONS

CLOCK = {
    "AWAITING_REACTION": "等待首个交易时段",
    "REACTION_OBSERVABLE": "可观察披露后行情",
    "POST_CLOSE_UNPRICED": "盘后尚未计价",
    "NO_POST_SESSION": "暂无披露后行情",
    "TIME_UNKNOWN": "披露时间待核",
}
PAGES = ("性格测评", "三池驾驶舱", "单股诊断")
TRIAGE = {"P0": "紧急复核", "P1": "重点跟踪", "P2": "平稳略过"}


st.set_page_config(page_title="MetricLens 演示", page_icon="📈", layout="wide")


@st.cache_resource
def catalog():
    return demo_engine.profiles()


def init_state():
    defaults = catalog()["defaults"]
    st.session_state.setdefault("page", "性格测评")
    st.session_state.setdefault("nav", st.session_state.page)
    st.session_state.setdefault("edition", defaults["edition"])
    st.session_state.setdefault("profile", defaults["profile"])
    st.session_state.setdefault("quiz_done", False)
    st.session_state.setdefault("answers", {})
    st.session_state.setdefault("stock_code", defaults["stock_code"])
    st.session_state.setdefault("holdings", list(defaults["holdings"]))
    st.session_state.setdefault("watchlist", list(defaults["watchlist"]))


def profile_payload():
    return st.session_state.profile


def profile_name():
    profile = st.session_state.profile
    if isinstance(profile, dict):
        return profile.get("name", "未命名画像")
    for item in catalog()["profiles"]:
        if item["profile_id"] == profile:
            return item["name"]
    return str(profile)


def conclusion_of(markdown):
    match = re.search(r"^\*\*核心结论\*\*[ \t]*(.*)$", markdown, re.M)
    return match.group(1).strip() if match else ""


def pool_rows(rows):
    return [
        {
            "股票": f"{row['stock_name']} {row['stock_code']}",
            "行业": row.get("industry", ""),
            "分层": f"{row['triage']} {TRIAGE.get(row['triage'], '')}",
            "观察": row.get("observation", ""),
        }
        for row in rows
    ]


def render_quiz():
    st.subheader("性格测评")
    st.caption("8 道情景题，用来匹配投资画像。演示答案按答辩稿选择后，结果是本金守望者。")
    if st.session_state.quiz_done and isinstance(st.session_state.profile, dict):
        profile = st.session_state.profile
        left, right = st.columns([1.2, 1])
        with left:
            st.markdown(f"### {profile['name']}")
            st.write(profile.get("tagline", ""))
            st.write(f"风险得分 {profile.get('risk_score')} / 100")
            st.write(f"可承受回撤 {profile.get('drawdown_tolerance')}")
            secondary = profile.get("secondary_profile") or {}
            if secondary:
                st.write(f"次匹配画像 {secondary.get('name')}")
            if profile.get("override_reason"):
                st.info(profile["override_reason"])
            st.write(f"行为盲区：{profile.get('behavioral_blindspot', '')}")
        with right:
            st.write("这个画像会先看现金流和安全边际。后面看工商银行时，观察重点也会先落在这些项目上，重大风险仍然保留。")
            if st.button("进入三池驾驶舱", type="primary"):
                st.session_state.page = "三池驾驶舱"
                st.session_state.nav = "三池驾驶舱"
                st.rerun()
            if st.button("重新测评"):
                st.session_state.quiz_done = False
                st.session_state.answers = {}
                st.session_state.profile = catalog()["defaults"]["profile"]
                st.rerun()
        return

    answers = []
    for index, question in enumerate(ASSESSMENT_QUESTIONS, 1):
        labels = [f"{option['key']}　{option['label']}" for option in question["options"]]
        choice = st.radio(f"{index}. {question['question']}", labels, index=None, key=f"q{index}")
        answers.append(None if choice is None else choice.split("　", 1)[0])
    if st.button("生成画像", type="primary", disabled=any(answer is None for answer in answers)):
        st.session_state.profile = demo_engine.quiz({"answers": answers})["profile"]
        st.session_state.quiz_done = True
        st.rerun()


def render_dashboard():
    st.subheader("三池驾驶舱")
    st.caption(f"行情停在 2025-12-31。当前画像：{profile_name()}。历史行情与假设公告仅用于流程演示。")
    edition = st.radio(
        "分析时点",
        ("evening", "close"),
        format_func=lambda key: "晚间 21:00" if key == "evening" else "收盘 15:00",
        horizontal=True,
        key="edition",
    )
    result = demo_engine.three_pool({
        "holdings": st.session_state.holdings,
        "watchlist": st.session_state.watchlist,
        "discover_top_k": 3,
        "diversify_discovery": True,
        "profile": profile_payload(),
        "edition": edition,
    })
    urgent = [row for row in result["holdings"] + result["watchlist"] if row["triage"] == "P0"]
    m1, m2, m3 = st.columns(3)
    m1.metric("P0 紧急复核", f"{len(urgent)} 只")
    m2.metric("持仓", f"{len(result['holdings'])} 只")
    m3.metric("每日新股观察", f"{len(result['discovery'])} 只")
    if urgent:
        st.write("紧急复核：" + "、".join(row["stock_name"] for row in urgent))
        cols = st.columns(len(urgent))
        for col, row in zip(cols, urgent):
            if col.button(f"打开 {row['stock_name']}", key=f"open-{row['stock_code']}"):
                st.session_state.stock_code = row["stock_code"]
                st.session_state.page = "单股诊断"
                st.session_state.nav = "单股诊断"
                st.rerun()
    else:
        st.write("持仓与自选暂无紧急事项。")
    st.markdown("#### 持仓池")
    st.dataframe(pool_rows(result["holdings"]), hide_index=True, use_container_width=True)
    st.markdown("#### 自选池")
    st.dataframe(pool_rows(result["watchlist"]), hide_index=True, use_container_width=True)
    st.markdown("#### 每日观察")
    st.dataframe(pool_rows(result["discovery"]), hide_index=True, use_container_width=True)


def render_stock():
    st.subheader("单股诊断")
    stocks = catalog()["stocks"]
    labels = {item["stock_code"]: f"{item['stock_name']} · {item['stock_code']}" for item in stocks}
    codes = [item["stock_code"] for item in stocks]
    current = st.session_state.stock_code if st.session_state.stock_code in labels else codes[0]
    chosen = st.selectbox("选择股票", codes, index=codes.index(current), format_func=lambda code: labels[code])
    st.session_state.stock_code = chosen
    edition = st.radio(
        "分析时点",
        ("evening", "close"),
        format_func=lambda key: "晚间 21:00" if key == "evening" else "收盘 15:00",
        horizontal=True,
        key="edition",
    )
    report = demo_engine.stock_report({
        "stock_code": chosen,
        "report_style": "concise",
        "profile": profile_payload(),
        "edition": edition,
    })
    passed = report["verification"].get("verdict_V_R_M") == 1
    st.caption(f"{report['scenario_label']}　·　当前画像：{profile_name()}　·　{'核验通过' if passed else '待复核'}")
    st.markdown(f"**核心结论**　{conclusion_of(report['markdown'])}")
    if report["events"]:
        for event in report["events"]:
            st.markdown(
                f"**{event['published_at']}**　{event['title']}　"
                f"{event.get('priority', '')}　{CLOCK.get(event.get('clock_state'), event.get('clock_state'))}"
            )
            if event.get("excerpt"):
                st.write(event["excerpt"])
    else:
        st.write("截至当前时点，演示快照中没有已披露公告。")
    st.markdown(report["markdown"])


def main():
    init_state()
    st.title("MetricLens")
    st.caption("面向个人投资者的个股诊断演示。输出是观察条件、风险复核和免责声明。")
    page = st.radio("页面", PAGES, horizontal=True, key="nav")
    st.session_state.page = page
    if page == "性格测评":
        render_quiz()
    elif page == "三池驾驶舱":
        render_dashboard()
    else:
        render_stock()


if __name__ == "__main__":
    main()
