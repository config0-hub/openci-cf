'use strict'
const product='cf',products={cf:'CloudFormation'}
const operationNames=['Add','Modify','Remove']
const plural=(n,noun)=>n+' '+noun+(n===1?'':'s')
// Native effect of one change. A missing Replacement falls back to the policy.
const effect=c=>c.Action==='Remove'?'removal':c.Action!=='Modify'?'':
  c.Replacement==='True'||(!Object.hasOwn(c,'Replacement')&&c.PolicyAction?.startsWith('ReplaceAnd'))?'replacement':
  c.Replacement==='Conditional'?'conditional replacement':''
const effects=['removal','replacement','conditional replacement']
// The pull request comments count the same kinds in the same order and words.
const kinds=[...effects,'update','addition','other change']
const kind=c=>effect(c)||{Add:'addition',Modify:'update'}[c.Action]||'other change'
// CloudFormation leaves the effect of these open, for example Dynamic.
const unclear=r=>r.changes?.filter(c=>!['Add','Modify','Remove','Import'].includes(c.Action)).length||0
// The runner lists no resources for a stack in one of these states.
const unread=r=>!!r.resources&&['NOT_FOUND','DELETE_COMPLETE','DELETE_IN_PROGRESS','REVIEW_IN_PROGRESS'].includes(r.before?.StackStatus)
const absent=r=>unread(r)&&['NOT_FOUND','DELETE_COMPLETE'].includes(r.before.StackStatus)
// One line for a change set or inventory. Mirrors review.outline, which writes the comments.
function outline(r){
  if(unread(r))return `${absent(r)?'the stack is already absent':'stack status'} (${r.before.StackStatus}), inventory not read`
  if(r.resources)return plural(r.resources.length,'resource')+' listed'
  if(!r.changes)return ''
  const counts=kinds.map(name=>[r.changes.filter(c=>kind(c)===name).length,name]).filter(([n])=>n)
  const text=counts.map(([n,name])=>plural(n,name)).join(', ')||(r.no_change===true?'no changes':'no resource changes listed')
  return text+(unclear(r)?` (effect unknown for ${unclear(r)})`:'')+
    (nestedStacks(r)?'. Changes inside nested stacks are not shown':'')
}
const nestedStacks=r=>r.changes?.some(c=>c.ResourceType==='AWS::CloudFormation::Stack')
const healthy=['CREATE_COMPLETE','UPDATE_COMPLETE','IMPORT_COMPLETE']
const troubled=r=>r.action==='report'&&!!r.stack_status&&!healthy.includes(r.stack_status)
const skips={no_match:'No registered folder to preview',target_busy:'Target busy'}
const triggers={opened:'Automatic · PR opened',synchronize:'Automatic · new commit'}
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
  const all=data.runs.map((r,index)=>{
    const id=r.run_id,repo=local?'Local journal':r.repo_name
    const short=encodeURIComponent(id)+(r.folder_key||'')
    const target=local?r.name:r.folder||r.pipeline||(r.skipped&&r.pr_number?'PR #'+r.pr_number:id.slice(0,12))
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
    const busy=r.skipped==='target_busy'&&!r.reconciliation
    const execution=r.reconciliation?'Unresolved'
      : busy?'Skipped'
      : local&&state==='submitted'?'Submitted'
      : Object.hasOwn(executionNames,state)?executionNames[state]:'Unknown'
    // Poll can verify a change before the controller saves the terminal run.
    const posted=r.request_only===false&&['apply','destroy'].includes(r.action)
    // A confirmation that was refused or is still being checked is not a confirmed change.
    const attempt=posted&&['pending','refused','unverified'].includes(r.confirmation)
    const confirmed=posted&&!attempt
    const outcome=r.reconciliation||busy||execution!=='Failed'?'':
      attempt?(r.confirmation==='refused'?'Confirmation refused':'Not started'):
      r.ended_status?'Failed · '+r.ended_status:r.not_started?'Not started':''
    const verifiedStack=confirmed&&runFailed&&r.folder_status==='succeeded'&&!r.reconciliation?r.stack_status:''
    const overall=verifiedStack||(perFolder&&runFailed&&!busy&&execution!=='Failed')?'Overall run failed.'
      : completedPreview&&executionNames[r.status]==='In progress'?'Overall run in progress.':''
    // Before any folder starts and after all succeed, triage by the run alone.
    const blocked=!busy&&preview&&r.folder_key&&runFailed&&!started.has(id)
    const triage=blocked||(completedPreview&&!incomplete.has(id))?executionNames[r.status]:execution
    const failed=triage==='Failed',running=triage==='In progress'
    const totals=operationNames.map(name=>r.changes?.filter(c=>c.Action===name).length||0)
    const others=(r.changes?.length||0)-totals.reduce((a,b)=>a+b,0)
    const risks=effects.map(name=>[name,r.changes?.filter(c=>effect(c)===name).length||0]).filter(([,n])=>n)
    const risk=preview&&!!(r.resources||risks.length)
    const attention=risk||troubled(r)||(preview&&unclear(r)>0)||failed||['Unresolved','Unknown','Skipped'].includes(execution)
    const pr=Number.isSafeInteger(r.pr_number)&&r.pr_number>0?r.pr_number:null
    const verb=(Object.hasOwn(actions,r.action)?actions[r.action]:'Run')+(r.request_only?' request':attempt?' confirmation':'')
    const row={...r,confirmed,attempt,outcome,index,id,repo,short,target,i,drift,finding,execution,failed,running,totals,others,risks,risk,
      preview,attention,overall,verifiedStack,pr,verb,sha:r.commit_hash,time:r.created_at*1000}
    if(!targets.has(i))targets.set(i,[])
    targets.get(i).push(row)
    if(drift&&r.folder){
      if(!checks.has(i))checks.set(i,[])
      checks.get(i).push(row)
    }
    return row
  })
  // Only the current finding of a target needs attention. A lock that needs recovery always does.
  for(const list of checks.values())for(const r of list){
    r.attention=r.execution==='Unresolved'||(r===list[0]&&r.execution==='Skipped')||
      (r===currentCheck(list)&&!r.running&&(r.failed||r.finding!=='Clean'))
  }
  // An earlier preview no longer matters once the target has a newer run.
  for(const [newest] of targets.values())if(newest.unmerged)newest.attention=true
  return all
}
// A check in progress or skipped has no finding, so the last settled one stays current.
const currentCheck=list=>list?.find(r=>!r.running&&r.execution!=='Skipped')||list?.[0]
function detailFor(rows,id){
  if(!id)return
  const exact=rows.find(r=>r.short===id)
  if(exact)return exact
  // An accepted pipeline has a run link before Prepare creates folder links.
  const folders=rows.filter(r=>r.id===id&&r.folder_key)
  if(!folders.length)return
  const {repo,pipeline,verb,pr,sha,time,status,drift,execution}=folders[0]
  return {id,repo,pipeline,verb,pr,sha,time,status,drift,folders,target:pipeline||'All folders',
    execution:execution==='Skipped'?execution:executionNames[status]||'Unknown'}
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
