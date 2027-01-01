const $=s=>document.querySelector(s)
const esc=x=>String(x).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;').replaceAll('>','&gt;')
const ico=(name,size=16)=>`<svg width="${size}" height="${size}" aria-hidden="true"><use href="#i-${name}"/></svg>`
const logo=p=>`<span class="native ${p}">${ico(p,30)}</span><span class="product-name">${products[p]}<small>openci-${p}</small></span>`
const brand=()=>`<div class="brand"><img src="/fox.svg" alt="" width="48" height="48">OpenCI</div>`
const rowIcon=r=>`<span class="type-icon ${r.drift?'dr':'pl'}">${ico(r.drift?'radar':'file-diff',19)}</span>`
const direction={Completed:'done',Failed:'bad',Unresolved:'warn','In progress':'busy',Ready:'done',Planned:'done',Abandoned:'neutral',Superseded:'neutral',Skipped:'neutral',Unknown:'neutral',Clean:'ok',Drifted:'warn'}
const warningLabel=r=>!r.risk?'':r.resources?'Destroy plan':r.risks.map(([name,n])=>plural(n,name)).join(', ')
// The registry is newest first. List sorting and filters must never redefine recency.
const latestDrift=r=>currentCheck(checks.get(r.i))
const latestRun=r=>targets.get(r.i)[0]
const historicalCheck=r=>r.drift&&!!latestDrift(r)&&r.index>latestDrift(r).index
const runDate=r=>formatDay(r.time)+', '+clock(r.time).slice(0,5)+' UTC'
const findingLabel=r=>r.drift&&(r.running||r.execution==='Skipped')?'':r.finding||warningLabel(r)
function finding(r){
  return r.drift?status(r.finding):`<span class="status warn"><span class="sig">${ico('triangle-alert',17)}</span>${warningLabel(r)}</span>`
}
function status(label,text=label){
  const kind=direction[label]||'neutral'
  const symbol={done:'circle-check',ok:'check',bad:'x',busy:'loader-circle',neutral:'circle-question-mark',warn:'triangle-alert'}[kind]
  return `<span class="status ${kind}"><span class="sig">${ico(symbol,kind==='ok'||kind==='bad'?12:17)}</span>${text}</span>`
}
const executionStatus=r=>status(r.execution,r.verifiedStack?'Run failed':r.execution)
const action=(cmd,icon,label,cls='btn')=>`<button type="button" class="${cls}" data-act="${cmd}" aria-label="${label}" title="${label}">${ico(icon,17)}<span>${label}</span></button>`
const copy=(val,label)=>`<button class="iconbtn copy" data-copy="${esc(val)}" aria-label="Copy ${label}" title="Copy ${label}">${ico('copy',14)}</button>`
const url=(id='',page=view,p=product)=>'#/'+p+'/'+page+(id?'/'+id:'')
const nav=(to,text,count)=>`<a href="${url('',to)}" ${to===view?'aria-current="page"':''}>${ico(to==='runs'?'circle-play':'radar',18)}${text}<span class="nav-count">${count}</span></a>`
function themeButton(){
  const light=document.documentElement.dataset.theme==='light'
  const label=light?'Switch to dark mode':'Switch to light mode'
  const button=$('[data-act=theme]')
  button.title=label
  button.setAttribute('aria-label',label)
  button.innerHTML=ico(light?'moon':'sun',18)
}
function mast(){
  const title=isDrift()?'Drift':'Runs'
  $('#mast').innerHTML=`<div class="mast">
    <div class="rail">
      ${brand()}
      <div class="product">${logo(product)}</div>
      <nav aria-label="Primary">
        ${nav('runs','Runs',rows.length)}${local?'':nav('drift','Drift',checks.size)}
      </nav>
      ${action('help','book-open','Help','guide')}
    </div>
    <div class="tools">
      <div class="path">${current?`<a href="${url()}">${title}</a><span>/</span> ${esc(current.target)}`:title}</div>
      <button type="button" class="quiet refresh" data-act="refresh" aria-label="Refresh history" title="Refresh history">
        ${ico('refresh-cw',15)}<span>Refresh<span class="day"> · ${local?'SQLite':'DynamoDB'} · ${clock(snapshot)} UTC</span></span>
      </button>
      <button type="button" class="iconbtn theme" data-act="theme"></button>
    </div></div>`
  themeButton()
}
const filters={
 runs:[['all','All runs',()=>true],['attention','Needs attention',r=>r.attention],['risk','Destructive',r=>r.risk],['changes','Applies and destroys',r=>r.confirmed],['failed','Failed',r=>r.failed],['busy','In progress',r=>r.running]],
 drift:[['all','All targets',()=>true],...['Drifted','Unknown','Clean'].map(key=>[key.toLowerCase(),key,r=>r.finding===key])]
}
const values=key=>[...new Set(rows.filter(r=>!isDrift()||r===latestDrift(r)).map(r=>r[key]).filter(Boolean))].sort()
const more=()=>[
 ...isDrift()?[]:[['verb','Run type',values('verb')]],
 ['execution','Execution',values('execution')],
 ['region','Region',values('region')],
 ['when','Started',['Last hour','Last 24 hours','Last 3 days']]]
