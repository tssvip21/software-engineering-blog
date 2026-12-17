(() => {
function render(){
 const node=document.querySelector('#source-chart-data');
 if(!node || node.dataset.ready)return;
 const data=JSON.parse(node.textContent),N=data.days.length,boundary=data.days.indexOf(data.start);
 const wt=data.weight,eat=data.eat,act=data.act,times=data.times,cond=data.condition,care=data.care;
 const sx=(i,w,p=8)=>p+i*(w-2*p)/Math.max(1,N-1),stamp=d=>d.slice(5).replace('-','.');
 const fmt=v=>{if(v===null||!Number.isFinite(v))return '—';if(Number.isInteger(v))return String(v);let p=1;while(p<6&&v!==0&&+v.toFixed(p)===0)p++;return String(+v.toFixed(p));};
 const escapeText=text=>String(text).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;');
function weightSvg(w,h){ // 체중 선 + 섭취·활동 막대
  const values=wt.filter(Number.isFinite),lo=Math.min(...values),hi=Math.max(...values),pad=Math.max((hi-lo)*.12,.03);
  const top=h*0.58,y=v=>8+(hi+pad-v)/(hi-lo+2*pad)*(top-16),bw=(w-16)/N*0.32;let s='';
  (values.length?[lo,(hi+lo)/2,hi]:[]).forEach(v=>s+=`<line x1="8" x2="${w-8}" y1="${y(v)}" y2="${y(v)}" stroke="currentColor" stroke-opacity=".1"/><text x="${w-8}" y="${y(v)-3}" text-anchor="end">${+v.toFixed(2)}</text>`);
  s+=`<line x1="${sx(boundary,w)}" x2="${sx(boundary,w)}" y1="4" y2="${h-14}" stroke="currentColor" stroke-opacity=".35" stroke-dasharray="3 3"/>`;
  const base=h-16,bh=h-top-22;
  const peaks=[Math.max(1,...eat),Math.max(1,...act)];
  for(let i=0;i<N;i++){
    const x=sx(i,w);
    [eat[i],act[i]].forEach((v,k)=>{if(v===null)return;const height=v/peaks[k]*bh;
      s+=`<rect x="${x+(k?1:-bw-1)}" y="${base-height}" width="${bw}" height="${height}" rx="2" fill="${k?'currentColor':'var(--mid)'}" fill-opacity="${k?.22:1}"/>`;});
  }
  let last=null;
  wt.forEach((v,i)=>{if(v===null)return;
    if(last!==null)s+=`<line x1="${sx(last,w)}" y1="${y(wt[last])}" x2="${sx(i,w)}" y2="${y(v)}" stroke="currentColor" stroke-width="2.5" ${i-last>1?'stroke-dasharray="3 3"':''}/>`;
    last=i;});
  if(last!==null)s+=`<circle cx="${sx(last,w)}" cy="${y(wt[last])}" r="5" fill="currentColor" stroke="var(--bg)" stroke-width="2"/>`;
  [[0,'start'],[boundary,'middle'],[N-1,'end']].filter(([i],k)=>!(k===1&&(i===0||i===N-1))&&!(k===2&&i===0)).forEach(([i,a])=>s+=`<text x="${sx(i,w)}" y="${h-2}" text-anchor="${a}">${stamp(data.days[i])}</text>`);
  return `<svg viewBox="0 0 ${w} ${h}" role="img" aria-label="체중 추이와 날짜별 섭취량, 활동 시간">${s}</svg>`;
}
function balanceSvg(w){ // 이전과 최근의 구성: 먹는 양(g), 쓰는 시간(분)
  const rows=data.balance;
  let s='',y=6;const fills=['var(--mid)','currentColor'];
  rows.forEach(([name,prev,rec,max,u])=>{s+=`<text x="0" y="${y+10}" opacity=".85" font-weight="600">${escapeText(name)} (${escapeText(u)})</text>`;y+=16;
    [[(data.names||[])[0]||'이전',prev],[(data.names||[])[1]||'최근',rec]].forEach(([lab,parts])=>{let x=56;s+=`<text x="0" y="${y+11}">${lab}</text>`;
      parts.forEach((v,k)=>{if(v===null)return;const bw=v/max*(w-96);s+=`<rect x="${x}" y="${y}" width="${Math.max(bw-2,2)}" height="14" rx="3" fill="${fills[k]}" fill-opacity="${k?.35:1}"/>`;x+=bw});
      s+=`<text x="${w}" y="${y+11}" text-anchor="end">${parts.map(fmt).join(' · ')}</text>`;y+=20});y+=8});
  return `<svg viewBox="0 0 ${w} ${y}" aria-label="두 기간의 식사·간식, 활동·휴식 구성">${s}</svg>`;
}
function patternSvg(w){ // 24시간 위에 항목별 첫 기록 시각, 퍼짐이 규칙성
  const rows=Object.entries(times),rh=22,x=m=>48+m/1440*(w-56);let s='';
  [0,360,720,1080,1440].forEach(m=>s+=`<line x1="${x(m)}" x2="${x(m)}" y1="0" y2="${rows.length*rh}" stroke="currentColor" stroke-opacity=".08"/><text x="${x(m)}" y="${rows.length*rh+14}" text-anchor="middle">${m/60}시</text>`);
  rows.forEach(([n,v],r)=>{const cy=r*rh+11,mn=Math.min(...v),mx=Math.max(...v);s+=`<text x="0" y="${cy+4}" opacity=".85">${escapeText(n)}</text><rect x="${x(mn)-4}" y="${cy-6}" width="${x(mx)-x(mn)+8}" height="12" rx="6" fill="var(--mid)" fill-opacity=".45"/>`;
    v.forEach((m,i)=>s+=`<circle cx="${x(m)}" cy="${cy}" r="2.6" fill="currentColor" fill-opacity="${i>7?1:.35}"/>`)});
  return `<svg viewBox="0 0 ${w} ${rows.length*rh+18}" aria-label="항목별 첫 기록 시각">${s}</svg>`;
}
function conditionSvg(w){ // 날짜 × 항목: 평소 같음, 다름, 확인 안 함
  const rows=Object.entries(cond),cw=(w-44)/Math.max(1,...rows.map(row=>row[1].length)),ch=16;let s='';
  rows.forEach(([n,str],r)=>{s+=`<text x="0" y="${r*(ch+6)+12}" opacity=".85">${escapeText(n)}</text>`;
    [...str].forEach((c,i)=>s+=`<rect x="${44+i*cw}" y="${r*(ch+6)}" width="${cw-3}" height="${ch}" rx="3" fill="${c==='u'?'#7FB898':c==='d'?'#E0884F':c==='x'?'#ab643e':'currentColor'}" fill-opacity="${c==='-'?.07:1}"/>`)});
  return `<svg viewBox="0 0 ${w} ${rows.length*(ch+6)}" aria-label="날짜별 배변, 식욕, 활력 확인 상태">${s}</svg>`;
}
function careSvg(w){ // 주요 이력 및 전후 비교
  let s=`<line x1="8" x2="${w-8}" y1="22" y2="22" stroke="currentColor" stroke-opacity=".15"/>`;const kinds={"medication": "#3A72C4", "hygiene": "#7FA8E0", "cleaning": "#B9C9E6", "environment_change": "#E0884F", "food_change": "#bd845b", "veterinary": "#836cb0", "growth": "#a9759c", "care_change": "#599a83"};const seen={};
  const dates=data.days.slice(boundary), at=i=>8+i*(w-16)/Math.max(1,dates.length-1);
  const counts={};care.forEach(([d])=>counts[d]=(counts[d]||0)+1);
  const offset=Math.max(0,Math.max(0,...Object.values(counts))-2)*12;
  s=`<g transform="translate(0,${offset})">`+s;
  care.forEach(([d,k])=>{seen[d]=(seen[d]||0)+1;const cy=22-(seen[d]-1)*12;
    s+=`<circle cx="${at(dates.indexOf(d))}" cy="${cy}" r="5" fill="${kinds[k]}"/>`});
  if(data.marker && data.window){
    const i=dates.indexOf(data.marker),ex=at(i),left=at(Math.max(0,i-data.window)),right=at(Math.min(dates.length-1,i+data.window));
    s+=`<rect x="${left}" y="34" width="${ex-left}" height="22" rx="4" fill="currentColor" fill-opacity=".06"/><rect x="${ex}" y="34" width="${right-ex}" height="22" rx="4" fill="#E0884F" fill-opacity=".14"/><text x="${Math.max(42,Math.min(w-48,ex))-4}" y="49" text-anchor="end">전 ${data.window}일</text><text x="${Math.max(42,Math.min(w-48,ex))+6}" y="49">후 ${data.window}일</text>`;}
  [[0,'start'],[dates.length-1,'end']].filter(([i],k)=>k===0||i!==0).forEach(([i,a])=>s+=`<text x="${at(i)}" y="72" text-anchor="${a}">${stamp(dates[i])}</text>`);s+='</g>';
  return `<svg viewBox="0 0 ${w} ${76+offset}" aria-label="관리 전후 변화">${s}</svg>`;
}

 const plots={weight:()=>[...wt,...eat,...act].some(Number.isFinite)?weightSvg(460,200):'',balance:()=>data.balance.length?balanceSvg(320):'',pattern:()=>Object.keys(times).length?patternSvg(320):'',condition:()=>conditionSvg(320),care:()=>careSvg(320)};
 document.querySelectorAll('[data-source-chart]').forEach(el=>{el.innerHTML=plots[el.dataset.sourceChart]()||'확인할 기록이 없어요.'});
 node.dataset.ready='1';
}
render();document.addEventListener('DOMContentLoaded',render);document.addEventListener('petnote:navigated',render);document.addEventListener('pn:navigated',render);
})();
