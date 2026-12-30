// Run with node --test tests/console.test.cjs. Use the shipped browser scripts.
const test=require('node:test')
const assert=require('node:assert/strict')
const fs=require('node:fs')
const vm=require('node:vm')
const context=vm.createContext({})
for(const file of ['data','components','detail']){
  vm.runInContext(fs.readFileSync(__dirname+'/../src/openci_cf/console_assets/'+file+'.js','utf8'),context)
}
const run={run_id:'abc',repo_name:'org/repo',pipeline:'demo',action:'plan',status:'succeeded',created_at:1}
const rows=(...items)=>context.records({source:'DynamoDB',at:2,runs:items.map(item=>({...run,...item}))})

test('policy implies replacement only when Replacement is absent',()=>{
  const change={Action:'Modify',PolicyAction:'ReplaceAndDelete'}
  const [risk,explicit]=rows({changes:[change]},{changes:[{...change,Replacement:'False'}]})
  assert.ok(risk.risk&&risk.attention)
  assert.match(context.result(risk),/Replacement risk/)
  assert.equal(explicit.risk,false)
})

test('unresolved dispatch stays distinct from a rejected job',()=>{
  const error={action:'apply',status:'infrastructure_error',folder_status:'infrastructure_error'}
  const [pending,rejected]=rows({...error,reconciliation:'Do not resubmit.'},error)
  assert.ok(pending.attention&&!pending.failed)
  assert.equal(pending.execution,'Unresolved')
  assert.match(context.evidence(pending),/Do not resubmit/)
  assert.match(context.nextStep(pending),/Do not resubmit/)
  assert.doesNotMatch(context.evidence(pending)+context.nextStep(pending),/--db/)
  assert.equal(rejected.execution,'Failed')
})

test('a failed drift run preserves completed, failed and missing folder outcomes',()=>{
  const drift={action:'drift',status:'failed'}
  const [clean,failed,missing]=rows(
    {...drift,folder:'a',folder_status:'succeeded',drift_detected:false},
    {...drift,folder:'b',folder_status:'failed'},
    {...drift,folder:'c'})
  assert.equal(clean.execution,'Completed')
  assert.equal(clean.finding,'Clean')
  assert.equal(clean.failed,false)
  assert.equal(clean.overall,'Overall run failed.')
  assert.equal(failed.execution,'Failed')
  assert.equal(failed.finding,'Unknown')
  assert.equal(missing.execution,'Unknown')
  assert.equal(missing.finding,'Unknown')
})

test('an accepted pipeline link opens all prepared folders without picking one',()=>{
  const [accepted]=rows({status:'accepted'})
  const prepared=rows({folder:'a',folder_key:'.1',account:'111'},{folder:'b',folder_key:'.2'})
  const overview=context.detailFor(prepared,accepted.short)
  assert.equal(overview.target,'demo')
  assert.equal(overview.folder,undefined)
  assert.equal(overview.account,undefined)
  assert.deepEqual(Array.from(overview.folders,r=>r.short),['abc.1','abc.2'])
  assert.equal(context.detailFor(prepared,'abc.2'),prepared[1])
})

test('local execution needs attention only after an uncertain error',()=>{
  const active={...run,status:'executing',operation:'CREATE',changes:[{Action:'Add'}]}
  const [busy,pending]=context.records({source:'SQLite',at:2,runs:[
    active,{...active,reconciliation:'Do not resubmit. Reconcile stack events and status before using openci-cf abandon abc.'}
  ]})
  assert.ok(busy.running&&!busy.attention)
  assert.equal(pending.execution,'Unresolved')
  assert.ok(pending.attention&&!pending.running)
  assert.match(context.result(pending),/Do not resubmit/)
  for(const text of [context.evidence(pending),context.nextStep(pending)]){
    assert.match(text,/Do not resubmit.*Reconcile stack events.*openci-cf abandon abc.*same journal.*--db PATH.*before.*abandon/s)
  }
})

