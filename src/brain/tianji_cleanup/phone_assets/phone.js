'use strict';
const $=id=>document.getElementById(id);
let token=sessionStorage.getItem('tianji-nav-token')||'', current=null, sending=false, connectingExecutor=false, releasingExecutor=false, homing=false;
const key='tianji-nav-pending';
let policyState=null, policyBusy=false;
const localModuleKeys=['freeze_inactive_wrist','ignore_inactive_arm_actions','success_classifier'];
const readiness={navigation:null,vla:null}, checking=new Set();
const recoveryCode='PREVIOUS_CONTROLLER_SESSION_UNCONFIRMED';
const recoveryText='上次控制会话待恢复。请现场确认夹爪是否持物，并完成 Nano 归位交接。';
let executorRecovery=false, connectionUnconfirmed=false, refreshing=false, diagnosticsRefreshing=false;
const fragment=new URLSearchParams(location.hash.slice(1));
if(fragment.get('token')){token=fragment.get('token');history.replaceState(null,'',location.pathname);}
$('token').value=token;
async function api(path,body){
 const options={headers:{'Authorization':'Bearer '+token,'X-Project':'tianji'},cache:'no-store'};
 if(body!==undefined){options.method='POST';options.headers['Content-Type']='application/json';options.body=JSON.stringify(body);}
 const response=await fetch(path,options),data=await response.json();
 if(!response.ok){
  const error=new Error(data.error||('HTTP '+response.status));
  error.rejected=data.accepted===false;
  error.code=data.code;
  throw error;
 }
 if(data.project!=='tianji'&&data.status?.project!=='tianji')throw new Error('网关项目身份不符');
 return data;
}
function busy(){return current&&current.task_id&&(!['idle','succeeded','failed','cancelled'].includes(current.state)||(current.state==='cancelled'&&current.stop_confirmation==='UNCONFIRMED'));}
function cleanupWaypoint(mode){
 return mode==='pair_grasp'?Number($('cleanup-pair-point').value):2;
}
function cleanupBlocker(){
 if(!token||!current)return '请先连接天机网关';
 if(current.vla_enabled!==true)return '清理任务尚未配置';
 if(policyState?.modules?.success_classifier===false)return '请先启用成功判定小模型';
 if(homing||current.home_in_progress)return '双臂与夹爪正在归位';
 if(releasingExecutor||current.executor_release_in_progress)return '正在释放执行端';
 if(current.executor_mode==='manual')return '执行端处于手动模式，请在 Nano 完成回位并交还给 Agent';
 if(current.executor_mode!=='agent')return '等待确认 Agent 控制权';
 if(executorRecovery)return recoveryText;
 if(sending)return '正在提交任务';
 if(current.blocks_new_motion||busy())return '上一任务仍在执行或等待停止确认';
 if(localStorage.getItem(key))return '上一条提交的结果待核对';
 const mode=$('cleanup-mode').value;
 if(mode==='pair_cleanup'&&current.grasp_only===true)return '双目标清理待启用：投放执行端未配置';
 if(mode==='single'||mode==='pair_cleanup'){
  if(checking.has('navigation'))return '正在检查导航端';
  if(!readiness.navigation)return '请先点击「检查导航端」';
  if(readiness.navigation.ready!==true)return '导航端待就绪 · '+readiness.navigation.blockers.join(' · ');
 }
 if(readiness.vla?.ready!==true)return 'VLA 执行端待就绪'+(readiness.vla?.blockers?.length?' · '+readiness.vla.blockers.join(' · '):'');
 if(mode!=='pair_grasp'&&mode!=='pair_cleanup'&&!$('cleanup-target').value.trim())return '请输入要抓取的物体';
 if(!$('cleanup-point-confirm').checked)return '请确认机器人当前在 '+cleanupWaypoint(mode)+' 号位';
 return '';
}
function cleanupReady(){return !cleanupBlocker();}
function controls(){
 policyControls();
 const releasing=releasingExecutor||current?.executor_release_in_progress===true;
 $('navigation-check').disabled=!token||!current||checking.has('navigation');
 for(const b of document.querySelectorAll('[data-goal]'))b.disabled=!token||!current||checking.has('navigation')||readiness.navigation?.ready!==true||sending||busy()||homing||releasing||current?.home_in_progress===true||current?.blocks_new_motion===true;
 $('stop').disabled=!token;
 const selector=$('cleanup-mode');
 $('cleanup-with-disposal').disabled=current?.grasp_only===true;
 if(current?.grasp_only===true&&selector.value==='single')selector.value='single_grasp';
 const mode=selector.value;
 $('cleanup-pair-point').hidden=mode!=='pair_grasp';
 $('cleanup-pair-point-label').hidden=mode!=='pair_grasp';
 $('cleanup-point-confirm-label').textContent='确认机器人当前在 '+cleanupWaypoint(mode)+' 号位';
 $('cleanup-target').disabled=mode==='pair_grasp'||mode==='pair_cleanup';
 $('cleanup-mode-detail').textContent=({
  pair_cleanup:'2 号位先右臂、后左臂抓取，双臂持物去 3 号位，到达后逐臂投放。',
  pair_grasp:'先用右臂抓右侧目标，抓稳后再用左臂抓左侧目标。',
  single_grasp:'单臂抓取后保持，机器人留在 2 号位。',
  single:'单目标抓取后前往 3 号位投放。'
 })[mode];
 const blocker=cleanupBlocker();
 $('cleanup-start').disabled=Boolean(blocker);
 $('cleanup-blocker').textContent=blocker;
 const replayActive=guiRtc?.running===true;
 $('executor-connect').disabled=replayActive||!token||!current||current.vla_enabled!==true||sending||connectingExecutor||homing||releasing||current.home_in_progress||busy()||current.blocks_new_motion===true||(executorRecovery&&current.executor_mode==='agent');
 $('executor-connect').title=executorRecovery?recoveryText:'';
 if(executorRecovery)$('executor-connection').textContent=recoveryText;
 $('executor-home').disabled=replayActive||!token||!current?.task_id||current.vla_enabled!==true||!current.terminal
  ||current.stop_confirmation!=='CONFIRMED'||current.blocks_new_motion||busy()||sending||connectingExecutor||homing||releasing||current.home_in_progress;
 $('executor-release').disabled=replayActive||!token||!current?.task_id||current.vla_enabled!==true||!current.terminal
  ||current.stop_confirmation!=='CONFIRMED'||current.blocks_new_motion||busy()||sending||connectingExecutor||homing||releasing||current.home_in_progress;
 $('executor-release').title=$('executor-release').disabled?'等待任务及归位停止确认':'释放 Agent 相机与头部串口供桌面使用';
 $('executor-home').title=$('executor-home').disabled?'须先停止当前任务并确认执行端停止':'低速张开夹爪，然后双臂回初始位';
}
function draftModules(){
 return Object.fromEntries(localModuleKeys.map(key=>[key,$(key).checked]));
}
function policyControls(){
 const ready=Boolean(token&&policyState&&!policyBusy&&!busy()&&!guiRtc?.running&&
  current?.executor_mode==='manual'&&policyState.can_apply&&!current?.blocks_new_motion);
 $('policy-refresh').disabled=!token||policyBusy;
 $('policy-model').disabled=!ready;
 $('policy-checkpoint').disabled=!ready;
 for(const key of localModuleKeys)$(key).disabled=!ready;
 const draft=draftModules(), saved=policyState?.modules;
 const changed=Boolean(saved&&localModuleKeys.some(key=>draft[key]!==saved[key]));
 $('policy-apply').disabled=!ready||!saved||(!changed&&$('policy-checkpoint').value===policyState.checkpoint);
 const warning=$('local-modules-warning');
 const warnings=[];
 if(saved&&!draft.ignore_inactive_arm_actions)warnings.push('关闭后，模型可能驱动双臂；已登记持物的异臂继续保持。');
 if(saved&&!draft.success_classifier)warnings.push('关闭后，自动抓取与投放暂停。');
 warning.textContent=warnings.join(' ');
 warning.hidden=warnings.length===0;
}
async function refreshPolicy(){
 if(!token||policyBusy)return;
 const requestToken=token;
 policyBusy=true;policyControls();
 try{
  const data=await api('/api/executor/policy');
  if(token!==requestToken)return;
  const selection=$('policy-checkpoint');
  const previous=policyState?.checkpoint===data.checkpoint?selection.value:null;
  policyState=data;
  selection.replaceChildren(...data.options.map(o=>new Option(o.checkpoint,o.checkpoint)));
  selection.value=data.options.some(o=>o.checkpoint===previous)?previous:data.checkpoint;
  for(const key of localModuleKeys)$(key).checked=data.modules?.[key]===true;
  $('policy-status').textContent='Jetson 已保存 '+data.checkpoint+' · '+(data.profile==='afternoon_baseline'?'最佳效果版':'标准 RTC')+
    ' · '+data.action_shape.join(' × ')+' · 每次补 '+data.execute_steps+' 步。'+
    (data.can_apply&&current?.executor_mode==='manual'?'保存后在下次连接执行端时加载。':'切换前请释放执行端。');
 }catch(error){if(token===requestToken){policyState=null;$('policy-status').textContent=error.message;}}
 finally{policyBusy=false;controls();}
}
$('policy-refresh').addEventListener('click',refreshPolicy);
$('policy-checkpoint').addEventListener('change',policyControls);
for(const key of localModuleKeys)$(key).addEventListener('change',policyControls);
$('policy-apply').addEventListener('click',async()=>{
 if($('policy-apply').disabled)return;
 const modules=draftModules();
 if(policyState.modules.ignore_inactive_arm_actions&&!modules.ignore_inactive_arm_actions&&
    !window.confirm('关闭后，单臂任务的模型输出可能驱动双臂。确认保存？'))return;
 policyBusy=true;policyControls();
 try{
  await api('/api/executor/policy',{project:'tianji',model:$('policy-model').value,
   checkpoint:$('policy-checkpoint').value,expected_checkpoint:policyState.checkpoint,
   modules,expected_modules:policyState.modules});
 }catch(error){$('policy-status').textContent=error.message;return;}
 finally{policyBusy=false;policyControls();}
 await refreshPolicy();
});
const phaseName=value=>({PAIR_GRASP_LEFT:'左臂抓取',PAIR_GRASP_RIGHT:'右臂抓取',GRASP_AT_2:'2 号位抓取',
 PAIR_NAVIGATE_TO_3:'导航到 3 号位',NAVIGATE_TO_3:'导航到 3 号位',DISPOSE_AT_3:'3 号位投放',
 PAIR_DISPOSE_LEFT:'左臂投放',PAIR_DISPOSE_RIGHT:'右臂投放'})[value]||value;
