/* Local SVG renderers. Values and time cutoffs come from the Python analysis. */
(() => {
  "use strict";
  const ink = "#0F2235", muted = "#526779", grid = "#DFE7EB";
  const teal = "#0B7A75", blue = "#2563EB", orange = "#C85A32";
  const escape = value => String(value ?? "").replace(/[&<>"']/g, char =>
    ({"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"}[char]));
  const number = value => typeof value === "number" && Number.isFinite(value);
  const label = (x, y, content, size=11, color=muted, anchor="start", weight=500) =>
    `<text x="${x}" y="${y}" font-size="${size}" fill="${color}" text-anchor="${anchor}" font-weight="${weight}">${escape(content)}</text>`;
  const line = (x1,y1,x2,y2,color=grid,width=1,extra="") =>
    `<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="${color}" stroke-width="${width}" ${extra}/>`;
  const svg = (kind, width, height, title, body) =>
    `<svg xmlns="http://www.w3.org/2000/svg" class="ml-chart chart-${kind}" viewBox="0 0 ${width} ${height}" width="100%" role="img" aria-label="${escape(title)}" style="display:block;font-family:inherit;font-variant-numeric:tabular-nums"><title>${escape(title)}</title>${body}</svg>`;
  const empty = text => `<div class="chart-empty" role="status">${escape(text)}</div>`;

  function radar(dimensions, reference) {
    const keys = ["risk","evidence","tempo","contrarian"];
    if (!dimensions || !keys.every(k => number(dimensions[k]))) return empty("暂无画像维度");
    const cx=165, cy=124, radius=85;
    const vectors=[[0,-1],[1,0],[0,1],[-1,0]];
    const point=(i,f)=>[cx+vectors[i][0]*radius*f,cy+vectors[i][1]*radius*f];
    const polygon=(values, fill, stroke, extra="") => `<polygon points="${values.map(p=>p.join(",")).join(" ")}" fill="${fill}" stroke="${stroke}" ${extra}/>`;
    const coord = (dims,i) => point(i,Math.max(0,Math.min(1,(dims[keys[i]]+1)/2)));
    const parts=[];
    for (const f of [1, .75, .5, .25]) parts.push(polygon(keys.map((_,i)=>point(i,f)),f===1?"#F4F9F8":"none",grid));
    vectors.forEach((v,i)=>parts.push(line(cx,cy,...point(i,1))));
    if (reference && keys.every(k=>number(reference[k]))) parts.push(polygon(keys.map((_,i)=>coord(reference,i)),"none",blue,'stroke-dasharray="3 3"'));
    const data=keys.map((_,i)=>coord(dimensions,i));
    parts.push(polygon(data,teal,teal,'fill-opacity=".23" stroke-width="2.5" stroke-linejoin="round"'));
    data.forEach(([x,y],i)=>parts.push(`<circle cx="${x}" cy="${y}" r="4" fill="#fff" stroke="${teal}" stroke-width="2"><title>${escape(keys[i])} ${dimensions[keys[i]].toFixed(2)}</title></circle>`));
    [[cx,22,"风险"],[274,cy+4,"依据"],[cx,235,"节奏"],[55,cy+4,"逆向"]].forEach(([x,y,t])=>parts.push(label(x,y,t,13,ink,"middle",700)));
    return svg("radar",330,250,"风险、依据、节奏与逆向四维画像",parts.join(""));
  }

  function sectors(actual, potential) {
    const total = actual?.stock_count || 0, combined = potential?.stock_count || 0;
    if (!total && !combined) return empty("尚未选择股票");
    const counts = r => { const data={...r?.sectors?.counts}; if (r?.sectors?.unknown) data["行业未标注"]=r.sectors.unknown; return data; };
    const a=counts(actual), b=counts(potential);
    const keys=[...new Set([...Object.keys(a),...Object.keys(b)])].sort((x,y)=>(a[y]||0)-(a[x]||0)||(b[y]||0)-(b[x]||0)||x.localeCompare(y,"zh-CN"));
    let rows=keys.map(k=>[k,a[k]||0,b[k]||0]);
    if(rows.length>5) { const rest=rows.slice(4); rows=[...rows.slice(0,4),["其余行业",rest.reduce((s,r)=>s+r[1],0),rest.reduce((s,r)=>s+r[2],0)]]; }
    const w=430,x=92,max=234,step=30,parts=[];
    rows.forEach(([name,held,all],i)=>{
      const y=9+i*step;
      parts.push(label(0,y+12,name,12,ink,"start",600));
      for (const [j,n,den,col] of [[0,held,total,teal],[1,all,combined,blue]]) {
        const pct=den?n/den:0;
        parts.push(`<rect x="${x}" y="${y+j*8}" width="${max}" height="6" rx="3" fill="#F0F3F5"/>`);
        if(pct>0) parts.push(`<rect x="${x}" y="${y+j*8}" width="${pct*max}" height="6" rx="3" fill="${col}"><title>${escape(name)} · ${j?"持仓与自选":"持仓"} ${n}/${den} 只</title></rect>`);
      }
      const pct=(n,d)=>d?Math.round(100*n/d)+"%":"—";
      parts.push(label(x+max+10,y+12,pct(held,total)+" / "+pct(all,combined),11,muted));
    });
    return svg("sectors",w,Math.max(38,rows.length*step+4),"行业占比，按实际持仓和持仓加自选比较",parts.join(""));
  }

  function heatmap(codes, names, matrix) {
    if (!Array.isArray(codes) || !codes.length) return empty("尚未选择股票");
    const n=codes.length, cell=Math.min(47,Math.max(18,Math.floor(262/n))), x=83, top=24;
    const ns=codes.map((c,i)=>(Array.isArray(names)?names[i]:names?.[c])||c);
    const parts=[];
    for (let i=0;i<n;i++) {
      const tick=n>6?String(codes[i]).slice(-3):ns[i];
      parts.push(label(x+(i+.5)*cell,top-7,tick,Math.min(10,cell/3.7),muted,"middle"));
      parts.push(label(x-7,top+(i+.5)*cell+4,ns[i],Math.min(12,cell*.48),ink,"end"));
      for(let j=0;j<n;j++){
        const item=matrix?.[i]?.[j]; const v=typeof item==="object"?item?.correlation:item;
        const high=i!==j && number(v) && v>=.75;
        const diagonal=i===j;
        const fill=diagonal?"#D9E2E7":!number(v)?"#F0F2F4":high?"#F5C1A8":v>=0?`hsl(174 37% ${96-27*v}%)`:`hsl(216 40% ${96-20*Math.abs(v)}%)`;
        const val=number(v)?v.toFixed(2):"—", cx=x+(j+.5)*cell,cy=top+(i+.5)*cell;
        parts.push(`<g><title>${escape(ns[i])} × ${escape(ns[j])} · ${val}</title><rect x="${cx-cell/2+1}" y="${cy-cell/2+1}" width="${cell-2}" height="${cell-2}" rx="3" fill="${fill}" ${high?'stroke="#C85A32"':''}/>${label(cx,cy+3.5,val,Math.min(11,cell*.32),high?"#923717":ink,"middle",high?700:500)}</g>`);
      }
    }
    return svg("heatmap",x+n*cell+8,top+n*cell+5,"日收益率相关性矩阵，高相关门槛 0.75",parts.join(""));
  }

  function candles(bars, events=[], levels={}) {
    const data=(bars || []).filter(b=>[b.high,b.low,b.open,b.close].every(number)).slice(-30);
    if(!data.length) return empty("暂无可比日 K 线");
    const w=596,h=294,left=50,right=584,top=39,bottom=195,volTop=218,volBottom=260;
    const lo=Math.min(...data.map(b=>b.low)),hi=Math.max(...data.map(b=>b.high));
    const pad=Math.max((hi-lo)*.18,hi*.003,0.01),yMin=lo-pad,yMax=hi+pad;
    const px=v=>top+(yMax-v)/(yMax-yMin)*(bottom-top);
    const step=(right-left)/data.length,bw=Math.max(2,step*.58),xx=i=>left+(i+.5)*step;
    const maxVol=Math.max(1,...data.map(b=>Number(b.volume)||0));
    const parts=[];
    for(let i=0;i<4;i++){ const v=yMax-(yMax-yMin)*i/3,y=px(v); parts.push(line(left,y,right,y)); parts.push(label(left-7,y+4,v.toFixed(2),10,muted,"end")); }
    parts.push(label(6,top-14,"元",10),label(5,volTop+12,"成交量",10));
    for(let i=0;i<data.length;i++){
      const b=data[i],x=xx(i),up=b.close>=b.open,c=up?orange:teal;
      const v=Math.max(0,Number(b.volume)||0)/maxVol*(volBottom-volTop);
      parts.push(`<g><title>${escape(String(b.date).slice(0,10))}　开 ${b.open.toFixed(2)}　高 ${b.high.toFixed(2)}　低 ${b.low.toFixed(2)}　收 ${b.close.toFixed(2)}　成交量 ${escape(b.volume)}</title>${line(x,px(b.high),x,px(b.low),c,1.3)}<rect x="${x-bw/2}" y="${Math.min(px(b.open),px(b.close))}" width="${bw}" height="${Math.max(1.45,Math.abs(px(b.close)-px(b.open)))}" fill="${c}"/><rect x="${x-bw/2}" y="${volBottom-v}" width="${bw}" height="${v}" fill="${c}" opacity=".64"/></g>`);
    }
    const levelLabel=levels?.basis==="pre_event"?"冻结":"技术";
    for(const [tag,val,c] of [["支撑",levels?.frozen_support??levels?.support,teal],["阻力",levels?.frozen_resistance??levels?.resistance,blue]]) {
      if(!number(val))continue;
      const off=val>yMax?"↑":val<yMin?"↓":"", yy=Math.max(top+2,Math.min(bottom-2,px(val)));
      const txt=levelLabel+tag+" "+val.toFixed(2)+off;
      if(!off) parts.push(line(left,yy,right,yy,c,1,'stroke-dasharray="4 4"'));
      const ly=off?(val>yMax?top+11:bottom-5):Math.max(top+11,yy-4);
      parts.push(`<text x="${left+4}" y="${ly}" font-size="10" font-weight="700" fill="${c}" stroke="#fff" stroke-width="3" paint-order="stroke">${escape(txt)}</text>`);
    }
    const dates=data.map(b=>String(b.date).slice(0,10)),claimed=new Set();
    for(const e of events || []){
      const stamp=String(e.published_at||e.date||""), i=dates.indexOf(stamp.slice(0,10)); if(i<0||claimed.has(i))continue; claimed.add(i);
      const id=e.trading_session||e.session||"",session=({POST_CLOSE:"盘后",PRE_OPEN:"盘前",IN_SESSION:"盘中",MIDDAY_BREAK:"午间",TIME_UNKNOWN:"公告"})[id]||e.session_label||"公告";
      const color=e.direction==="negative"?orange:blue, x=xx(i), box=Math.min(right-50,Math.max(left,x-24));
      const tag=session.includes("公告")?session:session+"公告";
      parts.push(`<g><title>${escape(stamp+" "+(e.title||""))}</title>${line(x,top-10,x,bottom,color,1,'stroke-dasharray="3 3" opacity=".69"')}<rect x="${box}" y="5" width="50" height="18" rx="4" fill="${color}"/>${label(box+25,17.5,tag,9.5,"#fff","middle",700)}</g>`);
    }
    parts.push(line(left,volBottom,right,volBottom));
    for(const i of new Set([0,Math.floor((data.length-1)/2),data.length-1]))parts.push(label(xx(i),282,dates[i].slice(5),11,muted,i===0?"start":i===data.length-1?"end":"middle"));
    return svg("candles",w,h,"近 30 个交易日的开高低收、成交量及公告发布时间",parts.join(""));
  }

  window.MLCharts=Object.freeze({radar,sectors,heatmap,candles});
})();