const filterCount=()=>more().filter(([k])=>state[k]).length
const filtered=()=>!!(state.query||state.repo||filterCount()||state.group!=='all')
function select(field,label,options,first){
  if(state[field]&&!options.includes(state[field]))options=[...options,state[field]]
  return `<select aria-label="${label}" data-filter="${field}"><option value="">${first||'All'}</option>${options.map(v=>`<option ${state[field]===v?'selected':''}>${esc(v)}</option>`).join('')}</select>`
}
const mapMode=()=>!isDrift()&&state.layout==='map'
const orderOptions='<option value="time-desc">Newest first</option><option value="time-asc">Oldest first</option><option value="target-asc">Target A–Z</option><option value="target-desc">Target Z–A</option>'
function list(){
  const drift=isDrift()
  $('#content').innerHTML=`<div class="frame list">
   <div class="titlebar">
    <div class="heading"><h1>${drift?'Drift':'Runs'}</h1>${drift?'<span class="subhead">Latest check per target</span>':''}</div>
    ${drift?'':`<div class="layout" role="group" aria-label="Runs view">
      ${['list','map'].map(key=>`<button data-layout="${key}" aria-pressed="${state.layout===key}">${ico(key,17)}${key==='list'?'List':'Map'}</button>`).join('')}
    </div>`}
   </div>
   <div class="toolbar">
    <div class="quick-nav">
      <button class="shift before" aria-controls="tabs" aria-label="Show earlier filters" data-shift="-1" hidden>${ico('chevron-left',19)}</button>
      <div id="tabs" class="tabs ${view}" role="group" aria-label="Quick filters"></div>
      <button class="shift after" aria-controls="tabs" aria-label="Show more filters" data-shift="1" hidden>${ico('chevron-right',19)}</button>
    </div>
    <div class="controls">
     <div class="search">${ico('search',16)}<input type="search" aria-label="Search ${view}" id="search" autocomplete="off" spellcheck="false" placeholder="${local?'Search stack, path or run ID':'Search target, PR, commit or run ID'}" value="${esc(state.query)}"><kbd>/</kbd></div>
     ${local?'':`<label class="btn repo">${ico('github',16)}${select('repo','Repository',values('repo'),'All repositories')}${ico('chevron-down',14)}</label>`}
     <button class="btn filter" data-act="filters" aria-expanded="${state.filtersOpen}" aria-controls="filters">${ico('list-filter',17)}Filters<span id="fcount"></span></button>
     ${mapMode()?`<select id="maporder" data-order aria-label="Sort runs" title="Group each page by repository in order of first match">${orderOptions}</select>`:''}
     <span id="count" role="status"></span>
    </div>
   </div>
   <div class="filters" id="filters" ${state.filtersOpen?'':'hidden'}><label class="mobileorder">Sort by<select aria-label="Sort runs" data-order id="ordering">${orderOptions}</select></label>${more().map(([key,label,opts])=>`<label>${label}${select(key,label,opts)}</label>`).join('')}<button class="link" data-act="resetMore">Reset filters</button></div>
   <div id="active"></div><div id="results"></div>
  </div>`
  $('#tabs').addEventListener('scroll',filterEdges,{passive:true})
  results()
  if(!rows.length || (drift&&!checks.size)){
    $('.toolbar').hidden=true
    $('.layout')?.setAttribute('hidden','')
    $('#results').innerHTML=`<div class="panel empty">${ico('inbox',28)}<h2>No ${drift?'drift checks':'runs'} recorded</h2><p>${local?'The local journal is empty.':'Check the selected trigger or refresh after a run.'}</p></div>`
  }
}
// Keep a focused shortcut and its count clear of either scroll control.
function filterEdges(){
  const rail=$('#tabs')
  if(!rail)return
  const before=$('.shift.before'),after=$('.shift.after')
  before.hidden=rail.scrollLeft<=1
  after.hidden=rail.scrollWidth-rail.clientWidth-rail.scrollLeft<=1
  // Name the active filter beside Clear all while its button is obscured.
  const chip=$('[data-act="clearGroup"]')
  if(!chip)return
  const active=$('#tabs [aria-pressed=true]')
  const left=active.offsetLeft-rail.scrollLeft
  const inset=control=>control.hidden?0:control.offsetWidth+8
  chip.hidden=left>=inset(before)&&left+active.offsetWidth<=rail.clientWidth-inset(after)
}
function showFilter(button){
  if(!button)return
  const rail=$('#tabs')
  filterEdges()
  const left=button.offsetLeft-rail.scrollLeft
  const right=left+button.offsetWidth
  if(left<$('.shift.before').offsetWidth+4)rail.scrollLeft+=left-48
  else if(right>rail.clientWidth-$('.shift.after').offsetWidth-4)rail.scrollLeft+=right-rail.clientWidth+48
  filterEdges()
}
function revealActive(){
  showFilter($('#tabs :focus')||$('#tabs [aria-pressed=true]'))
}
function scopeRows(){
  const base=isDrift()?rows.filter(r=>r.drift&&r===latestDrift(r)):rows
  const terms=state.query.trim().toLowerCase().split(/\s+/)
  return base.filter(r=>{
    if(['repo','region','execution','verb'].some(k=>state[k]&&r[k]!==state[k]))return false
    if(state.when&&snapshot-r.time>({'Last hour':1,'Last 24 hours':24,'Last 3 days':72}[state.when]*36e5))return false
    const text=[r.id,r.sha,r.repo,r.actor,r.requester,r.pr?'#'+r.pr:'',r.folder,r.target,r.region,r.account,r.verb,r.execution,r.outcome,r.finding,r.risk?'risky':'',r.stack_id||r.arn,r.change_set_id,r.name,r.execution_id,r.status,r.pipeline,triggers[r.trigger_event]].join(' ').toLowerCase()
    return terms.every(q=>text.includes(q))
  })
}
const quickTitles={attention:'Failed or unresolved runs, destructive or unclear previews, reports of troubled stacks, unmerged applies, current drift findings',changes:'Confirmed applies and destroys, with their recorded outcome',risk:'Previews with removals, replacements or a stack deletion',unknown:'No conclusive drift evidence',clean:'A successful check explicitly reported no differences'}
function results(){
  document.querySelectorAll('[data-order]').forEach(el=>el.value=state.sort+(state.asc?'-asc':'-desc'))
  const base=scopeRows(), drift=isDrift()
  // The local journal has no confirmation record, so it cannot fill this filter.
  const options=filters[view].filter(([key])=>!local||key!=='changes')
  const focus=document.activeElement?.dataset
  $('#tabs').innerHTML=options.map(([key,name,pred])=>`<button data-group="${key}" aria-pressed="${state.group===key}" title="${quickTitles[key]||name}">${key==='all'?'':'<i aria-hidden="true"></i>'}${name}<span>${base.filter(pred).length}</span></button>`).join('')
  $('#fcount').textContent=filterCount()||''
  const [,groupName,matches]=options.find(o=>o[0]===state.group)
  const groupChip=state.group==='all'?'':`<button class="filtertag" data-act="clearGroup" aria-label="Remove ${groupName} filter" hidden>${groupName} ${ico('x',13)}</button>`
  $('#active').innerHTML=groupChip+more().filter(([k])=>state[k]).map(([k,label])=>`<button class="filtertag" data-unset="${k}">${label} · ${esc(state[k])} ${ico('x',13)}</button>`).join('')+(filtered()?'<button class="link" data-act="clear">Clear all</button>':'')
  const filteredRows=base.filter(matches).sort((a,b)=>(state.asc?1:-1)*(state.sort==='time'?a.time-b.time:a.target.localeCompare(b.target)))
  const count=filteredRows.length
  state.page=Math.max(0,Math.min(state.page,Math.ceil(count/limit)-1))
  const start=state.page*limit, page=filteredRows.slice(start,start+limit)
  const th=(label,k)=>`<th scope="col" aria-sort="${state.sort===k?(state.asc?'ascending':'descending'):'none'}"><button data-sort="${k}">${label}${ico(state.sort===k?state.asc?'arrow-up':'arrow-down':'arrow-up-down',14)}</button></th>`
  const targetCol=th('Target','target')
  const chronology=`<th class="checks-head" scope="col"><span class="sr check-label">Recent checks</span><span class="sequence">Older ${ico('arrow-right',14)} <strong>Latest</strong></span></th>`
  const headers=drift?targetCol+'<th>Drift status</th><th>Execution</th>'+chronology:'<th>Run</th>'+targetCol+'<th>Result</th><th>Execution</th>'
  const controls=count>limit?`<div class="pages"><button class="iconbtn" aria-label="Previous page" data-page="-1" ${!start?'disabled':''}>${ico('chevron-left')}</button>${Array.from({length:Math.ceil(count/limit)},(_,n)=>n).filter(n=>Math.abs(n-state.page)<=2).map(n=>`<button class="iconbtn" data-goto="${n}" aria-label="Page ${n+1}" ${n===state.page?'aria-current="page"':''}>${n+1}</button>`).join('')}<button class="iconbtn" aria-label="Next page" data-page="1" ${start+limit>=count?'disabled':''}>${ico('chevron-right')}</button></div>`:''
  const unit=drift?'target':'run'
  const content=mapMode()?runMap(page):`<table class="${view}" aria-label="${drift?'Latest drift checks':'Run history'}"><thead><tr>${headers}<th>${local?'Operation':'Source'}</th>${th(drift?'Checked':'Started','time')}<th aria-label="Details"></th></tr></thead><tbody>${page.map(row).join('')}</tbody></table>`
  disconnectMap()
  $('#results').innerHTML=count?`<div class="${mapMode()?'map-results':'panel registry'}">${content}
   <div class="foot"><span>${start+1}–${start+page.length} of ${count} ${unit}${count!==1?'s':''}</span>${controls}<span class="stamp">${ico('clock-3',14)} ${formatDay(snapshot)} · ${clock(snapshot)} UTC</span></div></div>`:`<div class="panel empty">${ico('search',28)}<h2>No matching ${unit}s</h2><p>Try a different search or remove a filter.</p><button data-act="clear" class="btn primary">Clear search and filters</button></div>`
  if(mapMode()&&count)connectMap()
  revealActive()
  $('#count').textContent=(count>limit?`${start+1}–${start+page.length} of `:'')+count+' '+unit+(count===1?'':'s')
  for(const k of ['group','sort','goto','page'])if(focus?.[k])document.querySelector(`[data-${k}="${focus[k]}"]:not(:disabled)`)?.focus({preventScroll:true})
}
const overallStatus=r=>r.overall?`<small class="${direction[executionNames[r.status]]}">${r.overall}</small>`:''
const troubledStatus=r=>`<span class="risk">${ico('triangle-alert',15)}${esc(r.stack_status)}</span>`
function result(r){
  if(r.reconciliation)return '<span class="risk">Do not resubmit</span>'
  if(Object.hasOwn(skips,r.skipped))return `<span class="muted">${skips[r.skipped]}</span>`
  if(r.drift&&r.running)return '<span class="muted">In progress</span>'
  if(r.execution==='Submitted')return '<span class="muted">Awaiting verified result</span>'
  if(historicalCheck(r))return `<span class="past-result">${status(r.finding)}<small>Historical</small></span>`
  if(r.drift)return status(r.finding)
  if(r.verifiedStack)return `<span>${esc(r.verifiedStack).replaceAll('_','_<wbr>')}</span>`
  if(r.execution==='Failed')return `<span class="bad">${esc(r.outcome||'Failed').replaceAll('_','_<wbr>')}</span>`
  if(r.execution==='In progress')return '<span class="muted">In progress</span>'
  if(r.action==='report'&&r.overall)return `<span>${troubled(r)?troubledStatus(r):esc(r.stack_status||'No evidence')} ${overallStatus(r)}</span>`
  if(r.request_only)return 'Request only'
  if(r.confirmed)return changeResult(r)
  const value=stackResult(r)
  return r.overall?`<div>${value}${overallStatus(r)}</div>`:value
}
// The approved list is what was asked for. It is never shown as the outcome.
function changeResult(r){
  const approved=outline(r)
  return `<div>${esc(r.stack_status||'No evidence')}${approved?`<small>Approved · ${esc(approved)}</small>`:''}</div>`
}
function stackResult(r){
  if(unread(r)){
    const before=r.before.StackStatus
    return (r.stack_status||before)===before?esc(outline(r)):esc(r.stack_status)
  }
  if(r.resources)return outline(r)
  if(r.no_change===true)return 'No changes'
  if(troubled(r))return troubledStatus(r)
  if(r.preview&&r.changes?.length===0&&(r.stack_status||'AVAILABLE')==='AVAILABLE')return 'No resource changes listed'
  if(!r.changes?.length)return esc(r.stack_status||r.operation||'No evidence')
  const vague=unclear(r)?', effect unknown'+(r.others>1?' for '+unclear(r):''):''
  if(!r.totals.some(Boolean))return plural(r.others,'other change')+vague
  const warning=warningLabel(r)
  const counts=r.totals.map((n,i)=>`<span class="op o${i} ${n?'':'zero'}" title="${operationNames[i]} ${n}" aria-label="${operationNames[i]} ${n}">${['+','~','−'][i]}${n}</span>`).join('')
  const others=r.others?`<span>${plural(r.others,'other change')}${vague}</span>`:''
  return `<div class="numbers">${counts}${others}${warning?`<span class="risk">${ico('triangle-alert',15)}${warning}</span>`:''}</div>`
}
function historyStrip(r){
  return `<div class="strip" role="group" aria-label="Checks, oldest to newest">${checks.get(r.i).slice(0,4).reverse().map(t=>{
    const label=`${t===r?'Latest drift check':t.running?'Check in progress':t.execution==='Skipped'?'Skipped check':'Historical check'} · ${runDate(t)} · ${findingLabel(t)?t.finding+' · ':''}${t.execution}`
    return `<a href="${url(t.short)}" data-check="${t.short}" ${t===r?'aria-current="true"':''} class="${direction[t.finding]}" title="${label}" aria-label="${label}">${ico(t.running?'loader-circle':t.finding==='Clean'?'check':t.finding==='Drifted'?'triangle-alert':'circle-question-mark',14)}</a>`
  }).join('')}</div>`
}
function runLink(r,label){
  const outcome=r.verifiedStack?esc(r.verifiedStack)+' · '+r.overall:esc(r.outcome||r.execution)+(r.preview&&r.overall?' · '+r.overall:'')
  return `<a class="open" href="${url(r.short)}" data-id="${r.short}" aria-label="${historicalCheck(r)?'Historical check':r.verb} · ${esc(r.target)} · ${findingLabel(r)?findingLabel(r)+" · ":""}${outcome}${r.pr?' · PR '+r.pr:''}">${esc(label)}</a>`
}
function row(r){
  const drift=isDrift()
  const anchor=label=>runLink(r,label)
  const target=`<td class="target"><strong>${drift?anchor(r.target):esc(r.target)}</strong><small>${esc(r.repo)}</small></td>`
  const run=`<td class="run"><div>${rowIcon(r)}<div>${anchor(r.verb)}<small class="mono">${esc(r.id.slice(0,8))}</small></div></div></td>`
  const exec=`<td class="exec">${executionStatus(r)}</td>`
  return `<tr data-key="${r.short}">
    ${drift?target+`<td class="out">${status(r.finding)}</td>`+exec+`<td class="trend">${historyStrip(r)}</td>`:run+target+`<td class="out">${result(r)}</td>`+exec}
    <td class="source"><div>${sourceLink(r)}<span class="truncate">${esc(r.actor||'')}${r.confirmed&&r.requester?' confirmed, '+esc(r.requester)+' requested':''}</span></div>${commit(r)}</td>
    <td class="time" title="${runDate(r)}">${ago(r.time)}</td>
    <td class="go">${ico('chevron-right',17)}</td></tr>`
}
