"use strict";
(() => {
  const main = document.getElementById("content");
  const profileSelect = document.getElementById("profile-select");
  const modal = document.getElementById("pool-dialog");
  const titles = {profile: "性格测评", dashboard: "三池驾驶舱", stock: "单股诊断"};
  const symbols = {
    sliders: "M3 5h17M3 12h17M3 19h17M8 2v6m8 1v6M7 16v6",
    layers: "m3 8 9-5 9 5-9 5z M3 12l9 5 9-5M3 16l9 5 9-5",
    eye: "M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z M15 12a3 3 0 1 0-6 0 3 3 0 0 0 6 0",
    compass: "M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0 M16 8l-2 6-6 2 2-6z",
    right: "m9 5 7 7-7 7", close: "m6 6 12 12m0-12L6 18", check: "m4 12 5 5L20 6",
    shield: "M12 2l8 3v6c0 4-3 8-8 11-5-3-8-7-8-11V5z M8 12l3 3 5-6",
    activity: "M2 12h5l3-8 4 16 3-8h5"
  };
  const state = {page:"dashboard", config:null, profile:null, answers:{}, question:0, quizResult:null,
                 style:"concise", request:0};
  const labels = {holdings:"持仓池",watchlist:"自选池",discovery:"每日新股观察池"};
  const tier = {CONSERVATIVE:"保守型",BALANCED:"平衡型",AGGRESSIVE:"进取型"};
  const noData = s => el("p",{class:"zero"},s);
  const fmt = (v, n=2) => typeof v === "number" && Number.isFinite(v) ? v.toFixed(n).replace(/\.0+$|(?<=\.\d*[1-9])0+$/g,"") : "—";
  const stamp = v => String(v || "").slice(0,16).replace("T"," ");
  const industry = v => String(v || "").split(/[\/／>]/)[0].trim();
  function el(tag, attrs={}, ...items) {
    const node = document.createElement(tag);
    for(const [k,v] of Object.entries(attrs)) {
      if(v == null || v === false) continue;
      if(k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2),v);
      else if(k === "checked" || k === "disabled" || k === "open" || k === "selected") node[k]=Boolean(v);
      else node.setAttribute(k,v === true ? "" : String(v));
    }
    for(const item of items.flat(Infinity)) if(item !== undefined && item !== null && item !== false) node.append(item instanceof Node ? item : String(item));
    return node;
  }
  function icon(id) {
    const ns="http://www.w3.org/2000/svg", s=document.createElementNS(ns,"svg"), p=document.createElementNS(ns,"path");
    s.setAttribute("class","icon");s.setAttribute("viewBox","0 0 24 24");s.setAttribute("aria-hidden","true");
    p.setAttribute("d",symbols[id]);s.append(p);return s;
  }
  function chart(id,args,cls) {
    const svg = window.MLCharts[id](...args);
    const doc = new DOMParser().parseFromString(svg,"image/svg+xml");
    const box = el("div",{class:"chart "+cls});
    if(doc.documentElement.localName==="svg") box.append(document.importNode(doc.documentElement,true));
    else box.append(noData("暂无可绘制的数据"));
    return box;
  }
  const button=(label,fn,cls="btn",other={})=>el("button",{type:"button",class:cls,onclick:fn,...other},label);
  const badge=(t,kind)=>el("span",{class:"pill "+kind},t);
  const hdr=(t,tool)=>el("div",{class:"panel-head"},el("h2",{},t),tool);
  const tagLine=(...kids)=>el("div",{class:"barline"},...kids);
  const panel=(...kids)=>el("section",{class:"panel"},...kids);
  function select(label, options, current, change) {
    return el("select",{class:"select","aria-label":label,onchange:e=>change(e.target.value)},
      options.map(([k,v])=>el("option",{value:k,selected:String(k)===String(current)},v)));
  }
  function segmented(label,options,current,change) {
    return el("div",{class:"seg",role:"group","aria-label":label},options.map(([k,v])=>button(v,()=>change(k),"",{"aria-pressed":String(current===k)})));
  }
  function title(text,subtitle,...actions) {
    return el("div",{class:"topline"},el("div",{},el("h1",{},text),el("p",{},subtitle)),el("div",{class:"actions"},...actions));
  }
  const editions=[["close","收盘 15:00"],["evening","晚间 21:00"]];
  const editEdition=()=>segmented("分析时点",editions,state.edition,k=>{state.edition=k;load()});
  function dateCaption(asof) {
    return tagLine(el("time",{class:"date"},stamp(asof)),"·",state.config.scenario_label);
  }
  async function api(name,data) {
    const response = await fetch("/api/"+name, data===undefined ? {} : {
      method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(data)
    });
    const json=await response.json(); if(!response.ok) throw Error(json.error||"读取失败");return json;
  }
  function getPage(){const key=location.hash.slice(1);return Object.hasOwn(titles,key)?key:"dashboard";}
  function syncNav() {
    for(const a of document.querySelectorAll("#nav a")) {
      if(a.hash==="#"+state.page) a.setAttribute("aria-current","page");else a.removeAttribute("aria-current");
    }
    document.title="MetricLens · "+titles[state.page];
    profileSelect.value=state.profile.profile_id;
  }
  function profileValue(){return state.profile===state.quizResult?state.profile:state.profile.profile_id;}
  function setPage(page) {
    if(location.hash==="#"+page){state.page=page;load();}
    else location.hash=page;
  }
  function goStock(code){state.code=code;setPage("stock");window.scrollTo(0,0);}
  async function load() {
    if(!state.config)return;
    const token=++state.request, page=state.page;
    syncNav();
    if(page==="profile"){main.removeAttribute("aria-busy");main.replaceChildren(profilePage());return;}
    main.setAttribute("aria-busy","true");
    let endpoint,payload;
    if(page==="dashboard") {
      endpoint="three-pool";
      payload={holdings:state.held,watchlist:state.watch,discover_top_k:state.k,diversify_discovery:state.diversify};
    } else {
      endpoint="stock-report";
      payload={stock_code:state.code,report_style:state.style};
    }
    try {
      const r=await api(endpoint,{...payload,profile:profileValue(),edition:state.edition});
      if(token!==state.request)return;
      main.replaceChildren(page==="dashboard"?dashboard(r):stockPage(r));
    } catch(e){if(token===state.request)main.replaceChildren(el("div",{class:"error",role:"alert"},e.message," ",button("重新加载",load)));}
    finally {if(token===state.request)main.removeAttribute("aria-busy");}
  }
  function updateGlobal(id) {
    state.profile=state.quizResult?.profile_id===id?state.quizResult:state.config.profiles.find(p=>p.profile_id===id);
    load();
  }
  function table(headers, rows,css) {
    return el("div",{class:"table-wrap"},el("table",{class:css||""},el("thead",{},el("tr",{},
      headers.map(h=>el("th",{scope:"col"},h)))),el("tbody",{},rows.map(cells=>el("tr",{},cells.map(c=>el("td",{},c)))))));
  }
  const priorityText={P0:"紧急复核",P1:"重点跟踪",P2:"平稳略过"};
  const priorityPill=k=>badge(k+" "+priorityText[k],k.toLowerCase());
  function poolTable(key,rows) {
    if (!rows.length) return noData(key==="discovery" ? "当前条件下暂无入选标的" : labels[key]+"为空");
    return el("div",{class:"pool-list"},rows.map(r=>{
      const tags=r.conflicts.length ? r.conflicts.join(" · ") : r.triage_reasons[0];
      const isNew=key==="discovery";
      const delta=r.diversification_adjustment;
      const score=isNew ? r.profile_fit_score : r.profile_score;
      const level=key==="holdings" ? "防守 "+fmt(r.defense) : "支撑 "+fmt(r.support)+" / 阻力 "+fmt(r.resistance);
      const cells=button([
        el("div",{class:"security-name"},el("strong",{},r.stock_name),el("span",{class:"code"},r.stock_code),
          el("b",{class:"quote",title:"收盘价（元）"},el("small",{},"收 "),Number.isFinite(r.close)?r.close.toFixed(2):"—")),
        el("div",{class:"row-data"},priorityPill(r.triage),el("span",{class:"row-level"},level)),
        el("div",{class:"row-data secondary"},el("span",{},isNew?"画像 "+fmt(score)+" · 分散 "+(delta>0?"+":"")+fmt(delta):tags),
          isNew?el("b",{class:"rank-score"},"总分 "+fmt(r.discovery_score)):el("span",{class:"row-score"},"画像 "+fmt(score)))
      ],()=>goStock(r.stock_code),"stock-row",{"aria-label":"查看"+r.stock_name+"诊断"});
      if (!isNew) return cells;
      const reasons=[...r.profile_reasons,...r.diversification_reasons,r.observation,r.risk];
      return el("div",{class:"discovery-row"},cells,el("details",{},el("summary",{},"入选依据"),reasons.map(s=>el("p",{},s))));
    }));
  }
  function poolCard(key,r) {
    const sym={holdings:"layers",watchlist:"eye",discovery:"compass"}[key];
    const heading=el("h2",{},icon(sym),labels[key],el("span",{class:"count"},r[key].length));
    const card=panel(el("div",{class:"panel-head"},heading),poolTable(key,r[key]));
    card.classList.add("pool-card");
    if(key==="discovery"){
      const excluded=r.discovery_audit.filter(x=>x.status!=="selected");
      const statuses={filtered:"安全过滤",overlap:"股票池重叠",no_evidence:"画像依据不足",below_cutoff:"未入选"};
      card.append(el("details",{class:"audit"},el("summary",{},"筛选审计 · "+excluded.length+" 只未入选"),
        el("ul",{class:"audit-list"},excluded.map(x=>el("li",{},x.stock_name+" "+x.stock_code+" · "+(statuses[x.status]||x.status)+" · "+x.reasons.join("、"))))));
    }
    return card;
  }
  function triage(r) {
    const urgent=[...r.holdings,...r.watchlist].filter(x=>x.triage==="P0"), risk=r.portfolio_risk;
    const warnings=risk.sectors.warnings.length+risk.correlations.warnings.length+risk.clusters.length+Number(risk.style.mismatch);
    function metric(key,name,value,unit,foot) {
      return el("section",{class:"summary-card metric-"+key},el("div",{class:"metric-head"},icon({urgent:"activity",risk:"shield",new:"compass"}[key]),el("h2",{},name)),
        el("div",{class:"metric-value"},el("b",{},value),el("small",{},unit)),el("div",{class:"metric-foot"},foot));
    }
    const links=urgent.slice(0,3).map((x,i)=>[i?" · ":"",button(x.stock_name,()=>goStock(x.stock_code),"metric-link")]);
    const riskNames=[risk.sectors.warnings.length?"行业集中":null,risk.correlations.warnings.length?"收益共振":null,risk.clusters.length?"信号扎堆":null,risk.style.mismatch?"画像错配":null].filter(Boolean);
    return el("div",{class:"metric-grid"},metric("urgent","P0 紧急复核",urgent.length,"只",urgent.length?links:"持仓与自选暂无紧急事项"),
      metric("risk","组合风险警报",warnings,"项",riskNames.join(" · ")||(risk.stock_count?"当前持仓未触发预警":"当前无持仓")),
      metric("new","每日新股观察",r.discovery.length,"只",r.discovery.map(x=>x.stock_name).join(" · ")||"当前无入选标的"));
  }
  function riskCards(r) {
    const risk=r.portfolio_risk, ws=risk.sectors.warnings, corr=risk.correlations, map=r.heatmap;
    const leading=ws[0];
    const sectors=panel(hdr("持仓行业集中度",el("div",{class:"legend"},el("span",{},"持仓"),el("span",{},"叠加自选"))),
      chart("sectors",[risk,r.potential_risk],"sector-chart"),
      el("div",{class:"card-caption"},leading?badge(leading.industry+"集中","warn"):badge(risk.stock_count?"行业分布":"无持仓","idle"),
        leading ? leading.count+" / "+risk.stock_count+" 只持仓，按股票数占 "+fmt(leading.share*100,1)+"%" : "按股票数计算占比"));
    const matrix=panel(hdr("日收益率相关性",el("span",{class:"small"},"高相关 ≥ 0.75")),
      el("div",{class:"heat-body"},chart("heatmap",[map.codes,Object.fromEntries(state.config.stocks.map(x=>[x.stock_code,x.stock_name])),map.matrix],"heat-chart"),
        el("div",{class:"heat-info"},el("span",{},el("b",{},corr.warnings.length)," 对高相关"),el("small",{},"覆盖 "+corr.covered_pairs+" / "+corr.total_pairs+" 对"))),
      el("div",{class:"card-caption"},badge("信号扎堆 "+risk.clusters.length+" 项",risk.clusters.length?"warn":"idle"),
        badge(risk.style.mismatch?"持仓与画像错配":risk.stock_count?"画像适配":"暂无持仓画像",risk.style.mismatch?"warn":"idle"),
        ...risk.clusters.map(x=>el("span",{},x.signal+" "+x.codes.length+" 只"))));
    return el("div",{class:"risk-grid"},sectors,matrix);
  }
  function dashboard(r) {
    const toggle=el("label",{class:"switch weighted-switch"},el("input",{type:"checkbox",checked:state.diversify,
      "aria-label":"反组合重叠",onchange:e=>{state.diversify=e.target.checked;load();}}),"反组合重叠",el("b",{},state.diversify?"ON":"OFF"));
    const branding=tagLine(el("time",{class:"date"},stamp(r.as_of)),"·",state.config.stocks.length+" 股行情");
    return el("div",{},title("三池驾驶舱",branding,toggle,
      editEdition(),
      button([icon("sliders"),"管理股票池"],openEditor,"btn with-icon")),triage(r),riskCards(r),
      el("div",{class:"pools-grid"},...Object.keys(labels).map(k=>poolCard(k,r))),
      el("details",{class:"reader panel"},el("summary",{},"三池诊断原文"+(r.verification.passed?" · 核验通过":" · 待复核")),window.MLReader.render(r.brief)));
  }
  function openEditor() {
    const held=new Set(state.held), watched=new Set(state.watch);
    const cells=state.config.stocks.map(r=>{
      const h=el("input",{type:"checkbox","aria-label":r.stock_name+"持仓",checked:held.has(r.stock_code)});
      const w=el("input",{type:"checkbox","aria-label":r.stock_name+"自选",checked:watched.has(r.stock_code)});
      h.onchange=()=>{if(h.checked){held.add(r.stock_code);watched.delete(r.stock_code);w.checked=false;}else held.delete(r.stock_code);};
      w.onchange=()=>{if(w.checked){watched.add(r.stock_code);held.delete(r.stock_code);h.checked=false;}else watched.delete(r.stock_code);};
      return [el("div",{},r.stock_name,el("span",{class:"subtext"},r.stock_code+" · "+industry(r.industry))),h,w];
    });
    const k=select("发现池名额",[0,1,2,3,4,5].map(x=>[x,"发现 "+x+" 只"]),state.k,()=>{});
    modal.replaceChildren(el("div",{class:"edit-head"},el("h2",{id:"pool-title"},"管理股票池"),button(icon("close"),()=>modal.close(),"icon-btn",{"aria-label":"关闭"})),
      el("div",{class:"edit-table"},table(["股票","持仓","自选"],cells)),
      el("div",{class:"editor-foot"},k,button("应用设置",()=>{state.held=[...held];state.watch=[...watched];state.k=Number(k.value);modal.close();load();},"btn primary")));
    modal.showModal();
  }
  function profileCard(p) {
    const preset=state.config.profiles.find(x=>x.profile_id===p.profile_id);
    const measured=p===state.quizResult;
    const dimensions=[["risk","风险承受","低","高"],["evidence","决策依据","基本面","量价与事件"],["tempo","持有节奏","长持","快反应"],["contrarian","市场偏好","顺势","逆向"]];
    return panel(el("div",{class:"panel-head"},el("span",{class:"small"},measured?"本次测评结果":"当前预设画像"),badge(tier[p.risk_tier],"fit")),
      el("h2",{class:"profile-title"},p.name),el("p",{class:"profile-desc"},p.tagline),
      chart("radar",[p.dimensions,measured?preset.dimensions:undefined],"radar-chart"),
      measured?el("div",{class:"legend"},el("span",{},"本次回答"),el("span",{},"画像原型")):null,
      el("p",{class:"small"},"雷达由内向外依次表示各维度的低值到高值。"),
      el("div",{class:"dimension-list"},dimensions.map(([key,label,low,high])=>el("div",{},el("b",{},label),el("span",{},low+" → "+high),el("strong",{class:"score"},fmt(p.dimensions[key],2))))),
      el("div",{class:"profile-row"},el("b",{},"可承受回撤"),p.drawdown_tolerance),
      measured&&p.secondary_profile?el("div",{class:"profile-row"},el("b",{},"次匹配画像"),p.secondary_profile.name):null,
      p.override_reason?el("div",{class:"profile-row profile-protection"},el("b",{},"回撤保护已生效"),p.override_reason):null,
      el("div",{class:"profile-row"},el("b",{},"行为盲区"),p.behavioral_blindspot));
  }
  async function submitQuiz() {
    const step=state.question, questions=state.config.questions;
    if(questions.some(q=>!state.answers[q.id]))return;
    state.quizBusy=true;state.quizError="";load();
    try {
      const {profile}=await api("quiz",{answers:questions.map(q=>state.answers[q.id])});
      state.profile=profile;state.quizResult=profile;state.quizDone=true;
    } catch(e){state.quizError=e.message;state.question=step;}
    finally{state.quizBusy=false;load();}
  }
  function profilePage() {
    const questions=state.config.questions, q=questions[state.question], last=state.question===questions.length-1;
    let form;
    if(state.quizDone && state.profile===state.quizResult) {
      const p=state.profile, measured=p===state.quizResult;
      const prototype=state.config.profiles.find(x=>x.profile_id===p.profile_id);
      const result=panel(el("div",{class:"panel-head"},el("h2",{},measured?"测评结果":"当前预设画像"),badge(tier[p.risk_tier],"fit")),
        el("h2",{class:"profile-title"},p.name),el("p",{class:"profile-desc"},p.tagline),
        el("div",{class:"profile-row"},el("b",{},measured?"风险得分 / 可承受回撤":"可承受回撤"),(measured?p.risk_score+" / 100　·　":"")+p.drawdown_tolerance),
        p.secondary_profile?el("div",{class:"profile-row"},el("b",{},"次匹配画像"),p.secondary_profile.name):null,
        p.override_reason?el("div",{class:"profile-row profile-protection"},el("b",{},"回撤保护已生效"),p.override_reason):null,
        el("div",{class:"blindspot"},el("b",{},"行为盲区"),el("p",{},p.behavioral_blindspot)),
        el("div",{class:"quiz-actions"},
          button("重新测评",()=>{state.answers={};state.question=0;state.quizDone=false;load();}),
          button("进入三池驾驶舱",()=>setPage("dashboard"),"btn primary")));
      return el("div",{},title("性格测评","已完成 "+questions.length+" 道情景题。"),
        el("div",{class:"two-col quiz-result"},panel(hdr("四维行为画像"),chart("radar",[p.dimensions,measured?prototype.dimensions:undefined],"result-radar"),
          el("div",{class:"legend"},el("span",{},measured?"本次回答":"预设画像"),measured?el("span",{},"画像原型"):null),
          el("p",{class:"risk-txt"},"越靠外，分别代表更高的风险承受度、更重视量价与事件、更快的决策节奏，以及更强的逆向倾向。")),result));
    } else {
      const opts=q.options.map(o=>button([el("span",{class:"key"},o.key),o.text],e=>{
        state.answers[q.id]=o.key;
        for(const b of e.currentTarget.parentElement.querySelectorAll("button")){const chosen=b===e.currentTarget;b.classList.toggle("chosen",chosen);b.setAttribute("aria-pressed",String(chosen));}
        advance.disabled=false;
      },"option"+(state.answers[q.id]===o.key?" chosen":""),{"aria-pressed":String(state.answers[q.id]===o.key),disabled:state.quizBusy}));
      const advance=button(state.quizBusy?"正在计算…":last?"生成画像":"下一题",()=>{
        if(last){submitQuiz();return;}state.question++;load();
      },"btn primary",{disabled:state.quizBusy||!state.answers[q.id]});
      form=el("section",{class:"panel quiz-card"},hdr("情景选择",el("span",{class:"count"},"第 "+(state.question+1)+" / "+questions.length+" 题")),
        el("div",{class:"progress",role:"progressbar","aria-label":"当前题目","aria-valuenow":state.question+1,"aria-valuemin":1,"aria-valuemax":questions.length},
          el("i",{style:"width:"+(100*(state.question+1)/questions.length)+"%"})),
        el("h2",{class:"question"},q.question),el("div",{role:"group","aria-label":"答案"},opts),
        state.quizError?el("p",{class:"error",role:"alert"},state.quizError):null,
        el("div",{class:"quiz-actions"},button("上一题",()=>{state.question--;load();},"btn quiet",{disabled:state.question===0||state.quizBusy}),advance));
    }
    return el("div",{},title("性格测评","8 道情景题，根据四个维度匹配投资画像。"),el("div",{class:"two-col"},form,profileCard(state.profile)));
  }
  const checkNames={numbers:"NFR 数值匹配",p0_negative:"P0 利空",p0_positive:"P0 利好",ssa:"SSA 结论一致性",
    event_claim_checks:"公告数值",conflict_checks:"技讯时序",profile_alignment_checks:"画像适配",dual_perspective:"双视角",compliance:"合规措辞"};
  function checkStrip(checks) {
    return el("div",{class:"checks"},checks.map(c=>{
      const tested=c.passed!==null && c.passed!==undefined && c.total!==0, suffix=!tested?"本例无适用项":c.passed?"通过":"未通过";
      const measured=Number.isInteger(c.count)&&Number.isInteger(c.total)&&c.total>0?" "+c.count+"/"+c.total:"";
      return el("span",{class:"pill "+(!tested?"idle":c.passed?"pass":"bad"),title:c.label+" · "+suffix},
        (checkNames[c.id]||c.label)+measured+" · "+suffix);
    }));
  }
  const clockName={AWAITING_REACTION:"等待首个交易时段",REACTION_OBSERVABLE:"可观察披露后行情",POST_CLOSE_UNPRICED:"盘后尚未计价",NO_POST_SESSION:"暂无披露后行情",TIME_UNKNOWN:"披露时间待核"};
  const sessionName={POST_CLOSE:"盘后",PRE_OPEN:"盘前",IN_SESSION:"盘中",MIDDAY_BREAK:"午间",TIME_UNKNOWN:"时段未明"};
  function eventList(r) {
    if(!r.events.length)return noData("截至当前时点，演示快照中没有已披露公告。");
    return r.events.map(e=>el("div",{class:"timeline"},el("time",{},stamp(e.published_at)+" · "+(sessionName[e.trading_session]||"公告")),
      el("b",{},e.title),el("p",{},e.excerpt),tagLine(badge(e.priority+" "+(e.direction==="positive"?"利好":e.direction==="negative"?"利空":"中性"),e.direction==="negative"?"p0":"idle"),
        el("span",{class:"small"},clockName[e.clock_state]||e.clock_state))));
  }
  function reportSelector(){return segmented("研报模式",[["concise","精简速览"],["full","完整研报"]],state.style,k=>{state.style=k;load();});}
  function reportReader(r) {
    const head=el("div",{class:"report-header"},el("h2",{},"诊断研报"),reportSelector());
    if(r.report_style==="full")return panel(head,window.MLReader.render(r.markdown));
    const lines=r.markdown.split("\n"), start=lines.findIndex(s=>/^### 4[.．]1/.test(s));
    const end=lines.findIndex((s,i)=>i>start && /^## /.test(s));
    const conclusion = r.markdown.match(/^\*\*核心结论\*\*[ \t]*(.*)$/m)?.[1] ?? "";
    const article=panel(head,el("div",{class:"report-summary"},el("h3",{},"核心结论"),el("p",{},conclusion)),
      el("div",{class:"profile-strip"},el("b",{},r.profile.name),"　回撤容忍 "+r.profile.drawdown_tolerance,
        el("p",{},r.profile.behavioral_blindspot)));
    if(start!==-1)article.append(window.MLReader.render(lines.slice(start,end===-1?lines.length:end).join("\n")));
    article.append(el("details",{class:"audit"},el("summary",{},"查看精简速览原文与指标表"),window.MLReader.render(r.markdown)));
    return article;
  }
  function stockPage(r) {
    const t=r.technical_metrics, choices=state.config.stocks.map(x=>[x.stock_code,x.stock_name+" · "+x.stock_code]);
    const nums=[["开盘",fmt(t.open)],["最高",fmt(t.high)],["最低",fmt(t.low)],["收盘",fmt(t.close)],
      ["5/20 日均量比",fmt(t.quant_profiles?.volume_5d_to_20d_ratio)]];
    const conditions=[...new Set(r.conflicts.flatMap(c=>c.required_claims||[]))];
    const next=[...new Set(r.conflicts.flatMap(c=>c.next_checks||[]))];
    const levels=r.levels;
    const validity=r.verification.verdict_V_R_M===1;
    return el("div",{},title("单股诊断",dateCaption(r.as_of),select("选择股票",choices,state.code,k=>goStock(k)),editEdition()),
      el("div",{class:"verify-bar panel"},el("div",{class:"panel-head"},el("h2",{},icon("shield"),"Stage 5 报告核验"),
        badge(validity?"核验通过":"待复核",validity?"pass":"bad")),checkStrip(r.checks)),
      el("div",{class:"two-col stock-columns"},el("div",{class:"stack"},panel(el("div",{class:"panel-head"},el("div",{class:"stock-head"},el("h2",{},r.stock_name),el("span",{class:"code small"},r.stock_code)),el("span",{class:"small"},"日 K · 元")),
        el("div",{class:"market-numbers"},nums.map(([k,v])=>el("div",{},el("small",{},k),el("b",{},v)))),
        chart("candles",[r.ohlc,r.events,r.levels],"ohlc"),el("div",{class:"meta"},levels.label+" · 支撑 "+fmt(levels.support)+" 元 · 阻力 "+fmt(levels.resistance)+" 元")),
        panel(hdr("公告与交易时钟"),eventList(r),conditions.length?el("div",{class:"profile-row"},el("b",{},"技讯冲突"),conditions.join("。")+"。"):null,
          next.length?el("div",{class:"profile-row"},el("b",{},"下一次复核"),next.join("；")+"。"):null)),reportReader(r)));
  }
  async function init() {
    try {
      const config=await api("profiles"), def=config.defaults;
      Object.assign(state,{config,held:[...def.holdings],watch:[...def.watchlist],edition:def.edition,
        diversify:def.diversify_discovery,k:def.discover_top_k,code:def.stock_code,page:getPage(),
        profile:config.profiles.find(p=>p.profile_id===def.profile)});
      profileSelect.replaceChildren(...config.profiles.map(p=>el("option",{value:p.profile_id},p.name)));
      profileSelect.addEventListener("change",e=>updateGlobal(e.target.value));
      window.addEventListener("hashchange",()=>{state.page=getPage();load();window.scrollTo(0,0);});
      modal.addEventListener("click",e=>{if(e.target===modal && e.clientX!==0){
        const rect=modal.getBoundingClientRect();if(e.clientX<rect.left||e.clientX>rect.right||e.clientY<rect.top||e.clientY>rect.bottom)modal.close();
      }});
      await load();
    } catch(e){main.replaceChildren(el("p",{class:"error",role:"alert"},"读取演示配置失败。"+e.message,button("重试",()=>location.reload())));}
  }
  init();
})();
