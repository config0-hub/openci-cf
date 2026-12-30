'use strict'
const product='cf',products={cf:'CloudFormation'}
const operationNames=['Add','Modify','Remove']
let snapshot,local
const targets=new Map(),checks=new Map()
const formatDay=t=>new Date(t).toLocaleDateString('en-US',{year:'numeric',month:'short',day:'numeric',timeZone:'UTC'})
const clock=t=>new Date(t).toISOString().slice(11,19)
const ago=t=>{
  const m=Math.round((snapshot-t)/60000)
  return m<0||m>=1440?formatDay(t):m===0?'Just now':m<60?m+' min ago':Math.floor(m/60)+' hr ago'
}
const executionNames={
  accepted:'In progress',running:'In progress',preparing:'In progress',submitting:'In progress',
  planning:'In progress',executing:'In progress',submitted:'In progress',
  failed:'Failed',infrastructure_error:'Failed',succeeded:'Completed',
  abandoned:'Abandoned',superseded:'Superseded',planned:'Planned',ready:'Ready'
}
const actions={plan:'Plan',plan_destroy:'Destroy plan',apply:'Apply',destroy:'Destroy',report:'Report',drift:'Drift'}
function records(data){
  snapshot=data.at*1000
  local=data.source==='SQLite'
  targets.clear()
  checks.clear()
  // Check the whole preview before filtering by target or paging the results.
  const incomplete=new Set(),started=new Set()
  for(const r of data.runs)if(r.folder_key){
    if(r.folder_status)started.add(r.run_id)
    if(r.folder_status!=='succeeded')incomplete.add(r.run_id)
  }
  return data.runs.map((r,index)=>{
    const id=r.run_id,repo=local?'Local journal':r.repo_name
    const short=encodeURIComponent(id)+(r.folder_key||'')
    const target=local?r.name:r.folder||r.pipeline||id.slice(0,12)
    const i=JSON.stringify(local?[r.account,r.region,r.name]:[repo,r.folder||id])
    const drift=r.action==='drift'
    const finding=drift?(r.drift_detected===true?'Drifted':r.drift_detected===false?'Clean':'Unknown'):''
    const runFailed=executionNames[r.status]==='Failed'
    const terminal=runFailed||r.status==='succeeded'
    const preview=['plan','plan_destroy'].includes(r.action)
    const completedPreview=preview&&r.folder_status==='succeeded'
    const perFolder=drift||r.action==='report'||(preview&&r.folder_key)||completedPreview
    const state=perFolder&&r.folder
      ? r.folder_status??(terminal?undefined:r.status)
      : executionNames[r.folder_status]==='Failed'?r.folder_status:r.status
    const execution=r.reconciliation?'Unresolved'
      : local&&state==='submitted'?'Submitted'
      : Object.hasOwn(executionNames,state)?executionNames[state]:'Unknown'
    // Poll can verify a change before the controller saves the terminal run.
    const confirmed=r.request_only===false&&['apply','destroy'].includes(r.action)
    const verifiedStack=confirmed&&runFailed&&r.folder_status==='succeeded'&&!r.reconciliation?r.stack_status:''
    const overall=verifiedStack||(perFolder&&runFailed&&execution!=='Failed')?'Overall run failed.'
      : completedPreview&&executionNames[r.status]==='In progress'?'Overall run in progress.':''
    // Before any folder starts and after all succeed, triage by the run alone.
    const blocked=preview&&r.folder_key&&runFailed&&!started.has(id)
    const triage=blocked||(completedPreview&&!incomplete.has(id))?executionNames[r.status]:execution
    const failed=triage==='Failed',running=triage==='In progress'
    const totals=operationNames.map(name=>r.changes?.filter(c=>c.Action===name).length||0)
    const risk=preview&&!!(r.resources||totals[2]||
      r.changes?.some(c=>['True','Conditional'].includes(c.Replacement)||
        (!Object.hasOwn(c,'Replacement')&&c.PolicyAction?.startsWith('ReplaceAnd'))))
    const attention=risk||failed||execution==='Unresolved'||execution==='Unknown'||(drift&&finding!=='Clean')
    const pr=Number.isSafeInteger(r.pr_number)&&r.pr_number>0?r.pr_number:null
    const verb=(Object.hasOwn(actions,r.action)?actions[r.action]:'Run')+(r.request_only?' request':'')
    const row={...r,index,id,repo,short,target,i,drift,finding,execution,failed,running,totals,risk,
      preview,attention,overall,verifiedStack,pr,verb,sha:r.commit_hash,time:r.created_at*1000}
    if(!targets.has(i))targets.set(i,[])
    targets.get(i).push(row)
    if(drift&&r.folder){
      if(!checks.has(i))checks.set(i,[])
      checks.get(i).push(row)
    }
    return row
  })
}
function detailFor(rows,id){
  if(!id)return
  const exact=rows.find(r=>r.short===id)
  if(exact)return exact
  // An accepted pipeline has a run link before Prepare creates folder links.
  const folders=rows.filter(r=>r.id===id&&r.folder_key)
  if(!folders.length)return
  const {repo,pipeline,verb,pr,sha,time,status,drift}=folders[0]
  return {id,repo,pipeline,verb,pr,sha,time,status,drift,folders,target:pipeline||'All folders',
    execution:executionNames[status]||'Unknown'}
}
function sourceLink(r){
  if(r.pr&&/^[a-zA-Z0-9_-][a-zA-Z0-9_.-]*\/[a-zA-Z0-9_.-]+$/.test(r.repo)&&!['.','..'].includes(r.repo.split('/')[1])){
    return `<a class="link" href="https://github.com/${r.repo}/pull/${r.pr}" target="_blank" rel="noopener noreferrer">${ico('git-pull-request',14)}#${r.pr}</a>`
  }
  return `<span>${esc(local?r.operation:r.ingress_source||'')}</span>`
}
function commit(r){
  return r.sha?`<small title="${esc(r.sha)}">${ico('git-commit-horizontal',14)}<span class="mono">${esc(r.sha.slice(0,7))}</span></small>`:''
}
