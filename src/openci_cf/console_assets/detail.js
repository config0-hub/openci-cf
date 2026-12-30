const fact=(name,value)=>value?`<div><dt>${name}</dt><dd>${value}</dd></div>`:''
const coded=(name,value)=>value?fact(name,`<code>${esc(value)}</code>${copy(value,name)}`):''
const pair=(r,showOverall=r.preview)=>r.verifiedStack
  ? `<span>Stack · ${esc(r.verifiedStack)}</span>`+overallStatus(r)
  : (findingLabel(r)?finding(r):'')+status(r.execution)+(showOverall?overallStatus(r):'')
function newerLinks(r){
  const newer=[...new Set([latestDrift(r),latestRun(r)])].filter(t=>t&&t.index<r.index)
  if(!newer.length)return ''
  return `<div class="newer">${newer.map(t=>`<a class="newer-link" data-latest="${t.drift?'drift':'run'}" href="${url(t.short)}">
    <strong>${t.drift?'Latest drift check':'Latest run · '+t.verb}</strong>
    <span class="newer-pr">${t.pr?'PR #'+t.pr:''}</span>
    <span class="outcomes">${pair(t)}</span>
    <time>${runDate(t)}</time>
    <span class="jump">View ${t.drift?'check':'run'} ${ico('arrow-right',15)}</span>
  </a>`).join('')}</div>`
}
function detail(r,pane='evidence'){
  const past=historicalCheck(r)
  const title=r.drift?'Drift check':r.verb
  $('#content').innerHTML=`<article class="frame detail">
   <div class="crumb"><a class="link" href="${url()}" id="back">${ico('arrow-left',16)}Back to ${isDrift()?'Drift':'Runs'}</a><span class="runid">Run ID <code title="${esc(r.id)}">${esc(r.id.slice(0,8)+'…'+r.id.slice(-6))}</code>${copy(r.id,'run ID')}</span></div>
   <div class="detailtitle">
    ${rowIcon(r)}<h1>${title}<span class="divide">/</span>${esc(r.target)}</h1>
    <div class="verdict${past?' past-result':''}">${past?'<span class="selection-age">Historical check</span>':''}${pair(r,true)}
    </div>
    <div class="runwhen">${ico('clock-3')}${runDate(r)}</div>
   </div>
   ${r.folders?'':newerLinks(r)}
   <dl class="facts panel">
    ${fact(local?'Source':'Repository',esc(r.repo))}
    ${r.pr?fact('Pull request',sourceLink(r)):''}
    ${r.sha?fact('Commit',`<code title="${esc(r.sha)}">${esc(r.sha.slice(0,8))}</code>${copy(r.sha,'commit SHA')}`):''}
    ${r.account?fact('AWS account',esc(r.account)):''}
    ${r.region?fact('Region',esc(r.region)):''}
   </dl>
   ${r.folders?folderLinks(r):`<div class="detailgrid">
    <section class="panel review"><div class="panes" role="group" aria-label="Run information">
      <button data-pane="evidence">${r.drift?'Drift evidence':r.changes?'Change set':r.resources?'Inventory':'Evidence'}</button>
      <button data-pane="record">Run details</button>
      <button data-pane="history">Target history</button>
    </div><div id="pane"></div></section>
    <aside><section class="panel timeline"><div class="sectionhead"><h2>Timeline</h2></div>${timeline(r)}</section>
      ${nextStep(r)}</aside>
   </div>`}
  </article>`
  if(!r.folders)showPane(pane)
}
function folderLinks(r){
  return `<section class="panel review folders"><div class="sectionhead"><h2>Choose a folder</h2></div>
    ${r.folders.map(t=>`<a class="newer-link" href="${url(t.short)}">
      <strong>${esc(t.folder)}</strong><span class="outcomes">${pair(t)}</span>
      <span class="jump">View folder ${ico('arrow-right',15)}</span>
    </a>`).join('')}</section>`
}
function showPane(key){
  document.querySelectorAll('[data-pane]').forEach(b=>b.setAttribute('aria-pressed',b.dataset.pane===key))
  $('#pane').innerHTML=({evidence,record,history:targetHistory})[key](current)
}
function timeline(r){
  return `<ol>${[['Run created',r.created_at],['Folder preparation started',r.submitted_at],['Run updated',r.updated_at]]
    .filter(([,time])=>time).map(([label,time])=>`<li><span class="sig">${ico('clock-3')}</span><div>${label}<small>${formatDay(time*1000)}</small></div><time>${clock(time*1000)} UTC</time></li>`).join('')}</ol>`
}
const journalReminder=(verb,format=String)=>`Use the same journal. If you specified ${format('--db PATH')}, put it before ${format(verb)}.`
const commandWord=word=>`<code>${word}</code>`
const checkpointNote=r=>r.verifiedStack&&r.pipeline?'No checkpoint credit.':''
function nextStep(r){
  const execution=r.verifiedStack?'Stack · '+r.verifiedStack:r.preview&&r.overall?'Folder · '+r.execution:r.execution
  const reminder=local&&r.reconciliation?journalReminder('abandon'):''
  const summary=[r.repo,r.verb+' · '+r.target,runDate(r),execution,r.finding,r.overall,checkpointNote(r),r.reconciliation,reminder,warningLabel(r),r.sha,r.id].filter(Boolean).join('\n')
  return `<section class="panel next"><h2>${r.pr?'Review on GitHub':'Read only'}</h2>
  ${r.pr?`<p>Check the target, pinned commit and required approvals on ${sourceLink(r)}. Requests and confirmations stay on GitHub.</p>`:''}
  <button class="link" data-copy="${esc(summary)}">${ico('copy',15)}Copy review summary</button></section>`
}
function record(r){
  return `<dl class="record">${coded('Run ID',r.id)}${coded('Run status',r.status)}${coded('Folder status',r.folder_status)}
  ${coded('Engine ID',r.execution_id)}${coded('Pinned commit',r.sha)}${coded('Requested by',r.actor)}${coded('Pipeline',r.pipeline)}
  ${nativeFacts(r)}${fact('Started',runDate(r))}</dl>`
}
function nativeFacts(r){
  return coded(local?'Config file':'Folder',r.folder)+coded('Stack name',r.name)+coded('Operation',r.operation)+
    coded('Stack ARN',r.stack_id||r.arn)+coded('Change set ARN',r.change_set_id)+coded('Detection ID',r.detection_id)+
    coded('Recorded status',r.stack_status)+coded('Previous status',r.before?.StackStatus)+
    coded('Stack created',r.before?.CreationTime)+coded('Previous update',r.before?.LastUpdatedTime)+
    coded('Termination protection',r.before?.EnableTerminationProtection)
}
function targetHistory(r){
  return `<div class="history"><h2>${esc(r.target)}</h2>${targets.get(r.i).map(t=>{
    const latest=t===latestDrift(r)?'Latest drift check':t===latestRun(r)?'Latest run':''
    const content=`<span class="hist-type">${rowIcon(t)}${t.verb}<code>${esc(t.id.slice(0,8))}</code></span>
      <span class="hist-flags${historicalCheck(t)?' past-result':''}">${pair(t)}</span>
      <span class="hist-pr">${t.pr?'#'+t.pr:''}</span><time title="${runDate(t)}">${ago(t.time)}</time>
      ${latest?`<small class="hist-latest">${latest}</small>`:''}`
    return t===r?`<div class="hist-row" aria-current="true">${content}<b>Viewing</b></div>`:`<a class="hist-row" href="${url(t.short)}">${content}${ico('chevron-right')}</a>`
  }).join('')}</div>`
}
function evidence(r){
  let label=(r.preview&&r.overall?'Folder':r.verb)+' · '+r.execution,explanation='',kind='neutral'
  if(r.reconciliation){
    kind='warn'
    explanation=esc(r.reconciliation)
    if(local)explanation+=' '+journalReminder('abandon',commandWord)
  }else if(r.execution==='Submitted'){
    explanation=`Awaiting verified result. Check the engine execution and run <code>openci-cf collect ${esc(r.id)}</code>.
      ${journalReminder('collect',commandWord)}
      If the result is missing, collect again with the same ID when it arrives.
      Do not resubmit or clear locks while the outcome is uncertain. Have an operator reconcile stack events and status
      for the recorded ARN and verify all work, including rollback, has stopped.`
  }else if(r.drift){
    label={Clean:'No drift detected',Unknown:'Drift unknown',Drifted:'Drift detected'}[r.finding]
    if(historicalCheck(r))label+=' on '+formatDay(r.time)
    else kind=direction[r.finding]
    explanation=r.finding==='Unknown'?'The check has no conclusive result.':'CloudFormation reports stack drift only. Property differences are unavailable.'
  }else if(r.request_only){
    explanation='An approval request does not execute a change.'
  }else if(r.resources){
    explanation='The inventory cannot predict which resources a deletion will retain.'
  }else if(r.risk){
    explanation='Check replacements, removals and deletion policies before requesting a change.'
    kind='warn'
  }else if(r.no_change===true)explanation='The preview reported no changes.'
  else if(!r.changes&&!r.stack_status)explanation='No stack result recorded.'
  if(r.preview&&r.overall&&!r.reconciliation)explanation=r.overall+' This preview cannot authorize a change. '+explanation
  if(r.verifiedStack){
    label=r.overall
    explanation=['Verified stack status · '+esc(r.verifiedStack)+'.',checkpointNote(r),explanation].filter(Boolean).join(' ')
  }
  if(r.failed)kind='bad'
  const banner=`<div class="banner ${kind}">${ico(r.failed?'circle-alert':r.risk?'triangle-alert':'info',20)}<div><h2>${label}</h2><p>${explanation}</p></div></div>`
  const items=r.changes||r.resources
  const body=items?`<div class="summary"><h2>${r.resources?'Inventory':esc(r.operation||'')+' change set'}</h2><div>${r.resources?items.length+' listed':operationNames.map((op,n)=>`<span>${op} <b class="op o${n}">${r.totals[n]}</b></span>`).join('')}</div></div>
    <div class="operations">${items.map(operation).join('')}</div>`:''
  return `<div class="evidence">${banner}${body}<dl class="nativefacts">${nativeFacts(r)}</dl></div>`
}
function operation(item){
  const index=operationNames.indexOf(item.Action)
  const details=[item.Replacement&&'Replacement '+item.Replacement,item.PolicyAction,item.Scope?.join(', '),item.ResourceStatus].filter(Boolean)
  return `<div>${item.Action?`<span class="opname o${index}">${ico(['plus','refresh-cw','minus'][index]||'info',14)}${esc(item.Action)}</span>`:''}
    <code>${esc(item.LogicalResourceId||'')}</code><code class="muted">${esc(item.ResourceType||'')}</code>
    ${details.length?`<p>${esc(details.join(' · '))}</p>`:''}</div>`
}
function openHelp(showKeys=false){
  const keys=`<dl class="record keyslist">${[['Search','/'],['Move between runs','↑ ↓'],['Open focused item','Enter'],['Return or dismiss','Esc'],['Keyboard shortcuts','?']].map(([label,key])=>fact(label,`<kbd>${key}</kbd>`)).join('')}</dl>`
  const body=local?keys:`
    <p>Post one command per comment on the open PR. Replace FOLDER with the target path.</p>
    <code class="snippet">cf plan FOLDER<br>cf report FOLDER<br>cf drift FOLDER</code>
    <p>Planning can create a change set. Review the stack, account, commit, removals and replacements.</p>
    <p>Apply and destroy each need their own current PR preview, any required approval for the latest commit, an authorized request and separate confirmation. Follow the bot’s reply on GitHub. Never paste a confirmation here.</p>
    <details${showKeys?' open':''}><summary${showKeys?' autofocus':''}>Keyboard shortcuts${ico('chevron-down')}</summary>
      ${keys}
    </details>`
  dialog.innerHTML=`<div class="sectionhead"><h2 id="dialogTitle">${local?'Keyboard shortcuts':'GitHub PR guide'}</h2>${action('close','x','Close','iconbtn')}</div><div class="help">${body}</div>`
  dialog.showModal()
  if(!local)$('dialog details').ontoggle=e=>{
    if(e.target.open)$('dialog summary').scrollIntoView()
  }
}