test('local engine acknowledgement cannot distinguish pending from uncertain collection',()=>{
  const submitted={status:'submitted',created_at:1}
  const runs=[
    {...submitted,run_id:'apply-id',action:'plan',operation:'CREATE',changes:[{Action:'Add'}]},
    {...submitted,run_id:'destroy-id',action:'plan_destroy',operation:'DELETE',resources:[]}
  ]
  for(const r of context.records({source:'SQLite',at:2,runs})){
    assert.equal(r.execution,'Submitted')
    assert.ok(!r.failed&&!r.running)
    assert.match(context.result(r),/Awaiting verified result/)
    const detail=context.evidence(r)
    assert.ok(detail.includes('openci-cf collect '+r.id))
    assert.match(detail,/same journal.*--db PATH.*before.*collect/s)
    assert.match(detail,/Do not resubmit or clear locks/)
    assert.match(detail,/operator.*stack events and status/)
  }
  assert.equal(rows(submitted)[0].execution,'In progress')
})

test('a prepared job can fail without being submitted',()=>{
  const [r]=rows({status:'infrastructure_error',submitted_at:2})
  assert.match(context.timeline(r),/Folder preparation started.*00:00:02 UTC/)
  assert.doesNotMatch(context.timeline(r),/submitted/i)
  assert.doesNotMatch(context.evidence(r),/--db/)
})

test('Failed includes a blocked preview without inventing folder results',()=>{
  for(const action of ['plan','plan_destroy']){
    const a={action,status:'failed',folder:'a',folder_key:'.1'}
    const b={...a,folder:'b',folder_key:'.2'}
    for(const r of rows(a,b)){
      assert.equal(r.execution,'Unknown')
      assert.ok(r.failed&&r.attention&&!r.running)
      assert.match(context.evidence(r),/Overall run failed.*cannot authorize/s)
    }
    const [missing,failed]=rows(a,{...b,folder_status:'failed'})
    assert.deepEqual([missing,failed].filter(r=>r.failed),[failed])
  }
})

test('mixed previews keep folder results and evidence without authorizing a change',()=>{
  for(const action of ['plan','plan_destroy']){
    const preview={action,status:'infrastructure_error'}
    const evidence=action==='plan'?{changes:[{Action:'Add'}]}:{resources:[{LogicalResourceId:'Demo'}]}
    const [good,bad]=rows(
      {...preview,folder:'a',folder_key:'.1',folder_status:'succeeded',...evidence},
      {...preview,folder:'b',folder_key:'.2',folder_status:'infrastructure_error'})
    assert.equal(good.execution,'Completed')
    assert.equal(bad.execution,'Failed')
    assert.deepEqual([good,bad].filter(r=>r.failed),[bad])
    assert.equal(context.detailFor([good,bad],'abc').execution,'Failed')
    assert.match(context.result(good),action==='plan'?/\+1.*Overall run failed/s:/1 listed.*Overall run failed/s)
    assert.match(context.evidence(good),/cannot authorize/)
    assert.match(context.evidence(good),action==='plan'?/change set/:/Inventory/)
    assert.match(context.nextStep(good),/Overall run failed/)
  }
})

test('completed folders keep the overall preview visible until the run succeeds',()=>{
  context.view='runs'
  for(const action of ['plan','plan_destroy']){
    const evidence=action==='plan'?{changes:[{Action:'Add'}]}:{resources:[{LogicalResourceId:'Demo'}]}
    const a={action,folder:'a',folder_key:'.1',folder_status:'succeeded',...evidence}
    const b={...a,folder:'b',folder_key:'.2'}
    const [first,waiting]=rows({...a,status:'running'},{...b,status:'running',folder_status:'running'})
    assert.ok(!first.running&&waiting.running)
    assert.match(context.nextStep(first),/Completed.*Overall run in progress/s)
    for(const status of ['running','failed','infrastructure_error','succeeded']){
      const pending=status==='running',failed=status==='failed'||status==='infrastructure_error'
      for(const row of rows({...a,status},{...b,status})){
        assert.equal(row.execution,'Completed')
        assert.equal(row.running,pending)
        assert.equal(row.failed,failed)
        assert.equal(row.attention,failed||action==='plan_destroy')
        assert.match(context.result(row),action==='plan'?/\+1/:/1 listed/)
        if(status!=='succeeded')assert.match(context.evidence(row),/Folder · Completed.*cannot authorize/s)
        for(const text of [context.result(row),context.targetHistory(row),context.nextStep(row)]){
          if(status==='succeeded')assert.doesNotMatch(text,/Overall run/)
          else assert.match(text,pending?/Overall run in progress/:/Overall run failed/)
        }
      }
    }
  }
})

