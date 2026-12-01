(()=>{
const N=16,sx=(i,w,p=8)=>p+i*(w-2*p)/(N-1);
const wt=[7.95,7.95,7.96,7.95,7.97,7.95,7.98,8.0,8.2,8.3,8.35,8.4,8.38,8.4,8.4,8.4];
const eat=[60,58,65,55,60,62,61,64,66,68,67,70,66,69,68,70],act=[45,40,44,43,41,42,43,45,32,30,28,29,31,27,30,28];
const times={급여:[480,470,490,475,485,480,470,500,480,475,490,485,470,480,495,480],산책:[450,460,455,470,445,450,465,450,520,540,510,530,525,535,520,515],놀이:[1140,1150,1130,1145,1160,1140,1135,1150,1140,1150,1145,1140,1155,1150,1135,1145],휴식:[780,800,790,810,785,795,805,800,790,780,800,795,785,790,805,800]};
function weightSvg(w,h){const top=h*.58,y=v=>8+(8.5-v)/(.7)*(top-16),bw=(w-16)/N*.32,base=h-16,bh=h-top-22;let s='';
[7.9,8.2,8.5].forEach(v=>s+=`<line x1="8" x2="${w-8}" y1="${y(v)}" y2="${y(v)}" stroke="currentColor" stroke-opacity=".1"/>`);
s+=`<line x1="${sx(8,w)}" x2="${sx(8,w)}" y1="4" y2="${h-14}" stroke="currentColor" stroke-opacity=".35" stroke-dasharray="3 3"/>`;
for(let i=0;i<N;i++){const x=sx(i,w);s+=`<rect x="${x-bw-1}" y="${base-eat[i]/75*bh}" width="${bw}" height="${eat[i]/75*bh}" rx="2" fill="var(--mid)"/><rect x="${x+1}" y="${base-act[i]/50*bh}" width="${bw}" height="${act[i]/50*bh}" rx="2" fill="currentColor" fill-opacity=".22"/>`}
s+=`<polyline points="${wt.map((v,i)=>sx(i,w)+','+y(v)).join(' ')}" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linejoin="round"/><circle cx="${sx(N-1,w)}" cy="${y(8.4)}" r="5" fill="currentColor" stroke="var(--bg-c)" stroke-width="2"/>`;
[[0,'11.14','start'],[8,'11.22','middle'],[15,'11.29','end']].forEach(([i,t,a])=>s+=`<text x="${sx(i,w)}" y="${h-2}" text-anchor="${a}">${t}</text>`);
return `<svg viewBox="0 0 ${w} ${h}" aria-label="체중 추이와 섭취량, 활동 시간">${s}</svg>`}
function balanceSvg(w){const rows=[['먹는 양 (g)',[61,3],[68,5],80],['시간 (분)',[43,52],[29,52],100]];let s='',y=4;
rows.forEach(([n,a,b,max])=>{s+=`<text x="0" y="${y+10}" opacity=".85" font-weight="600">${n}</text>`;y+=16;[['이전',a],['최근',b]].forEach(([l,p])=>{let x=34;s+=`<text x="0" y="${y+11}">${l}</text>`;p.forEach((v,k)=>{const bw=v/max*(w-40);s+=`<rect x="${x}" y="${y}" width="${Math.max(bw-2,2)}" height="14" rx="3" fill="${k?'currentColor':'var(--mid)'}" fill-opacity="${k?.35:1}"/>`;x+=bw});y+=20});y+=6});
return `<svg viewBox="0 0 ${w} ${y}" aria-label="식사·간식과 활동·휴식의 이전과 최근 구성">${s}</svg>`}
function patternSvg(w){const rows=Object.entries(times),rh=22,x=m=>40+m/1440*(w-46);let s='';
[0,720,1440].forEach((m,k)=>s+=`<text x="${x(m)}" y="${rows.length*rh+14}" text-anchor="${['start','middle','end'][k]}">${m/60}시</text>`);
rows.forEach(([n,v],r)=>{const cy=r*rh+11,mn=Math.min(...v),mx=Math.max(...v);s+=`<text x="0" y="${cy+4}" opacity=".85">${n}</text><line x1="40" x2="${w-6}" y1="${cy}" y2="${cy}" stroke="currentColor" stroke-opacity=".08"/><rect x="${x(mn)-4}" y="${cy-6}" width="${x(mx)-x(mn)+8}" height="12" rx="6" fill="var(--mid)" fill-opacity=".55"/>`;v.forEach((m,i)=>s+=`<circle cx="${x(m)}" cy="${cy}" r="2.6" fill="currentColor" fill-opacity="${i>7?1:.35}"/>`)});
return `<svg viewBox="0 0 ${w} ${rows.length*rh+18}" aria-label="모듈별 첫 기록 시각">${s}</svg>`}
function condSvg(w){const cw=(w-44)/N;let s='';['a','b','c'].forEach((n,r)=>{s+=`<text x="0" y="${r*22+12}">항목</text>`;for(let i=0;i<N;i++){const on=(i*7+r*3)%5!==0;s+=`<rect x="${44+i*cw}" y="${r*22}" width="${cw-3}" height="16" rx="3" fill="${on?'#7FB898':'currentColor'}" fill-opacity="${on?1:.08}"/>`}});return `<svg viewBox="0 0 ${w} 66" aria-label="날짜별 컨디션 확인">${s}</svg>`}
function careSvg(w){let s=`<line x1="8" x2="${w-8}" y1="24" y2="24" stroke="currentColor" stroke-opacity=".15"/>`;[[0,'#3A72C4'],[3,'#7FA8E0'],[5,'#B9C9E6'],[7,'#3A72C4'],[8,'#E0884F'],[10,'#7FA8E0'],[12,'#B9C9E6'],[14,'#3A72C4']].forEach(([i,c])=>s+=`<circle cx="${sx(i,w)}" cy="24" r="5" fill="${c}"/>`);
const ex=sx(8,w),d=sx(3,w)-sx(0,w);s+=`<rect x="${ex-d}" y="38" width="${d}" height="18" rx="4" fill="currentColor" fill-opacity=".06"/><rect x="${ex}" y="38" width="${d}" height="18" rx="4" fill="#E0884F" fill-opacity=".14"/>`;return `<svg viewBox="0 0 ${w} 60" aria-label="돌봄 사건과 전후 구간">${s}</svg>`}
const fill={w:()=>weightSvg(320,170),b:()=>balanceSvg(260),p:()=>patternSvg(260),c:()=>condSvg(260),k:()=>careSvg(260)};
document.querySelectorAll('[data-chart]').forEach(el=>el.innerHTML=fill[el.dataset.chart]());
requestAnimationFrame(() => {
  // Read every label before altering the SVG. Interleaving getBBox with
  // replaceWith forces a new layout for each label on the cover.
  const labels = Array.from(document.querySelectorAll('.card svg text'), text => ({
    text, bounds: text.getBBox(),
  }));
  for (const {text, bounds} of labels) {
    const bar = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
    const attributes = {
      x: bounds.x, y: bounds.y + bounds.height / 2 - 3,
      width: Math.max(bounds.width * .8, 10), height: 6, rx: 3,
      fill: 'currentColor', 'fill-opacity': .14,
    };
    for (const [name, value] of Object.entries(attributes)) bar.setAttribute(name, value);
    text.replaceWith(bar);
  }
});
})();
