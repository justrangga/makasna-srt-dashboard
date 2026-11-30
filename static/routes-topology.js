(function(){
'use strict';
const $=id=>document.getElementById(id);
let mode='topology',selected=null,scale=1,tx=0,ty=0,dragging=false,dragStart=null;
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const allRoutes=()=>Array.isArray(window.currentRoutes)?window.currentRoutes:[];
function routes(){
 const all=allRoutes();
 const search=($('route-search')?.value||'').toLowerCase().trim();
 const status=$('route-filter-status')?.value||'all';
 const schema=$('route-filter-schema')?.value||'all';
 return all.filter(r=>{
  if(search&&!(r.name||'').toLowerCase().includes(search)&&!(r.id||'').toLowerCase().includes(search))return false;
  if(status==='running'&&!r.running)return false;
  if(status==='stopped'&&r.running)return false;
  if(schema!=='all'){
   const pType=(r.primary_source?.type||'').toLowerCase();
   if(!pType.includes(schema))return false;
  }
  return true;
 });
}
function endpoint(src){if(!src)return'Input unavailable';return [String(src.type||'INPUT').replaceAll('_',' ').toUpperCase(),src.address||src.port||src.stream_id||src.url||'—'].filter(Boolean).join(' · ');}
function init(){
 const view=$('view-routes'),filter=view?.querySelector('.filter-bar');if(!filter||$('routes-workspace'))return;
 const monitor=filter.previousElementSibling;
 const shell=document.createElement('section');shell.id='routes-workspace';
 shell.innerHTML=`
 <div class="rt-kpis" id="rt-kpis"></div>
 <div class="rt-toolbar">
  <div class="rt-view-switch"><button type="button" data-mode="topology" class="active">♧ &nbsp;Topology</button><button type="button" data-mode="list">▦ &nbsp;List</button></div>
  <div class="rt-filters"></div>
  <button class="rt-create" type="button" onclick="openAddRouteModal()">＋ &nbsp;Create Route</button>
 </div>
 <div class="rt-topology-layout" id="rt-topology-layout">
  <section class="rt-canvas-wrap"><header class="rt-canvas-head"><div><strong>⚯ &nbsp;Broadcast Routing Topology</strong><small id="rt-canvas-subtitle">Live route and destination map</small></div><div class="rt-canvas-tools"><button type="button" id="rt-fit" title="Fit topology">⛶</button><button type="button" id="rt-reset" title="Reset view">⌗</button><button type="button" id="rt-zoom-in">＋</button><button type="button" id="rt-zoom-out">−</button></div></header><div class="rt-canvas" id="rt-canvas"><svg id="rt-svg" role="img" aria-label="Broadcast routing topology"></svg></div></section>
  <aside class="rt-inspector" id="rt-inspector"><div class="rt-inspector-empty">Select a route to inspect details.</div></aside>
 </div>
 <div class="rt-list-layout" id="rt-list-layout"></div>
 <section class="rt-add-destination"><div class="rt-add-copy"><strong>＋ &nbsp;Add Destination</strong><small>Distribute this route to multiple outputs</small></div><div class="rt-destination-types">
 ${[['SRT','SRT Caller','srt_caller'],['▶','RTMP Push','rtmp'],['◉','SRT Listener','srt_listener'],['▱','SRT Local','srt_local']].map(([icon,label,type])=>`<button type="button" data-dest-type="${type}" data-dest-label="${label}"><b>${icon}</b><span>${label}</span></button>`).join('')}
 </div></section>`;
 const table=filter.nextElementSibling,mobile=table?.nextElementSibling;
 filter.insertAdjacentElement('afterend',shell);
 shell.querySelector('.rt-filters').appendChild(filter);
 if(table)$('rt-list-layout').appendChild(table);
 if(mobile)$('rt-list-layout').appendChild(mobile);
 if(monitor){monitor.classList.add('rt-live-monitor');shell.insertAdjacentElement('afterend',monitor);}
 filter.classList.add('rt-filter-bar');
 shell.querySelectorAll('[data-mode]').forEach(b=>b.addEventListener('click',()=>setMode(b.dataset.mode)));
 $('rt-fit').onclick=fit;$('rt-reset').onclick=()=>{scale=1;tx=0;ty=0;draw();};
 $('rt-zoom-in').onclick=()=>zoom(1.12);$('rt-zoom-out').onclick=()=>zoom(.89);
 const canvas=$('rt-canvas');
 canvas.addEventListener('wheel',e=>{e.preventDefault();zoom(e.deltaY<0?1.08:.92,e.clientX,e.clientY);},{passive:false});
 canvas.addEventListener('pointerdown',e=>{if(e.target.closest('.rt-hit'))return;dragging=true;dragStart={x:e.clientX-tx,y:e.clientY-ty};canvas.setPointerCapture(e.pointerId);});
 canvas.addEventListener('pointermove',e=>{if(dragging){tx=e.clientX-dragStart.x;ty=e.clientY-dragStart.y;draw();}});
 canvas.addEventListener('pointerup',()=>dragging=false);canvas.addEventListener('pointercancel',()=>dragging=false);
 shell.querySelectorAll('[data-dest-type]').forEach(b=>b.addEventListener('click',()=>quickDestination(b.dataset.destType,b.dataset.destLabel)));
 const original=window.renderRoutes;if(typeof original==='function')window.renderRoutes=function(){original();render();};
 render();
}
function zoom(f,x,y){const c=$('rt-canvas');if(!c)return;const old=scale;scale=Math.max(.55,Math.min(1.8,scale*f));if(x!=null){const r=c.getBoundingClientRect(),px=x-r.left,py=y-r.top;tx=px-(px-tx)*(scale/old);ty=py-(py-ty)*(scale/old);}draw();}
function render(){
 if(!$('routes-workspace'))return;const rs=routes(),running=rs.filter(r=>r.running).length,stopped=rs.length-running;
 const failover=rs.filter(r=>Boolean(r.secondary_source&&r.secondary_source.enabled)).length;
 const destinations=rs.reduce((n,r)=>n+(Array.isArray(r.destinations)?r.destinations.length:0),0);
 $('rt-kpis').innerHTML=[
 ['♧','Total Routes',rs.length,'neutral'],['▷','Running',running,'green'],['Ⅱ','Stopped',stopped,'neutral'],['↔','Failover Enabled',failover,'amber'],['▱','Total Destinations',destinations,'neutral']
 ].map(([ic,label,val,tone])=>`<article class="rt-kpi"><b>${ic}</b><div><span>${label}</span><strong>${val}</strong></div><i class="${tone}"></i></article>`).join('');
 $('rt-canvas-subtitle').textContent=rs.length+' Routes · '+destinations+' Destinations';
 if(!selected||!rs.some(r=>String(r.id)===String(selected)))selected=rs[0]?.id||null;
 draw();if(selected){const r=rs.find(x=>String(x.id)===String(selected));if(r)inspector(r);}else{$('rt-inspector').innerHTML='<div class="rt-inspector-empty">'+(allRoutes().length?'No routes match the current filter.':'Select a route to inspect details.')+'</div>';}
}
function draw(){
 const svg=$('rt-svg');if(!svg)return;const rs=routes(),r=rs.find(x=>String(x.id)===String(selected));
 const width=980,height=500;svg.setAttribute('viewBox',`0 0 ${width} ${height}`);svg.setAttribute('width','100%');svg.setAttribute('height','100%');
 if(!r){const msg=allRoutes().length?'No routes match the current filter.':'No routes configured. Create a route to build the topology.';svg.innerHTML=`<text x="490" y="245" text-anchor="middle" class="rt-empty-text">${msg}</text>`;return;}
 const isRunning=Boolean(r.running);
 const sources=[{label:'Primary',src:r.primary_source,active:isRunning&&(r.current_active_source||'primary')==='primary'},...(r.secondary_source?.enabled?[{label:'Secondary',src:r.secondary_source,active:isRunning&&(r.current_active_source||'primary')==='secondary'}]:[])];
 const dests=Array.isArray(r.destinations)?r.destinations:[];
 const ys=dests.map((d,i)=>88+i*(dests.length>1?330/(dests.length-1):0));
 const routeY=250,sourceX=26,routeX=326,destX=690;
 const parts=[`<g transform="translate(${tx} ${ty}) scale(${scale})">`];
 parts.push('<rect x="18" y="30" width="180" height="30" rx="15" class="rt-group-pill"/><text x="108" y="50" text-anchor="middle" class="rt-group-label">INPUT SOURCES ('+sources.length+')</text>');
 parts.push('<rect x="690" y="30" width="240" height="30" rx="15" class="rt-group-pill"/><text x="810" y="50" text-anchor="middle" class="rt-group-label">DESTINATIONS ('+dests.length+')</text>');
 sources.forEach((s,i)=>{const y=sources.length===1?routeY-35:routeY-72+i*145;parts.push(`<path d="M 218 ${y+37} C 265 ${y+37},280 ${routeY},326 ${routeY}" class="rt-edge ${s.active?'active':''}"/><rect x="${sourceX}" y="${y}" width="192" height="74" rx="10" class="rt-node rt-source ${s.active?'active':''}"/><text x="48" y="${y+28}" class="rt-node-title">${esc(s.label)} · ${esc(s.src?.type||'Input').toUpperCase()}</text><text x="48" y="${y+49}" class="rt-node-sub">${esc(endpoint(s.src))}</text><circle cx="35" cy="${y+37}" r="5" class="rt-node-dot"/>`);});
 parts.push(`<rect x="326" y="180" width="245" height="140" rx="15" class="rt-node rt-core ${r.running?'running':'stopped'}"/><circle cx="367" cy="225" r="19" class="rt-core-icon"/><text x="367" y="231" text-anchor="middle" class="rt-node-title">♧</text><text x="400" y="215" class="rt-node-sub">ROUTE ${esc(r.id)}</text><text x="400" y="244" class="rt-core-title">${esc(r.name||r.id)}</text><rect x="400" y="260" width="94" height="23" rx="12" class="rt-status-pill ${r.running?'running':'stopped'}"/><text x="447" y="276" text-anchor="middle" class="rt-status-text">${r.running?'● RUNNING':'○ STOPPED'}</text><text x="400" y="301" class="rt-node-sub">Active: ${esc((r.current_active_source||'primary').replaceAll('_',' '))}</text><rect x="322" y="176" width="253" height="148" rx="18" class="rt-hit" data-route="${esc(r.id)}"/>`);
 dests.forEach((d,i)=>{const y=ys[i]||88,label=d.label||d.type||'Output',type=String(d.type||'').replaceAll('_',' ').toUpperCase();parts.push(`<path d="M 571 250 C 630 250,635 ${y+22},690 ${y+22}" class="rt-edge ${isRunning?'active':''}"/><rect x="690" y="${y}" width="240" height="46" rx="9" class="rt-node rt-dest"/><text x="707" y="${y+19}" class="rt-node-title">${esc(type)}</text><text x="707" y="${y+35}" class="rt-node-sub">${esc(label)}</text><circle cx="912" cy="${y+23}" r="4" class="rt-node-dot"/>`);});
 parts.push('</g>');svg.innerHTML=parts.join('');
 svg.querySelectorAll('.rt-hit').forEach(el=>el.addEventListener('click',()=>{selected=el.dataset.route;render();}));
}
function inspector(r){
 const status=r.running?'RUNNING':'STOPPED',dests=r.destinations||[];
 const loss=r.stats?.packet_loss_pct??r.stats?.packet_loss_percent;
 $('rt-inspector').innerHTML=`<header class="rt-inspector-head"><strong>♧ &nbsp;Route Detail</strong><span>ROUTE ${esc(String(r.id).slice(0,8))}</span></header><div class="rt-inspector-main"><small>ROUTE ${esc(r.id)}</small><h3>${esc(r.name||r.id)}</h3><b class="rt-state ${r.running?'running':'stopped'}">● ${status}</b><div class="rt-actions"><button data-action="toggle">${r.running?'■ Stop':'▷ Start'}</button><button data-action="edit">✎ Edit</button><button data-action="more">⧉ Clone</button></div></div>
 <section class="rt-detail"><h4>ⓘ &nbsp;General</h4><dl><dt>Route ID</dt><dd>${esc(r.id)}</dd><dt>Name</dt><dd>${esc(r.name||'—')}</dd><dt>Status</dt><dd>${status}</dd><dt>Created</dt><dd>${esc(r.created_at||r.created||'—')}</dd></dl></section>
 <section class="rt-detail"><h4>♧ &nbsp;Input &amp; Failover</h4><dl><dt>Primary</dt><dd>${esc(endpoint(r.primary_source))}</dd><dt>Secondary</dt><dd>${r.secondary_source?.enabled?esc(endpoint(r.secondary_source)):'Disabled'}</dd><dt>Failover</dt><dd>${esc(r.failover_policy==='auto_failover'?'Automatic failover':r.failover_policy==='manual'?'Manual failover':r.failover_policy||'Not configured')}</dd></dl></section>
 <section class="rt-detail"><h4>▱ &nbsp;Destinations (${dests.length})</h4><div class="rt-destination-list">${dests.map(d=>`<div><span>●</span>${esc(d.label||d.type||'Output')}<small>${esc(String(d.type||'').toUpperCase())}</small></div>`).join('')||'<em>No destinations configured</em>'}</div></section>
 <section class="rt-detail"><h4>⌁ &nbsp;Telemetry (Live)</h4><dl><dt>Bitrate</dt><dd>${r.stats?.receive_rate_mbps!=null?esc(r.stats.receive_rate_mbps)+' Mbps':'—'}</dd><dt>RTT</dt><dd>${r.stats?.rtt_ms!=null?esc(r.stats.rtt_ms)+' ms':'—'}</dd><dt>Packet Loss</dt><dd>${loss!=null?esc(loss)+'%':'—'}</dd></dl><button class="rt-inspect-btn" data-action="inspect">Open Full Telemetry →</button></section>`;
 $('rt-inspector').querySelector('[data-action="toggle"]').onclick=()=>r.running?window.stopRoute(r.id):window.startRoute(r.id);
 $('rt-inspector').querySelector('[data-action="edit"]').onclick=()=>window.editRoute(r.id);
 $('rt-inspector').querySelector('[data-action="inspect"]').onclick=()=>window.inspectRoute(r.id);
 $('rt-inspector').querySelector('[data-action="more"]').onclick=()=>{if(window.cloneRoute)window.cloneRoute(r.id);};
}
function setMode(next){mode=next;$('rt-topology-layout').style.display=mode==='topology'?'grid':'none';$('rt-list-layout').style.display=mode==='list'?'block':'none';document.querySelectorAll('#routes-workspace [data-mode]').forEach(b=>b.classList.toggle('active',b.dataset.mode===mode));}
function fit(){scale=1;tx=0;ty=0;draw();}
function quickDestination(type,label){
 window.openAddRouteModal();
 setTimeout(()=>{const c=$('destinations-container');if(!c)return;c.innerHTML='';if(window.resetDestinationsForQuickAdd)window.resetDestinationsForQuickAdd();const port=type==='srt_listener'?(typeof window.getNextAvailableFanoutPort==='function'?window.getNextAvailableFanoutPort(12105):12105):undefined;window.addDestinationRow({label:label+' Output',type:type,port:port});if(window.updateDestinationsEmptyState)window.updateDestinationsEmptyState();if(window.routeWizardRender)window.routeWizardRender();},0);
}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',init);else init();
setInterval(render,4000);
})();