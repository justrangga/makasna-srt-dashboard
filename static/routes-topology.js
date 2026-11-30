(function () {
  'use strict';
  const $ = (id) => document.getElementById(id);
  let mode = 'topology', selected = null, scale = 1, tx = 0, ty = 0, dragging = false, dragStart = null;
  function endpoint(src) {
    if (!src) return 'Source unavailable';
    return [String(src.type || 'INPUT').toUpperCase(), src.port || src.stream_id || src.url || '—'].filter(Boolean).join(' · ');
  }
  function init() {
    const filter = document.querySelector('#view-routes .filter-bar');
    if (!filter || $('routes-workspace')) return;
    const shell = document.createElement('section');
    shell.id = 'routes-workspace';
    shell.innerHTML = `
      <div class="rt-toolbar">
        <div class="rt-summary" id="rt-summary"></div>
        <div class="rt-tools">
          <div class="rt-switch" role="group" aria-label="Route view">
            <button type="button" data-mode="topology" class="active">Topology</button>
            <button type="button" data-mode="list">List View</button>
          </div>
          <button type="button" class="rt-tool-btn" id="rt-fit">Fit topology</button>
          <button type="button" class="rt-tool-btn" id="rt-reset">Reset</button>
        </div>
      </div>
      <div class="rt-topology-layout" id="rt-topology-layout">
        <div class="rt-canvas-wrap">
          <div class="rt-canvas-head"><span>ROUTE SIGNAL FLOW</span><span>Scroll to zoom · Drag to pan · Select a route for details</span></div>
          <div class="rt-canvas" id="rt-canvas"><svg id="rt-svg" role="img" aria-label="Route topology"></svg></div>
        </div>
        <aside class="rt-inspector" id="rt-inspector"><div class="rt-inspector-empty">Select a route node to inspect its signal path.</div></aside>
      </div>
      <div class="rt-list-layout" id="rt-list-layout"></div>`;
    // Capture the existing route table/cards before inserting the workspace.
    // Otherwise filter.nextElementSibling would point to shell itself and moving
    // that node into #rt-list-layout would create a DOM hierarchy cycle.
    const table = filter.nextElementSibling;
    const mobile = table && table.nextElementSibling;
    filter.insertAdjacentElement('afterend', shell);
    if (table) $('rt-list-layout').appendChild(table);
    if (mobile) $('rt-list-layout').appendChild(mobile);
    filter.classList.add('rt-filter-bar');
    shell.querySelectorAll('[data-mode]').forEach(btn => btn.addEventListener('click', () => setMode(btn.dataset.mode)));
    $('rt-fit').addEventListener('click', fit);
    $('rt-reset').addEventListener('click', () => { scale=1; tx=0; ty=0; draw(); });
    const canvas = $('rt-canvas');
    canvas.addEventListener('wheel', e => { e.preventDefault(); const old=scale; scale=Math.max(.55,Math.min(1.8,scale*(e.deltaY<0?1.08:.92))); const rect=canvas.getBoundingClientRect(); const x=e.clientX-rect.left,y=e.clientY-rect.top; tx=x-(x-tx)*(scale/old); ty=y-(y-ty)*(scale/old); draw(); }, {passive:false});
    canvas.addEventListener('pointerdown', e => { if(e.target.closest('.rt-node')) return; dragging=true; dragStart={x:e.clientX-tx,y:e.clientY-ty}; canvas.setPointerCapture(e.pointerId); });
    canvas.addEventListener('pointermove', e => { if(!dragging)return; tx=e.clientX-dragStart.x; ty=e.clientY-dragStart.y; draw(); });
    canvas.addEventListener('pointerup', () => dragging=false);
    const original = window.renderRoutes;
    if (typeof original === 'function') window.renderRoutes = function(){ original(); render(); };
    render();
  }
  function routes(){ return Array.isArray(window.currentRoutes) ? window.currentRoutes : []; }
  function render(){
    if(!$('routes-workspace')) return;
    const rs=routes(), running=rs.filter(r=>r.running).length;
    $('rt-summary').innerHTML = [['TOTAL',rs.length],['RUNNING',running],['STOPPED',rs.length-running]].map(([k,v])=>`<div class="rt-stat"><span>${k}</span><b>${v}</b></div>`).join('');
    draw();
    if(selected){ const r=rs.find(x=>x.id===selected); if(r) inspector(r); else selected=null; }
  }
  function draw(){
    const svg=$('rt-svg'); if(!svg)return;
    const rs=routes(), width=Math.max(900,Math.min(1800,rs.length*360+260)), rowH=150, height=Math.max(320,rs.length*rowH+70);
    svg.setAttribute('viewBox',`0 0 ${width} ${height}`); svg.setAttribute('width',width); svg.setAttribute('height',height);
    const parts=[`<g transform="translate(${tx} ${ty}) scale(${scale})">`];
    rs.forEach((r,i)=>{
      const y=48+i*rowH, sourceX=30, routeX=width*.39, destX=width*.72;
      const primary=endpoint(r.primary_source), dests=Array.isArray(r.destinations)?r.destinations:[];
      const active=r.running?'running':'stopped', sec=r.secondary_source&&r.secondary_source.enabled;
      const node=(x,yy,w,h,cls,title,sub)=>`<rect x="${x}" y="${yy}" width="${w}" height="${h}" rx="9" class="${cls}"/><text x="${x+13}" y="${yy+25}" class="rt-node-title">${esc(title)}</text><text x="${x+13}" y="${yy+46}" class="rt-node-sub">${esc(sub)}</text>`;
      parts.push(`<g class="rt-route-row"><path class="rt-edge" d="M ${sourceX+190} ${y+34} C ${sourceX+240} ${y+34},${routeX-55} ${y+34},${routeX} ${y+34}"/><path class="rt-edge" d="M ${routeX+190} ${y+34} C ${routeX+245} ${y+34},${destX-55} ${y+34},${destX} ${y+34}"/>`);
      parts.push(node(sourceX,y,190,68,'rt-node rt-source', 'INPUT',primary));
      parts.push(node(routeX,y,190,68,`rt-node rt-core ${active}`,r.name||r.id,`${active.toUpperCase()} · ${String(r.current_active_source||'primary').toUpperCase()}`));
      parts.push(node(destX,y,Math.max(190,width-destX-25),68,'rt-node rt-dest',`${dests.length} OUTPUTS`,dests.map(d=>String(d.label||d.type||'Output')).slice(0,3).join(' / ')||'No destinations'));
      if(sec) parts.push(`<text x="${sourceX}" y="${y+88}" class="rt-node-sub">SECONDARY · ${esc(endpoint(r.secondary_source))}</text>`);
      parts.push(`<rect x="${routeX-4}" y="${y-4}" width="198" height="76" rx="12" class="rt-hit" data-route="${esc(r.id)}"/><text x="${sourceX}" y="${y+110}" class="rt-row-meta">ID: ${esc(r.id)}</text></g>`);
    });
    parts.push('</g>'); svg.innerHTML=parts.join('');
    svg.querySelectorAll('.rt-hit').forEach(el=>el.addEventListener('click',()=>{selected=el.dataset.route; const r=routes().find(x=>x.id===selected); if(r)inspector(r); }));
    $('rt-canvas').style.minHeight=Math.min(650,height*scale+40)+'px';
  }
  function inspector(r){
    $('rt-inspector').innerHTML=`<div class="rt-inspector-head"><span>ROUTE INSPECTOR</span><b class="${r.running?'is-running':'is-stopped'}">${r.running?'RUNNING':'STOPPED'}</b></div>
      <h3>${esc(r.name||r.id)}</h3><div class="rt-id">${esc(r.id)}</div>
      <div class="rt-detail"><label>PRIMARY INPUT</label><strong>${esc(endpoint(r.primary_source))}</strong></div>
      ${r.secondary_source&&r.secondary_source.enabled?`<div class="rt-detail"><label>SECONDARY INPUT</label><strong>${esc(endpoint(r.secondary_source))}</strong></div>`:''}
      <div class="rt-detail"><label>FAILOVER POLICY</label><strong>${esc(r.failover_policy||'—')}</strong></div>
      <div class="rt-detail"><label>DESTINATIONS (${(r.destinations||[]).length})</label><strong>${(r.destinations||[]).map(d=>esc(d.label||d.type||'Output')).join('<br>')||'None configured'}</strong></div>
      <div class="rt-detail"><label>RECEIVE RATE / RTT</label><strong>${r.stats?esc(r.stats.receive_rate_mbps??'—')+' Mbps · '+esc(r.stats.rtt_ms??'—')+' ms':'—'}</strong></div>
      <div class="rt-actions"><button data-action="inspect">Inspect telemetry</button><button data-action="edit">Edit route</button></div>`;
    $('rt-inspector').querySelector('[data-action="inspect"]').onclick=()=>window.inspectRoute(r.id);
    $('rt-inspector').querySelector('[data-action="edit"]').onclick=()=>window.editRoute(r.id);
  }
  function setMode(next){mode=next; $('rt-topology-layout').style.display=mode==='topology'?'grid':'none'; $('rt-list-layout').style.display=mode==='list'?'block':'none'; document.querySelectorAll('.rt-switch button').forEach(b=>b.classList.toggle('active',b.dataset.mode===mode)); }
  function fit(){scale=1;tx=0;ty=0;draw();}
  function esc(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
  if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',init);else init();
  setInterval(render,4000);
})();