function taskFacts(data){
 const detail=data.task_detail||{}, remote=data.executor_observation||{};
 const fields=$('task-facts');
 fields.replaceChildren();
 function add(label,value){
  if(value===null||value===undefined||value==='')return;
  const term=document.createElement('dt'),desc=document.createElement('dd');
  term.textContent=label;desc.textContent=value;fields.append(term,desc);
 }
 add('阶段',phaseName(detail.phase));
 add('动作',({navigate:'导航',grasp_trash:'抓取',dispose_trash:'投放'})[detail.skill]);
 add('执行臂',detail.arm==='left'?'左臂':detail.arm==='right'?'右臂':null);
 add('目标',detail.target||detail.goal);
 add('命令',detail.command_id);
 add('执行端', [remote.executor_state,remote.executor_phase].filter(Boolean).join(' · '));
 add('错误码',remote.code);
 add('执行端详情',remote.message||detail.last_error);
 add('查询状态',remote.query_error||(detail.awaiting_receipt?'等待原命令回执':null));
 add('证据核验',remote.verification);
 add('受理时间',remote.accepted_at?new Date(remote.accepted_at).toLocaleString():null);
 add('等待上限',detail.deadline_sec?detail.deadline_sec+' 秒':null);
 add('开始时间',remote.started_at?new Date(remote.started_at).toLocaleString():null);
 add('结束时间',remote.completed_at?new Date(remote.completed_at).toLocaleString():null);
 add('停止确认',({CONFIRMED:'已确认停止',UNCONFIRMED:'等待原命令停止确认',NO_REMOTE_COMMAND:'无待核对的远端停止回执'})[data.stop_confirmation]);
 const timeline=$('task-timeline');
 timeline.replaceChildren(...(detail.timeline||[]).map(step=>{
  const row=document.createElement('li');
  const outcome=({succeeded:'完成',failed:'失败',cancelled:'取消',timeout:'回执超时',pending:'等待回执'})[step.outcome];
  row.textContent=phaseName(step.step)+(outcome?' · '+outcome:step.current?' · 当前':'');
  if(step.current)row.setAttribute('aria-current','step');
  return row;
 }));
}
function display(data){
 const previousMode=current?.executor_mode;
 current=data;taskFacts(data);$('task').textContent=({idle:'待命',running:'任务执行中',verifying:'核验中',succeeded:'任务完成',failed:'任务失败',cancelled:'任务已取消',recovery_required:'需要核查',waiting_human:'等待核查'})[data.state]||data.state||'待命';
 $('identity').textContent=data.task_id||'无任务';
 const gatewayReason=data.blocked_reason==='timeout'?'网关等待原命令回执超时':data.blocked_reason||data.message||'';
 const diagnostic=data.failure_diagnostic;
 const failure=diagnostic?.message
  ?[diagnostic.summary,[diagnostic.code,diagnostic.message].filter(Boolean).join('：'),
    diagnostic.original_stop_confirmed?'原命令停止已确认':'原命令停止待确认'].filter(Boolean).join(' · ')
  :gatewayReason;
 $('detail').textContent=(data.goal?'目标：'+data.goal+'号位。 ':'')+failure;
 if(data.task_kind==='cleanup'&&data.phase){
  const label=({PAIR_GRASP_LEFT:'左臂抓取',PAIR_GRASP_RIGHT:'右臂抓取',GRASP_AT_2:'2 号位抓取',NAVIGATE_TO_3:'导航到 3 号位',DISPOSE_AT_3:'3 号位投放'})[data.phase]||data.phase;
  $('detail').textContent=label+(failure?' · '+failure:'');
 }
 const pending=JSON.parse(localStorage.getItem(key)||'null');
 if(data.state==='cancelled'&&data.stop_confirmation==='UNCONFIRMED')$('task').textContent='停止请求已提交 · 等待执行端确认';
 if(pending&&data.task_id===pending.task_id&&['succeeded','failed','cancelled'].includes(data.state)&&data.stop_confirmation!=='UNCONFIRMED')localStorage.removeItem(key);
 controls();
 if(token&&previousMode!==data.executor_mode)refreshPolicy();
}
async function refresh(){
 if(!token){controls();return;}
 if(refreshing)return;
 refreshing=true;
 try{
  const status=await api('/api/status');display(status);$('connection').textContent='已连接天机独立网关';
  sessionStorage.setItem('tianji-nav-token',token);
  if(!policyState)refreshPolicy();
  refreshDiagnostics();
  refreshExecutor('vla');
 }catch(error){
  $('connection').textContent='连接/查询失败：'+error.message;
  current=null;policyState=null;readiness.vla=null;controls();
  for(const b of document.querySelectorAll('[data-goal]'))b.disabled=true;
 }finally{refreshing=false;}
}
async function refreshExecutor(executor){
 if(!token||checking.has(executor)||(executor==='navigation'&&!current))return;
 const requestToken=token;
 checking.add(executor);
 if(executor==='navigation')$('navigation-readiness').textContent='正在检查…';
 controls();
 try{
  const state=await api('/api/executors/'+executor);
  if(token===requestToken)readiness[executor]=state;
 }catch(error){
  if(token===requestToken)readiness[executor]={ready:false,blockers:[error.message]};
 }finally{
  checking.delete(executor);
  const status=readiness[executor];
  if(token===requestToken){
   if(executor==='navigation'){
    const time=new Date().toLocaleTimeString('zh-CN',{hour12:false});
    const result=status?.ready===true?'已就绪':'未就绪 · '+(status?.blockers||[]).join(' · ');
    $('navigation-readiness').textContent='上次检查 '+time+' · '+result;
   }else{
    const model=status?.policy_label?' · '+status.policy_label:'';
    $('vla-readiness').textContent='VLA 执行端'+(status?.ready===true?'已就绪':'待就绪 '+(status?.blockers||[]).join(' · '))+model;
   }
  }
  controls();
 }
}
$('navigation-check').addEventListener('click',()=>refreshExecutor('navigation'));
async function refreshDiagnostics(){
 if(diagnosticsRefreshing)return;
 diagnosticsRefreshing=true;
 try{
  const [monitor,logs]=await Promise.allSettled([api('/api/monitor'),api('/api/logs')]);
  if(monitor.status==='fulfilled'){
   const link=monitor.value.link;
   $('link').textContent=link.online?('Jetson / S100 接口在线\n'+(link.navigation_status.motion_ready?'导航端报告就绪':('待核验：'+JSON.stringify(link.navigation_status.motion_blockers||[])))):('链路未就绪：'+link.error);
   const status=link.vla?.control_status;
   if(status){
    const wasBlocked=executorRecovery;
    executorRecovery=status.blockers?.includes(recoveryCode)===true;
    if(wasBlocked&&!executorRecovery)$('executor-connection').textContent='恢复检查已解除，可以重新连接执行端。';
    if(connectionUnconfirmed&&!executorRecovery){
     $('executor-connection').textContent=status.ready===true
      ?'Nano 执行端在线，连接回执仍待确认。可点击连接重新核对控制权。'
      :'Nano 执行端当前未就绪，可在恢复后重试连接。';
    }
    controls();
   }
  }else $('link').textContent='监控暂不可用：'+monitor.reason.message;
  if(logs.status==='fulfilled')$('logs').textContent=logs.value.rows.slice(-18).map(x=>x.time+' '+x.event+' '+(x.state||'')+' '+(x.reason||x.error||'')+(x.event==='executor_failure_observed'?' · '+(x.original_stop_confirmed?'原命令停止已确认':'原命令停止待确认'):'')).join('\n');
 }finally{diagnosticsRefreshing=false;}
}
async function navigate(goal){
 if(!current||sending||busy()||checking.has('navigation')||current.blocks_new_motion||readiness.navigation?.ready!==true)return;sending=true;controls();
 let pending=JSON.parse(localStorage.getItem(key)||'null');
 if(pending&&pending.goal!==goal){$('connection').textContent='上一次请求结果待核对，请先停止任务并确认状态。';sending=false;controls();return;}
 if(!pending){const bytes=new Uint32Array(3);crypto.getRandomValues(bytes);pending={project:'tianji',goal,task_id:'phone-'+Date.now()+'-'+Array.from(bytes,x=>x.toString(16)).join('')};localStorage.setItem(key,JSON.stringify(pending));}
 try{const result=await api('/api/navigation',pending);display(result.status);}
 catch(error){$('connection').textContent='请求结果待核对：'+error.message+'；不会自动重发或生成新任务。';}
 finally{sending=false;controls();refresh();}
}
async function startCleanup(){
 if(!cleanupReady())return;
 const target=$('cleanup-target').value.trim(), untouched=$('cleanup-untouched').value.trim(), mode=$('cleanup-mode').value;
 const bytes=new Uint32Array(3);crypto.getRandomValues(bytes);
 const body={project:'tianji',task_id:'phone-cleanup-'+Date.now()+'-'+Array.from(bytes,x=>x.toString(16)).join(''),
  task:'清理桌面（天机）',initial_waypoint:cleanupWaypoint(mode),object_description:target,leave_untouched:untouched?[untouched]:[],
  cleanup_mode:mode};
 sending=true;
 localStorage.setItem(key,JSON.stringify(body));
 controls();
 $('cleanup-status').textContent='正在提交清理任务';
 try{
  const result=await api('/api/cleanup',body);
  display(result.status);
  $('cleanup-status').textContent='任务已受理 · '+body.task_id;
  $('cleanup-point-confirm').checked=false;
 }catch(error){
  if(error.rejected)localStorage.removeItem(key);
  $('cleanup-status').textContent=error.rejected?'网关拒绝：'+error.message:'请求结果待核对，请查看任务状态。';
 }finally{
  sending=false;
  controls();
  refresh();
 }
}
$('cleanup-target').addEventListener('change',controls);
function resetCleanupPointConfirmation(){
 $('cleanup-point-confirm').checked=false;
 controls();
}
$('cleanup-mode').addEventListener('change',resetCleanupPointConfirmation);
$('cleanup-pair-point').addEventListener('change',resetCleanupPointConfirmation);
$('cleanup-point-confirm').addEventListener('change',controls);
$('cleanup-start').addEventListener('click',startCleanup);
$('executor-connect').addEventListener('click',async()=>{
 if($('executor-connect').disabled)return;
 const taskId=current.task_id||null;
 connectingExecutor=true;
 connectionUnconfirmed=false;
 controls();
 $('executor-connection').textContent='正在连接 Nano 执行端。模型服务恢复期间请保持页面开启。';
 try{
  const result=await api('/api/executor/connect',{project:'tianji',task_id:taskId});
  executorRecovery=false;
  display(result.status);
  $('executor-connection').textContent='Agent 执行端已就绪';
  $('executor-release-status').textContent='';
 }catch(error){
  if(error.code===recoveryCode){
   executorRecovery=true;
   $('executor-connection').textContent=recoveryText;
  }else if(error.code==='EXECUTOR_CONNECTION_UNCONFIRMED'||!error.rejected){
   connectionUnconfirmed=true;
   $('executor-connection').textContent='未收到连接回执，正在刷新执行端状态。';
  }else $('executor-connection').textContent='连接请求被拒绝：'+error.message;
 }finally{
  connectingExecutor=false;
  controls();
  refresh();
 }
});
$('executor-release').addEventListener('click',async()=>{
 if($('executor-release').disabled)return;
 const taskId=current.task_id;
 releasingExecutor=true;
 controls();
 $('executor-release-status').textContent='正在释放 Nano 执行端…';
 try{
  const result=await api('/api/executor/release',{project:'tianji',task_id:taskId});
  if(result.released!==true)throw new Error('缺少释放回执');
  display(result.status);
  $('executor-release-status').textContent='执行端已释放，可以从 Nano 桌面连接。';
 }catch(error){
  $('executor-release-status').textContent='释放未确认：'+error.message;
 }finally{
  releasingExecutor=false;
  controls();
  refresh();
 }
});
$('executor-home').addEventListener('click',async()=>{
 if($('executor-home').disabled)return;
 if(!window.confirm('将低速张开双夹爪，再让双臂回初始位。请确认手中物品可安全放下、机械臂路径净空，且急停在手边。继续归位？'))return;
 const bytes=new Uint32Array(3);crypto.getRandomValues(bytes);
 const requestId='home-'+Date.now()+'-'+Array.from(bytes,x=>x.toString(16)).join('');
 homing=true;
 controls();
 $('executor-home-status').textContent='归位中：先张开夹爪，再低速回位';
 try{
  const result=await api('/api/executor/home',{project:'tianji',task_id:current.task_id,request_id:requestId});
  if(result.completed!==true)throw new Error('缺少归位完成回执');
  display(result.status);
  $('executor-home-status').textContent='归位已确认。需要继续任务时请连接执行端。';
 }catch(error){
  $('executor-home-status').textContent='归位未确认：'+error.message;
 }finally{
  homing=false;
  controls();
  refresh();
 }
});
for(const b of document.querySelectorAll('[data-goal]'))b.addEventListener('click',()=>navigate(Number(b.dataset.goal)));
$('stop').addEventListener('click',async()=>{
 // Stop remains independent of the navigation submission's HTTP wait.
 try{
  const latest=await api('/api/status');
  const pending=JSON.parse(localStorage.getItem(key)||'null');
  const active=latest.task_id&&(latest.home_in_progress||latest.active||latest.blocks_new_motion||!['idle','succeeded','failed','cancelled'].includes(latest.state));
  const id=active||latest.executor_connect_in_progress?latest.task_id:(pending?.task_id||latest.task_id);
  if(!id&&!latest.executor_connect_in_progress){$('connection').textContent='当前没有任务';return;}
  const result=await api('/api/stop',{project:'tianji',task_id:id});
  display(result.status);
  if(result.executor_connection_cancelled){
   $('connection').textContent='已取消本次执行端交接';
   return;
  }
  if(result.home_stop_requested){
   $('executor-home-status').textContent='已请求停止归位，请核对机器人状态';
   return;
  }
  $('connection').textContent=result.accepted
   ?(result.status.stop_confirmation==='CONFIRMED'?'停止已确认':'停止请求已提交 · 等待执行端确认')
   :'当前没有活动任务';
 }
 catch(error){$('connection').textContent='停止回执未确认：'+error.message;}
});
$('token').addEventListener('keydown',event=>{
 if(event.key!=='Enter')return;
 event.preventDefault();
 const next=$('token').value.trim();
 if(next!==token){
  token=next;current=null;policyState=null;readiness.navigation=null;readiness.vla=null;
  $('navigation-readiness').textContent='尚未检查';
  controls();
 }
 refresh();
});
let guiRtc=null, guiRtcBusy=false;
function showGuiRtc(state){
 guiRtc=state;
 controls();
 $('gui-rtc-start').disabled=!token||!current||current.executor_mode!=='manual'
  ||current.stop_confirmation!=='CONFIRMED'||busy()||current.blocks_new_motion
  ||current.home_in_progress||guiRtcBusy||state.running||state.release!=='tianji-lerobot-rtc-best-20261127';
 $('gui-rtc-stop').disabled=guiRtcBusy||!state.running;
 $('gui-rtc-status').textContent=state.running
  ?(state.ready?'复测运行中，请现场观察并手动停止。':'正在启动或停止复测。')
  :state.request_id?(state.controller_idle_confirmed?'已停止，双臂空闲已确认。'
    :'复测进程已退出，尚无双臂空闲回执。'):(state.checkpoint
    ?state.checkpoint+' · 最佳效果版。释放执行端后可启动。':'尚未确认 Jetson 已加载最佳效果版。');
}
async function refreshGuiRtc(){
 if(!token||guiRtcBusy)return;
 try{showGuiRtc(await api('/api/executor/gui-rtc'));}
 catch(error){$('gui-rtc-start').disabled=true;$('gui-rtc-status').textContent=error.message;}
}
$('gui-rtc-start').addEventListener('click',async()=>{
 if($('gui-rtc-start').disabled)return;
 const prompt=$('gui-rtc-prompt').value;
 if(!prompt.trim())return;
 if(!window.confirm('本次复测会启用双臂和夹爪。确认机械臂工作区已清空，现场可以立即急停？'))return;
 const requestId=Array.from(crypto.getRandomValues(new Uint8Array(16)), n=>n.toString(16).padStart(2,'0')).join('');
 guiRtcBusy=true;$('gui-rtc-start').disabled=true;
 try{showGuiRtc(await api('/api/executor/gui-rtc/start',
  {project:'tianji',task_id:current.task_id??null,request_id:requestId,prompt}));}
 catch(error){$('gui-rtc-status').textContent=error.message;}
 finally{guiRtcBusy=false;await refreshGuiRtc();}
});
$('gui-rtc-stop').addEventListener('click',async()=>{
 if(!guiRtc?.request_id||$('gui-rtc-stop').disabled)return;
 guiRtcBusy=true;$('gui-rtc-stop').disabled=true;
 try{showGuiRtc(await api('/api/executor/gui-rtc/stop',{project:'tianji',request_id:guiRtc.request_id}));}
 catch(error){$('gui-rtc-status').textContent=error.message;}
 finally{guiRtcBusy=false;await refreshGuiRtc();}
});
setInterval(refreshGuiRtc,2000);
refresh();setInterval(refresh,2000);