test('a failed confirmation keeps the verified stack outcome separate from the run',()=>{
  Object.assign(context,{view:'runs',isDrift:()=>false})
  for(const [action,stack_status] of [['apply','UPDATE_COMPLETE'],['destroy','DELETE_COMPLETE']]){
    const confirmed={action,request_only:false,folder:'a',status:'infrastructure_error',
      folder_status:'succeeded',stack_status,...(action==='destroy'?{resources:[]}:{changes:[{Action:'Add'}]})}
    const [r]=rows(confirmed)
    assert.ok(r.failed&&r.attention&&!r.running)
    assert.equal(context.result(r).replace(/<[^>]+>/g,''),stack_status)
    assert.match(context.row(r),/class="exec".*Run failed/)
    for(const text of [context.evidence(r),context.nextStep(r),context.targetHistory(r)]){
      assert.ok(text.includes(stack_status))
      assert.match(text,/run failed/i)
    }
    assert.match(context.nextStep(r),/No checkpoint credit/)
    if(action==='destroy')assert.match(context.evidence(r),/inventory cannot predict/)
    for(const other of rows({...confirmed,request_only:true},{...confirmed,folder_status:undefined},
      {...confirmed,stack_status:undefined},{...confirmed,reconciliation:'Do not resubmit.'})){
      assert.doesNotMatch(context.result(other)+context.nextStep(other),/DELETE_COMPLETE|UPDATE_COMPLETE/)
    }
  }
})

test('partial report distinguishes stack evidence, folder outcomes and overall failure',()=>{
  const report={action:'report',status:'failed'}
  const [good,failed,missing]=rows(
    {...report,folder:'a',folder_key:'.1',folder_status:'succeeded',stack_status:'CREATE_COMPLETE'},
    {...report,folder:'b',folder_key:'.2',folder_status:'failed'},
    {...report,folder:'c',folder_key:'.3'})
  assert.equal(good.execution,'Completed')
  assert.match(context.result(good),/CREATE_COMPLETE.*Overall run failed/)
  assert.match(context.evidence(good),/Report · Completed/)
  assert.equal(good.overall,'Overall run failed.')
  assert.equal(failed.execution,'Failed')
  assert.equal(missing.execution,'Unknown')
  assert.equal(context.detailFor([good,failed,missing],'abc').execution,'Failed')
})

test('search finds the unresolved apply by the Stack ARN displayed in detail',()=>{
  const arn='arn:aws:cloudformation:us-east-1:123456789012:stack/example/abc-123'
  const [plan,apply]=rows(
    {stack_id:arn},
    {run_id:'def',action:'apply',status:'infrastructure_error',arn,reconciliation:'Do not resubmit.'})
  Object.assign(context,{rows:[plan,apply],state:{query:arn},isDrift:()=>false})
  const matches=context.scopeRows()
  assert.deepEqual(matches,[plan,apply])
  assert.deepEqual(matches.filter(r=>r.attention),[apply])
})

test('refresh keeps the execution filter selectable after the last active run finishes',()=>{
  Object.assign(context,{rows:rows({status:'running'}),state:{query:'',execution:'In progress'},isDrift:()=>false})
  assert.equal(context.scopeRows().length,1)
  context.rows=rows({status:'succeeded'})
  assert.equal(context.scopeRows().length,0)
  const options=vm.runInContext("select('execution','Execution',values('execution'))",context)
  assert.match(options,/<option selected>In progress<\/option>/)
  context.state.execution=''
  assert.equal(context.scopeRows().length,1)
})

