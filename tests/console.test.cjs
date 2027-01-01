// Run with node --test tests/console.test.cjs. Use the shipped browser scripts.
const test=require('node:test')
const assert=require('node:assert/strict')
const fs=require('node:fs')
const vm=require('node:vm')
const context=vm.createContext({})
for(const file of ['data','components','detail']){
  vm.runInContext(fs.readFileSync(__dirname+'/../src/openci_cf/console_assets/'+file+'.js','utf8'),context)
}
const js=source=>vm.runInContext(source,context)
const run={run_id:'abc',repo_name:'org/repo',pipeline:'demo',action:'plan',status:'succeeded',created_at:1}
const rows=(...items)=>context.records({source:'DynamoDB',at:2,runs:items.map(item=>({...run,...item}))})

test('policy implies replacement only when Replacement is absent',()=>{
  const change={Action:'Modify',PolicyAction:'ReplaceAndDelete'}
  const [risk,explicit]=rows({changes:[change]},{changes:[{...change,Replacement:'False'}]})
  assert.ok(risk.risk&&risk.attention)
  assert.match(context.result(risk),/1 replacement/)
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
    assert.match(context.result(good),action==='plan'?/\+1.*Overall run failed/s:/1 resource listed.*Overall run failed/s)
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
        assert.match(context.result(row),action==='plan'?/\+1/:/1 resource listed/)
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

test('comments and console count the same plan in the same words',()=>{
  for(const {plan,outline} of require('./plan_outlines.json'))assert.equal(context.outline(rows(plan)[0]),outline)
})

test('a confirmed change shows who did it, the outcome and what was approved apart',()=>{
  Object.assign(context,{view:'runs',isDrift:()=>false})
  const plain=html=>html.replace(/<[^>]+>/g,' ').replace(/\s+/g,' ')
  const changes=[{Action:'Remove',LogicalResourceId:'Gone'},{Action:'Modify',Replacement:'Conditional',LogicalResourceId:'Db'}]
  const change={action:'apply',request_only:false,folder:'a',actor:'<b>',requester:'ann',changes,
    folder_status:'succeeded',stack_status:'UPDATE_COMPLETE',before:{StackStatus:'NOT_FOUND'}}
  const [done,destroyed,failed,running,request,plan]=rows(change,
    {...change,action:'destroy',changes:undefined,resources:[{LogicalResourceId:'X'}],before:{StackStatus:'CREATE_COMPLETE'},stack_status:'DELETE_COMPLETE'},
    {...change,status:'failed',folder_status:'failed',stack_status:undefined},
    {...change,status:'running',folder_status:'running',stack_status:undefined},
    {...change,request_only:true},{...change,action:'plan'})
  const matches=js('filters').runs.find(([key])=>key==='changes')[2]
  assert.deepEqual([done,destroyed,failed,running,request,plan].map(matches),[true,true,true,true,false,false])
  assert.match(plain(context.result(done)),/UPDATE_COMPLETE Approved · 1 removal, 1 conditional replacement/)
  assert.match(plain(context.evidence(done)),/CloudFormation reported UPDATE_COMPLETE\. The approved change set listed 1 removal, 1 conditional replacement\. The result does not say which conditional replacements happened/)
  assert.match(plain(context.evidence(done)),/Approved change set.*No stack before the preview/)
  assert.match(plain(context.result(destroyed)),/DELETE_COMPLETE Approved · 1 resource listed/)
  assert.match(js('people')(done),/Requested by.*ann.*Confirmed by.*&lt;b&gt;/)
  assert.match(context.row(done),/&lt;b&gt; confirmed, ann requested/)
  // An approved list must never read as a result.
  assert.match(context.evidence(failed),/No completed result is recorded\. The approved change set/)
  assert.match(context.evidence(running),/no verified result yet\. The approved change set/)
  for(const r of [failed,running])assert.doesNotMatch(context.evidence(r),/CloudFormation reported/)
})

test('a failed change says whether it ended, never started or has no recorded status',()=>{
  Object.assign(context,{view:'runs',isDrift:()=>false})
  const plain=html=>html.replace(/<wbr>/g,'').replace(/<[^>]+>/g,' ').replace(/\s+/g,' ')
  const change={action:'apply',request_only:false,folder:'a',actor:'bob',requester:'ann',status:'failed',folder_status:'failed'}
  const [ended,idle,unknown,uncertain]=rows(
    {...change,ended_status:'UPDATE_ROLLBACK_COMPLETE',changes:[{Action:'Add'}]},{...change,not_started:true},change,
    {...change,status:'infrastructure_error',folder_status:'infrastructure_error',reconciliation:'Do not resubmit.'})
  assert.match(plain(context.result(ended)),/Failed · UPDATE_ROLLBACK_COMPLETE/)
  assert.match(plain(context.evidence(ended)),/Apply · Failed · UPDATE_ROLLBACK_COMPLETE.*The change failed\. CloudFormation reported UPDATE_ROLLBACK_COMPLETE\. The approved change set/)
  assert.match(plain(context.result(idle)),/Not started/)
  assert.match(plain(context.evidence(idle)),/Apply · Not started.*did not start\. No job was sent/)
  assert.match(plain(context.evidence(unknown)),/Apply · Failed No completed result is recorded/)
  for(const r of [unknown,uncertain])assert.doesNotMatch(context.evidence(r),/CloudFormation reported|did not start/)
  assert.match(context.result(uncertain),/Do not resubmit/)
  for(const r of [ended,idle])assert.ok(context.nextStep(r).includes(r.outcome)&&context.row(r).includes(r.outcome))
  // The heading, the links and the history say the same as the result.
  const headings=[ended,idle,unknown,uncertain].map(r=>plain(js('pair')(r)).trim())
  assert.deepEqual(headings,['Failed · UPDATE_ROLLBACK_COMPLETE','Not started','Failed','Unresolved'])
  for(const heading of headings)assert.ok(plain(context.targetHistory(ended)).includes(heading))
  const matches=js('filters').runs.find(([key])=>key==='changes')[2]
  assert.ok([ended,idle,unknown,uncertain].every(matches)&&ended.failed&&idle.failed)
  // A change stopped before its job keeps the approved list and its preview, and claims no result.
  const [stopped]=rows({...change,not_started:true,operation:'UPDATE',source_run_id:'preview-1',arn:'arn:stack',
    changes:[{Action:'Remove',LogicalResourceId:'Gone'},{Action:'Modify',Replacement:'Conditional',LogicalResourceId:'Db'}]})
  const text=plain(context.evidence(stopped))
  assert.match(text,/did not start\. No job was sent to the engine\. The approved change set listed 1 removal, 1 conditional replacement\./)
  assert.match(text,/Approved UPDATE change set.*Gone/)
  assert.doesNotMatch(text,/happened|CloudFormation reported/)
  assert.match(context.record(stopped),/Approved preview run.*preview-1/)
})

test('a confirmation that was not accepted is never listed as a confirmed change',()=>{
  Object.assign(context,{view:'runs',isDrift:()=>false})
  const post={action:'destroy',request_only:false,folder:'',actor:'<b>',status:'failed',confirmation:'refused'}
  const [refused,unverified,pending,busy]=rows(post,{...post,status:'infrastructure_error',confirmation:'unverified'},
    {...post,status:'accepted',confirmation:'pending'},{...post,skipped:'target_busy',busy_folder:'a',busy_run:'owner'})
  const matches=js('filters').runs.find(([key])=>key==='changes')[2]
  for(const r of [refused,unverified,pending,busy]){
    assert.ok(!r.confirmed&&!matches(r))
    assert.equal(r.verb,'Destroy confirmation')
    assert.match(context.record(r),/Confirmation posted by.*&lt;b&gt;/)
    assert.doesNotMatch(context.record(r)+context.row(r),/Confirmed by|&lt;b&gt; confirmed/)
  }
  assert.match(context.result(refused),/Confirmation refused/)
  assert.match(js('pair')(refused),/class="status bad".*Confirmation refused/)
  assert.match(context.evidence(refused),/was not accepted\. It started no change/)
  assert.match(context.evidence(unverified),/could not finish checking/)
  assert.match(context.evidence(pending),/checking this confirmation/)
  assert.match(context.evidence(busy),/Target busy.*Nothing ran/s)
  assert.ok(refused.failed&&unverified.failed&&pending.running&&!busy.failed)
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

test('native effects count removals, replacements and unclassified changes apart',()=>{
  const changes=[
    {Action:'Add',LogicalResourceId:'New'},{Action:'Import',LogicalResourceId:'Old'},
    {Action:'Modify',LogicalResourceId:'Same',Replacement:'False'},
    {Action:'Modify',LogicalResourceId:'Maybe',Replacement:'Conditional'},
    {Action:'Modify',LogicalResourceId:'Swap',Replacement:'True',ResourceType:'AWS::CloudFormation::Stack'},
    {Action:'Remove',LogicalResourceId:'Gone'}]
  const [r]=rows({folder:'a',folder_status:'succeeded',changes})
  assert.deepEqual(Array.from(r.totals),[1,3,1])
  assert.equal(r.others,1)
  assert.equal(js('warningLabel')(r),'1 removal, 1 replacement, 1 conditional replacement')
  const text=context.evidence(r)
  const order=['Gone','Swap','Maybe','Same','New','Old'].map(name=>text.indexOf('<code>'+name))
  assert.deepEqual(order,[...order].sort((a,b)=>a-b))
  assert.match(text,/nested stacks are not shown or counted/)
  assert.match(text,/aria-label="Search resources".*data-risky aria-pressed="false"/s)
  const names=patch=>Array.from(context.matching(r,(js('patch=>Object.assign(find,patch)')(patch),r.changes)),c=>c.LogicalResourceId)
  assert.deepEqual(names({risky:true}),['Maybe','Swap','Gone'])
  assert.deepEqual(names({risky:true,query:'cloudformation'}),['Swap'])
  assert.deepEqual(names({risky:false,query:'absent'}),[])
  assert.match(context.evidence(r),/No matching resources/)
  names({query:''})
})

test('only the current finding of each target needs attention',()=>{
  Object.assign(context,{view:'drift',isDrift:()=>true})
  const check={action:'drift',status:'succeeded',folder_status:'succeeded'}
  const [running,clean,old,otherOld]=rows(
    {...check,run_id:'4',folder:'a',status:'running',folder_status:'running'},
    {...check,run_id:'3',folder:'a',drift_detected:false},
    {...check,run_id:'2',folder:'a',drift_detected:true},
    {...check,run_id:'1',folder:'b',drift_detected:true})
  assert.equal(js('latestDrift')(running),clean)
  assert.deepEqual([running,clean,old,otherOld].map(r=>r.attention),[false,false,false,true])
  assert.ok(js('historicalCheck')(old)&&!js('historicalCheck')(running)&&!js('historicalCheck')(clean))
  assert.match(context.historyStrip(clean),/Check in progress/)
  assert.match(context.targetHistory(clean),/Drifted/)
  const [pending,drifted]=rows(
    {...check,run_id:'2',folder:'a',status:'running',folder_status:'running'},
    {...check,run_id:'1',folder:'a',drift_detected:true})
  assert.ok(drifted.attention&&!pending.attention)
  const [,stuck]=rows(
    {...check,run_id:'2',folder:'a',drift_detected:false},
    {...check,run_id:'1',folder:'a',status:'infrastructure_error',folder_status:'infrastructure_error',reconciliation:'Do not resubmit.'})
  assert.ok(stuck.attention)
  Object.assign(context,{view:'runs',isDrift:()=>false})
})

test('a skipped or running check keeps the current drift finding until one settles',()=>{
  Object.assign(context,{view:'drift',isDrift:()=>true})
  const check={action:'drift',folder:'a',status:'succeeded',folder_status:'succeeded'}
  const found={...check,run_id:'1',drift_detected:true}
  const skip={...check,run_id:'3',status:'failed',folder_status:undefined,skipped:'target_busy',busy_folder:'a',busy_run:'owner'}
  const active={...check,run_id:'2',status:'running',folder_status:'running'}
  for(const newer of [[skip],[active],[skip,active],[active,skip]]){
    const list=rows(...newer,found),drifted=list.at(-1)
    assert.equal(js('latestDrift')(list[0]),drifted)
    assert.ok(drifted.attention&&!js('historicalCheck')(drifted))
    assert.match(context.targetHistory(drifted),/Drifted/)
  }
  const [skipped,drifted]=rows(skip,found)
  assert.match(context.historyStrip(drifted),/Skipped check/)
  assert.doesNotMatch(js('pair')(skipped),/Unknown|Drifted/)
  assert.match(context.evidence(skipped),/Nothing ran or was queued.*owner/s)
  const [clean,old]=rows({...check,run_id:'4',drift_detected:false},skip,found).filter(r=>!r.skipped)
  assert.ok(!clean.attention&&!old.attention&&js('historicalCheck')(old))
  const [only]=rows(skip)
  assert.ok(js('latestDrift')(only)===only&&only.attention)
  const [failed,before]=rows({...check,run_id:'5',status:'failed',folder_status:'failed'},found)
  assert.ok(failed.attention&&!before.attention)
  Object.assign(context,{view:'runs',isDrift:()=>false})
})

test('missing evidence is never shown as zero or as healthy',()=>{
  const plain=r=>context.result(r).replace(/<[^>]+>/g,'')
  const preview={folder:'a',folder_status:'succeeded',stack_status:'AVAILABLE'}
  const [empty,same,dynamic,imported]=rows(
    {...preview,changes:[],no_change:false},{...preview,changes:[],no_change:true,stack_status:'UNCHANGED'},
    {...preview,changes:[{Action:'Dynamic',LogicalResourceId:'X'}]},
    {...preview,changes:[{Action:'Import',LogicalResourceId:'X'}]})
  assert.equal(plain(empty),'No resource changes listed')
  assert.match(context.evidence(empty),/can still change other parts/)
  assert.doesNotMatch(context.evidence(empty),/No matching resources|reported no changes/)
  assert.equal(plain(same),'No changes')
  assert.equal(plain(dynamic),'1 other change, effect unknown')
  assert.match(context.evidence(dynamic),/did not determine the effect of 1 change/)
  assert.equal(plain(imported),'1 other change')
  assert.deepEqual([dynamic.attention,imported.attention],[true,false])
  for(const state of ['REVIEW_IN_PROGRESS','DELETE_IN_PROGRESS','NOT_FOUND']){
    const [r]=rows({...preview,action:'plan_destroy',stack_status:state,before:{StackStatus:state},resources:[]})
    assert.equal(plain(r),(state==='NOT_FOUND'?'the stack is already absent':'stack status')+` (${state}), inventory not read`)
    assert.match(context.evidence(r),/Not read/)
    assert.doesNotMatch(context.evidence(r),/0 listed/)
  }
  const [read]=rows({...preview,action:'plan_destroy',before:{StackStatus:'CREATE_COMPLETE'},resources:[]})
  assert.equal(plain(read),'0 resources listed')
  const report={action:'report',folder:'a',folder_status:'succeeded'}
  const [bad,good]=rows({...report,stack_status:'ROLLBACK_FAILED'},{...report,stack_status:'UPDATE_COMPLETE'})
  assert.match(context.result(bad),/class="risk".*ROLLBACK_FAILED/)
  assert.doesNotMatch(context.result(good)+js('pair')(good),/risk/)
  assert.deepEqual([bad.attention,good.attention],[true,false])
  assert.match(js('pair')(bad),/class="risk".*ROLLBACK_FAILED/)
  assert.match(context.evidence(bad),/banner warn.*Report · Completed · ROLLBACK_FAILED/s)
  const [mixed]=rows({...report,status:'failed',stack_status:'ROLLBACK_FAILED'})
  assert.match(context.result(mixed),/class="risk".*ROLLBACK_FAILED.*Overall run failed/)
})

test('automatic previews, skips and unmerged applies are labelled safely',()=>{
  const [skip,busy,plan]=rows(
    {run_id:'3',pipeline:undefined,folder:'',pr_number:7,skipped:'no_match',trigger_event:'synchronize'},
    {run_id:'2',folder:'a',status:'failed',skipped:'target_busy',busy_folder:'<a>',busy_run:'owner'},
    {run_id:'1',folder:'b',folder_status:'succeeded',trigger_event:'opened',step_index:1,step_count:2,
      changes:[{Action:'Add',LogicalResourceId:'New'}],
      unmerged:{pr_number:5,applied_at:1,state:'open'}})
  assert.equal(skip.target,'PR #7')
  assert.match(context.result(skip),/No registered folder/)
  assert.ok(!skip.attention)
  assert.match(context.evidence(busy),/Nothing ran or was queued.*&lt;a&gt;.*owner/s)
  assert.match(context.evidence({...busy,busy_action:'apply',busy_pr_number:5}),/owner<\/code> \(apply from PR #5\)/)
  // A skipped preview ran nothing, so it is neither failed nor unknown.
  assert.deepEqual([busy.execution,busy.failed,busy.attention,busy.overall],['Skipped',false,true,''])
  const several=rows(...['a','b'].map(folder=>({run_id:'4',folder,folder_key:'.'+folder,status:'failed',skipped:'target_busy'})))
  for(const r of several)assert.deepEqual([r.execution,r.failed,r.overall],['Skipped',false,''])
  assert.equal(context.detailFor(several,'4').execution,'Skipped')
  const [held]=rows({run_id:'5',folder:'a',status:'infrastructure_error',skipped:'target_busy',reconciliation:'Do not resubmit.'})
  assert.equal(held.execution,'Unresolved')
  assert.match(context.unmerged(plan),/href="https:\/\/github.com\/org\/repo\/pull\/5".*open and not merged/s)
  assert.match(context.unmerged({...plan,action:'plan_destroy'}),/even after it is merged/)
  assert.match(context.unmerged({...plan,unmerged:{pr_number:5,applied_at:1,state:'unknown'}}),/unknown merge status/)
  assert.equal(context.unmerged({...plan,unmerged:{pr_number:'<x>'}}),'')
  assert.ok(plan.attention)
  assert.equal(js('stepLabel')(plan),' · step 1 of 2')
  for(const event of ['constructor','toString'])assert.doesNotMatch(context.record(rows({trigger_event:event})[0]),/native code/)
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