test('one Help control serves the hosted guide and local journal',()=>{
  const mast={},dialog={showModal(){}},details={open:true}
  let revealed=0
  const theme={setAttribute(){}}
  const document={
    documentElement:{dataset:{}},
    querySelector:selector=>({'#mast':mast,'[data-act=theme]':theme,'dialog details':details,
      'dialog summary':{scrollIntoView(){revealed++}}})[selector]
  }
  Object.assign(context,{document,dialog,view:'runs',current:null,isDrift:()=>false})
  for(const source of ['DynamoDB','SQLite']){
    context.rows=context.records({source,at:2,runs:[run]})
    context.mast()
    assert.equal(mast.innerHTML.match(/data-act="help"/g)?.length,1)
    assert.match(mast.innerHTML,/aria-label="Help".*#i-book-open/)
    assert.doesNotMatch(mast.innerHTML,/Activity|PR guide|Keyboard shortcuts|<h2>/)
    assert.match(mast.innerHTML,/Runs<span class="nav-count">1/)
    assert.equal(mast.innerHTML.includes('Drift'),source==='DynamoDB')
    context.openHelp()
    assert.match(dialog.innerHTML,/Keyboard shortcuts.*<kbd>\?<\/kbd>/s)
    if(source==='DynamoDB'){
      assert.match(dialog.innerHTML,/GitHub PR guide.*<details><summary>Keyboard shortcuts/s)
      assert.match(dialog.innerHTML,/one command per comment/i)
      for(const command of ['plan','report','drift'])assert.ok(dialog.innerHTML.includes('cf '+command+' FOLDER'))
      assert.match(dialog.innerHTML,/create a change set.*approval.*separate confirmation/s)
      assert.doesNotMatch(dialog.innerHTML,/confirm TOKEN|--db/)
      details.ontoggle({target:details})
      assert.equal(revealed,1)
      context.openHelp(true)
      assert.match(dialog.innerHTML,/<details open>/)
    }else{
      assert.doesNotMatch(dialog.innerHTML,/GitHub|<details|cf plan|drift/i)
    }
  }
})

test('a delayed refresh preserves Help, search selection and the selected detail pane',async()=>{
  const dialog={open:false,close(){this.open=false}}
  const scroll={clientHeight:420,scrollTop:100}
  const content={setAttribute(){},removeAttribute(){},focus(){}}
  const button={isConnected:true,focus(){document.activeElement=this}}
  const search={id:'search',focus(){document.activeElement=this},setSelectionRange(...args){this.range=args}}
  const document={documentElement:{dataset:{}},scrollingElement:scroll,fonts:{ready:Promise.resolve()},
    addEventListener(){},body:{},querySelector:s=>elements[s]}
  document.activeElement=document.body
  const elements={dialog,'#content':content,'#search':search,'[data-act=refresh]':button,
    '#mast':{getBoundingClientRect:()=>({bottom:49})}}
  let pane
  const app=vm.createContext({document,window:document,history:{},location:{hash:'#/cf/runs'},
    $:document.querySelector,revealActive(){},disconnectMap(){},mast(){document.activeElement=document.body},
    list(){},detail(r,key){pane=key},setTimeout(){},clearTimeout(){},
    fetch:async()=>({ok:true,json:async()=>({source:'DynamoDB',at:2,runs:[run]})})})
  elements['#toast']={}
  for(const file of ['data','app']){
    await vm.runInContext(fs.readFileSync(__dirname+'/../src/openci_cf/console_assets/'+file+'.js','utf8'),app)
  }
  let pending=app.refresh()
  dialog.open=true
  await pending
  assert.ok(dialog.open)
  dialog.close()
  pending=app.refresh()
  document.activeElement={id:'search',selectionStart:1,selectionEnd:4,selectionDirection:'backward'}
  await pending
  assert.equal(document.activeElement,search)
  assert.deepEqual(search.range,[1,4,'backward'])
  app.location.hash='#/cf/runs/abc'
  dialog.open=true
  app.route()
  assert.ok(!dialog.open)
  const history={dataset:{pane:'history'},focus(){document.activeElement=this}}
  pending=app.refresh()
  elements['[data-pane][aria-pressed=true]']=history
  document.activeElement=history
  await pending
  assert.equal(pane,'history')
  assert.equal(document.activeElement,history)

  // Escape can return to a card taller than the space below the pinned header.
  const link={getBoundingClientRect:()=>({top:25,bottom:43}),
    closest:()=>({getBoundingClientRect:()=>({top:5,bottom:412,height:407})})}
  scroll.scrollTop=100
  app.revealRow(link)
  assert.ok(25+100-scroll.scrollTop>49)
})
