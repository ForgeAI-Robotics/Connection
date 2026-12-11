"""Tianji-only phone ingress. Existing TaskRuntime owns every task and command.

No G1 composition, direct velocity output or boot replay.
"""
import argparse
from copy import deepcopy
from datetime import datetime,timezone
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import secrets
import threading
import time

from .service import configure_workspace
from .executor_control import ExecutorConnectionError, ExecutorControl
from .executor_readiness import ExecutorNotReady, ExecutorReadiness
from .navigation_dispatch import NavigationPolicy, NavigationPort, build_step
from .phone_task_status import executor_observation, task_details

PROJECT='tianji'


def diagnostic_attempt(snapshot):
    state = snapshot.get('state')
    if state in ('idle', 'planning'):
        return None
    command = snapshot.get('open_command_id') or (
        snapshot.get('task_cancellation') or {}).get('abandoned_command_id')
    steps = snapshot.get('steps') or {}
    if command:
        attempts = [a for step in steps.values() for a in step.get('attempts', [])
                    if a.get('command_id') == command]
        return attempts[0] if len(attempts) == 1 else None
    if state in ('failed','running','verifying','succeeded','waiting_human'):
        attempts = steps.get(snapshot.get('phase'), {}).get('attempts') or []
        return attempts[-1] if attempts else None
    return None


class PhoneNavigationService:
    def __init__(self,root,config,port=None,vision=None,language=None):
        self.root=configure_workspace(root);self.config=deepcopy(config);self.worker=None;self.lock=threading.RLock()
        from .instructions import LanguagePlanner
        self.language=language or LanguagePlanner(config.get('language',config.get('vlm',{})))
        self.vision=vision
        if self.vision is None and config.get('vla_enabled') is True:
            from .vision import RealVision
            from brain.adapters.tianji_camera import TianjiHeadCamera
            self.vision=RealVision(TianjiHeadCamera(config['camera_url']),config['vlm'])
        self.port = port or NavigationPort(
            self.config, pair_vision=self.vision, pair_send=self.send_current_pair_grasp,
        )
        self.executor = ExecutorControl(
            self.root/'data/system/executor_mode.json', self.config, self.lock,
            status=self.status, worker_active=lambda: bool(self.worker and self.worker.is_alive()),
            navigation_status=lambda: self.port.navigation_status(),
            manipulation_status=lambda: self.port.manipulation_status(), audit=self.audit,
        )
        self.readiness = ExecutorReadiness(self.port, self.executor.public_status)
        if isinstance(self.port, NavigationPort):
            self.port.require_executors = self.readiness.require
            self.port.cancelled_before_dispatch = self.cancelled_before_dispatch
        self.logger=logging.getLogger('tianji.phone.'+str(self.root));self.logger.setLevel(logging.INFO);self.logger.propagate=False
        if not self.logger.handlers:
            handler=RotatingFileHandler(self.root/'logs/phone_gateway.jsonl',maxBytes=5*1024*1024,backupCount=5,encoding='utf-8')
            handler.setFormatter(logging.Formatter('%(message)s'));self.logger.addHandler(handler)
        from brain.kernel.runtime import TaskRuntime
        from brain.storage.tasks import KernelStore
        self.store=KernelStore(self.root/'data/tasks')
        self.runtime=TaskRuntime(self.store,self.port,policy=NavigationPolicy(),config={},package='tianji_phone_navigation',
            release_reader=lambda *_:dict(version_id='tianji.phone-navigation.v1',rules=[]),event_sink=self.event)
        self.sample_lock=threading.Lock();self.sample_at=0.;self.sample={}
        self.failure_sample = None
        loaded=self.runtime.snapshot()
        if loaded.get('task_id') and loaded.get('package')!='tianji_phone_navigation':raise ValueError('WRONG_LEDGER_NAMESPACE')
        self.audit('service_started',auto_dispatch=False,mode=config.get('mode','real'))

    def pair_dispatch_file(self, task_id, command_id=None):
        from hashlib import sha256
        folder=self.root/'data/dispatch'/sha256(task_id.encode()).hexdigest()
        return folder/('tracked' if command_id is None else sha256(command_id.encode()).hexdigest())

    def cancelled_before_dispatch(self, command_id, request):
        if not request.get('pair_grasp'):
            return None
        body=request['body'];task_id=body['task_id']
        with self.lock:
            state=self.runtime.snapshot()
            cancellation=state.get('task_cancellation') or {}
            if (state.get('task_id')!=task_id or state.get('state')!='cancelled'
                    or cancellation.get('abandoned_command_id')!=command_id
                    or body.get('command_id')!=command_id):
                return None
            path=self.pair_dispatch_file(task_id,command_id)
            if path.exists():
                proof=json.loads(path.read_text())
                if (proof.get('task_id')!=task_id or proof.get('command_id')!=command_id
                        or proof.get('state')!='legacy_absent_with_prior_live_hold'):
                    return None
            elif self.pair_dispatch_file(task_id).is_file():
                proof=dict(state='not_dispatched',task_id=task_id,command_id=command_id)
            else:
                return None
            return dict(command_id=command_id,terminal='cancelled',timed_out=False,started=False,
                        stopped=True,resources_released=True,evidence=dict(identity_ok=True,time_ok=True,
                        source='phone_pair_dispatch_gate',dispatch=proof))

    def send_current_pair_grasp(self, body, send):
        # Visual re-observation may take seconds. Serialize only the final POST
        # with Stop after verifying this exact task and command still own dispatch.
        with self.lock:
            state=self.runtime.snapshot()
            if (state.get('task_id')!=body['task_id'] or state.get('open_command_id')!=body['command_id']
                    or state.get('state')!='running' or state.get('control_request')
                    or self.executor.mode!='agent'):
                raise ValueError('PAIR_GRASP_NO_LONGER_AUTHORIZED')
            path=self.pair_dispatch_file(body['task_id'],body['command_id'])
            path.parent.mkdir(parents=True,exist_ok=True)
            # A missing receipt after this point remains uncertain. Persist the
            # outbound intent before any network write, under Stop's same lock.
            with path.open('x') as marker:
                json.dump(dict(state='outbound_intent',task_id=body['task_id'],
                               command_id=body['command_id']),marker)
                marker.flush()
                os.fsync(marker.fileno())
            return send()

    def audit(self,event,**fields):
        self.logger.info(json.dumps(dict(time=datetime.now(timezone.utc).isoformat(),project=PROJECT,event=event,**fields),ensure_ascii=False,default=str))
    def event(self,event,record):
        self.audit(event,task_id=record.get('task_id'),command_id=record.get('open_command_id'),
                   state=record.get('state'),phase=record.get('phase'),reason=record.get('blocked_reason'))
    def status(self):
        raw=self.runtime.snapshot();result=self.runtime.public_status()
        abandoned=(raw.get('task_cancellation')or{}).get('abandoned_command_id')
        result.update(project=PROJECT,instance='tianji-phone-navigation',goal=(raw.get('execution_target')or{}).get('goal'),
                      auto_dispatch=False,physical_execution=self.config.get('allow_real_dispatch') is True,
                      stop_confirmation='CONFIRMED' if raw.get('resources_cleared') is True else 'UNCONFIRMED' if abandoned else 'NO_REMOTE_COMMAND')
        result['vla_enabled']=self.config.get('vla_enabled') is True
        result['grasp_only']=self.config.get('grasp_only') is True
        result['task_kind']=(raw.get('execution_target')or{}).get('kind','navigation')
        result['cleanup_mode']=(raw.get('execution_target')or{}).get('cleanup_mode','single')
        result['instruction']=(raw.get('execution_target')or{}).get('text')
        result['interpretation']=raw.get('reasoning_explanation','')
        result.update(self.executor.public_status())
        attempt = diagnostic_attempt(raw)
        result['task_detail'] = task_details(raw, attempt)
        sample = self.failure_sample
        if attempt and sample and sample[0] == (raw['task_id'], attempt.get('command_id')):
            result['executor_observation'] = deepcopy(sample[1])
            if raw.get('state') in ('failed','recovery_required','cancelled'):
                result['failure_diagnostic'] = deepcopy(sample[1])
        return result
    def publish_instruction(self,body):
        allowed={'project','task_id','text','initial_waypoint'}
        if not isinstance(body,dict) or set(body)!=allowed or body['project']!=PROJECT:raise ValueError('EXACT_TIANJI_INSTRUCTION_REQUIRED')
        if not isinstance(body['task_id'],str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}',body['task_id']):raise ValueError('INVALID_TASK_ID')
        if not isinstance(body['text'],str) or not body['text'].strip() or len(body['text'])>4096:raise ValueError('INVALID_INSTRUCTION_TEXT')
        if body['initial_waypoint'] is not None and (type(body['initial_waypoint']) is not int or body['initial_waypoint']!=2):raise ValueError('INVALID_INITIAL_WAYPOINT')
        original=dict(deepcopy(body),kind='instruction')
        with self.lock:
            old=self.runtime.snapshot()
            if old.get('task_id')==body['task_id']:
                if old.get('execution_target')!=original:raise ValueError('TASK_ID_CONFLICT')
                return dict(accepted=True,replayed=True,status=self.status())
            if any(row.get('task_id')==body['task_id'] for row in self.store.read_events()):raise ValueError('HISTORICAL_TASK_ID_MUST_NOT_BE_REPLAYED')
            if self.worker and self.worker.is_alive():raise ValueError('TASK_BUSY')
            self.runtime.open_task(body['task_id'],task_desc=body['text'],planning=True,
                execution_backend='tianji_phone_navigation',execution_target=original,reflection_enabled=False,
                origin=dict(entry='tianji_gui_language'))
            def plan():
                from .instructions import validate_interpretation,InterpretedSteps
                from .workflow import build_steps
                value=validate_interpretation(self.language.interpret(body['text'],initial_waypoint=body['initial_waypoint']))
                folder=self.root/'data/evidence'/body['task_id'];folder.mkdir(parents=True,exist_ok=True)
                (folder/'language_plan.json').write_text(json.dumps(value,ensure_ascii=False,indent=2))
                # A cancelled planner must not observe/dispatch the next operation.
                if self.runtime.snapshot().get('control_request')=='cancel':raise ValueError('TASK_CANCELLED_DURING_LANGUAGE_PLANNING')
                if value['kind']=='clarify':raise ValueError('请补充指令：'+value['reason'])
                if value['kind']=='navigate':
                    self.require_navigation_transition()
                    self.readiness.require('navigation')
                    return InterpretedSteps([build_step(value['goal'],self.port.graph())],value['reason'])
                if self.config.get('grasp_only') is True:
                    raise ValueError('当前部署为只抓取，请使用手机网关的单目标或双目标抓取')
                if body['initial_waypoint']!=2:raise ValueError('请先到2号位，并勾选“当前已在2号桌边”，再提交清理指令')
                if self.config.get('vla_enabled') is not True or self.vision is None:raise ValueError('VLA_NOT_CONFIGURED')
                self.readiness.require('navigation', 'vla')
                request=dict(task_id=body['task_id'],task='清理桌面（天机）',initial_waypoint=2,
                    object_description=value['object_description'],leave_untouched=value['leave_untouched'])
                try:selection,image=self.vision.observe(request,datetime.now(timezone.utc).isoformat())
                except Exception:
                    observed=getattr(self.vision,'last_observation',None)
                    if observed:(folder/'selection_rejected.json').write_text(json.dumps(observed,ensure_ascii=False,indent=2))
                    image=getattr(self.vision,'last_image',None)
                    if image:(folder/'source_head.jpg').write_bytes(image)
                    raise
                self.port.preflight(selection)
                steps=build_steps(request,selection,self.port.graph())
                self.readiness.require('navigation', 'vla')
                (folder/'selection.json').write_text(json.dumps(selection,ensure_ascii=False,indent=2))
                if image:(folder/'source_head.jpg').write_bytes(image)
                return InterpretedSteps(steps,'已收到GUI“当前已在2号桌边”的声明；按目标画面左右选臂抓取，导航到3号桶位后同臂投放。')
            def execute():
                try:self.runtime.plan(plan);self.runtime.drive()
                except Exception as exc:
                    self.runtime.fail_closed(str(exc));self.audit('worker_error',task_id=body['task_id'],error=str(exc))
            self.worker=threading.Thread(target=execute,name='tianji-language-runtime',daemon=True);self.worker.start()
            return dict(accepted=True,replayed=False,status=self.status())

    def instruction_status(self,task_id):
        if not isinstance(task_id,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}',task_id):raise ValueError('INVALID_TASK_ID')
        if self.runtime.snapshot().get('task_id')==task_id:return self.status()
        # Same original ledger, read-only historical query; never replay work.
        records=[x for x in self.store.read_events() if x.get('task_id')==task_id]
        if not records:raise ValueError('TASK_NOT_FOUND_OR_NOT_CURRENT')
        last=records[-1];terminal=last.get('state') in ('succeeded','failed','cancelled')
        return dict(project=PROJECT,task_id=task_id,historical=True,state=last.get('state'),
            phase=last.get('phase'),terminal=terminal,blocks_new_motion=not terminal,
            stop_confirmation='UNKNOWN',detail='历史事件摘要；不代表当前设备状态')
    def require_navigation_transition(self):
        if self.executor.home_request_id or self.executor.executor_release_in_progress:
            raise ValueError('VLA_HANDOFF_IN_PROGRESS')

    def publish(self,body):
        if not isinstance(body,dict) or set(body)!={'project','task_id','goal'} or body['project']!=PROJECT:
            raise ValueError('EXACT_TIANJI_NAVIGATION_REQUEST_REQUIRED')
        if type(body['goal']) is not int or body['goal'] not in (1,2,3):raise ValueError('INVALID_TARGET')
        if not isinstance(body['task_id'],str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}',body['task_id']):raise ValueError('INVALID_TASK_ID')
        if self.runtime.snapshot().get('task_id') != body['task_id']:
            self.require_navigation_transition()
            self.readiness.require('navigation')
        with self.lock:
            old=self.runtime.snapshot()
            if old.get('task_id')==body['task_id']:
                if old.get('execution_target')!=body:raise ValueError('TASK_ID_CONFLICT')
                return dict(accepted=True,replayed=True,status=self.status())
            self.require_navigation_transition()
            if any(row.get('task_id')==body['task_id'] for row in self.store.read_events()):raise ValueError('HISTORICAL_TASK_ID_MUST_NOT_BE_REPLAYED')
            if self.worker and self.worker.is_alive():raise ValueError('TASK_BUSY')
            self.runtime.open_task(body['task_id'],task_desc='天机导航到'+str(body['goal'])+'号位',planning=True,
                execution_backend='tianji_phone_navigation',execution_target=deepcopy(body),reflection_enabled=False,
                origin=dict(entry='tianji_phone_gateway'))
            def execute():
                try:
                    self.runtime.plan(lambda:[build_step(body['goal'],self.port.graph())])
                    self.runtime.drive()
                except Exception as exc:
                    self.runtime.fail_closed(str(exc));self.audit('worker_error',task_id=body['task_id'],error=str(exc))
            self.worker=threading.Thread(target=execute,name='tianji-phone-runtime',daemon=True);self.worker.start()
            return dict(accepted=True,replayed=False,status=self.status())
    def publish_cleanup(self,body):
        if self.config.get('vla_enabled') is not True or self.vision is None:raise ValueError('VLA_NOT_CONFIGURED')
        if not isinstance(body,dict) or body.get('project')!=PROJECT:raise ValueError('EXACT_TIANJI_PROJECT_REQUIRED')
        body=deepcopy(body);body.pop('project')
        cleanup_mode=body.pop('cleanup_mode','single')
        if cleanup_mode not in ('single','single_grasp','pair_grasp','pair_cleanup'):raise ValueError('INVALID_CLEANUP_MODE')
        if cleanup_mode == 'single' and self.config.get('grasp_only') is True:
            raise ValueError('当前部署为只抓取，投放流程暂不可用')
        if cleanup_mode=='pair_cleanup' and self.config.get('grasp_only') is True:
            raise ValueError('双目标清理暂不可用，当前执行端只支持抓取')
        if cleanup_mode in ('pair_grasp','pair_cleanup'):
            body['object_description']='the Luckin Coffee cup and the C’estbon bottle'
        from .service import CleanupService
        allowed_points=(2,3) if cleanup_mode=='pair_grasp' else (2,)
        body=CleanupService.validate(self,body,allowed_initial_waypoints=allowed_points)
        original=dict(body,project=PROJECT,kind='cleanup')
        if cleanup_mode!='single':original['cleanup_mode']=cleanup_mode
        required = ('navigation', 'vla') if cleanup_mode in ('single', 'pair_cleanup') else ('vla',)
        if self.runtime.snapshot().get('task_id') != body['task_id']:
            self.readiness.require(*required)
            if cleanup_mode=='pair_cleanup':
                self.port.preflight_pair_cleanup()
        with self.lock:
            old=self.runtime.snapshot()
            if old.get('task_id')==body['task_id']:
                if old.get('execution_target')!=original:raise ValueError('TASK_ID_CONFLICT')
                return dict(accepted=True,replayed=True,status=self.status())
            self.executor.require_agent()
            if any(row.get('task_id')==body['task_id'] for row in self.store.read_events()):raise ValueError('HISTORICAL_TASK_ID_MUST_NOT_BE_REPLAYED')
            if self.worker and self.worker.is_alive():raise ValueError('TASK_BUSY')
            self.runtime.open_task(body['task_id'],task_desc=body['task'],planning=True,
                execution_backend='tianji_phone_navigation',execution_target=original,reflection_enabled=False,
                origin=dict(entry='tianji_cleanup_api'))
            tracked=self.pair_dispatch_file(body['task_id'])
            tracked.parent.mkdir(parents=True,exist_ok=True)
            tracked.touch(exist_ok=False)
            accepted=datetime.now(timezone.utc).isoformat()
            def plan():
                from .workflow import build_steps
                folder=self.root/'data/evidence'/body['task_id'];folder.mkdir(parents=True,exist_ok=True)
                if cleanup_mode in ('single_grasp','pair_grasp','pair_cleanup'):
                    from .pair_grasp import PAIR_TARGETS, build_grasp_only_steps, build_pair_grasp_steps, build_pair_cleanup_steps
                    targets=PAIR_TARGETS if cleanup_mode!='single_grasp' else (('selected',body['object_description']),)
                    observed=[]
                    for key,target in targets:
                        if self.runtime.snapshot().get('control_request')=='cancel':
                            raise ValueError('TASK_CANCELLED_DURING_VISION')
                        selection,image=self.vision.observe(dict(body,object_description=target),accepted)
                        observed.append((key,target,selection))
                        (folder/f'pair-{key}.json').write_text(json.dumps(selection,ensure_ascii=False,indent=2))
                        if image:(folder/f'pair-{key}.jpg').write_bytes(image)
                    if cleanup_mode=='pair_cleanup':
                        steps=build_pair_cleanup_steps(observed,body['leave_untouched'],self.port.graph())
                        self.readiness.require(*required)
                        return steps
                    self.readiness.require(*required)
                    if cleanup_mode=='pair_grasp':
                        return build_pair_grasp_steps(observed,body['leave_untouched'],
                                                      initial_waypoint=body['initial_waypoint'])
                    return build_grasp_only_steps(observed,body['leave_untouched'])
                try:selection,image=self.vision.observe(body,accepted)
                except Exception:
                    observed=getattr(self.vision,'last_observation',None)
                    if observed:(folder/'selection_rejected.json').write_text(json.dumps(observed,ensure_ascii=False,indent=2))
                    image=getattr(self.vision,'last_image',None)
                    if image:(folder/'source_head.jpg').write_bytes(image)
                    raise
                self.port.preflight(selection)
                steps=build_steps(body,selection,self.port.graph())
                self.readiness.require(*required)
                (folder/'selection.json').write_text(json.dumps(selection,ensure_ascii=False,indent=2))
                if image:(folder/'source_head.jpg').write_bytes(image)
                self.audit('cleanup_selected',task_id=body['task_id'],arm=selection['arm'],
                    frame_id=selection['frame']['frame_id'],grasp_prompt=steps[0].navigation['prompt'],
                    dispose_prompt=steps[-1].navigation['prompt'])
                return steps
            def execute():
                try:self.runtime.plan(plan);self.runtime.drive()
                except Exception as exc:
                    self.runtime.fail_closed(str(exc));self.audit('worker_error',task_id=body['task_id'],error=str(exc))
            self.worker=threading.Thread(target=execute,name='tianji-cleanup-runtime',daemon=True);self.worker.start()
            return dict(accepted=True,replayed=False,status=self.status())
    def stop(self,body):
        if not isinstance(body,dict) or set(body)!={'project','task_id'} or body['project']!=PROJECT:raise ValueError('EXACT_TIANJI_STOP_REQUEST_REQUIRED')
        transition_stop = self.executor.stop_transition(body['task_id'])
        if transition_stop is not None:
            return transition_stop
        with self.lock:
            snapshot=self.runtime.snapshot()
            if body['task_id']!=snapshot.get('task_id'):
                ident=body['task_id']
                if not isinstance(ident,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}',ident):raise ValueError('TASK_ID_MISMATCH')
                if snapshot.get('task_id') and snapshot.get('state') not in ('succeeded','failed','cancelled'):raise ValueError('TASK_ID_MISMATCH')
                # Stop can race ahead of the goal POST. Record that identity as
                # cancelled in the SAME Runtime so a late POST cannot move it.
                self.runtime.open_task(ident,task_desc='停止先于导航请求到达',planning=True,
                    execution_backend='tianji_phone_navigation',execution_target=dict(project=PROJECT,task_id=ident,goal=None),
                    reflection_enabled=False,origin=dict(entry='tianji_phone_gateway_stop'))
                self.runtime.request_cancel()
                return dict(accepted=True,status=self.status())
            if not snapshot.get('task_id'):return dict(accepted=False,reason='NO_OWNED_TASK',status=self.status())
            if snapshot.get('state') in ('succeeded','failed'):
                return dict(accepted=False,reason='NO_ACTIVE_TASK',status=self.status())
            command=snapshot.get('open_command_id') or (snapshot.get('task_cancellation')or{}).get('abandoned_command_id')
            request=next((a['request'] for b in snapshot.get('steps',{}).values() for a in b.get('attempts',[]) if a.get('command_id')==command),None)
            self.runtime.request_cancel()
            if command and request:
                self.port.cancel(command,request)
                try:self.runtime.reconcile_cancelled_resources()
                except Exception as exc:self.audit('stop_unconfirmed',task_id=body['task_id'],error=str(exc))
            return dict(accepted=True,status=self.status())
    def reconcile_stop_once(self):
        raw=self.runtime.snapshot()
        if raw.get('state')=='cancelled' and raw.get('resources_cleared') is not True and (raw.get('task_cancellation')or{}).get('abandoned_command_id'):
            try:self.runtime.reconcile_cancelled_resources()
            except Exception:pass  # Remains unconfirmed; never resume/replay.
    def observe_failure_once(self):
        snapshot = self.runtime.snapshot()
        attempt = diagnostic_attempt(snapshot)
        if not attempt or not attempt.get('command_id') or not attempt.get('request'):
            return
        task_id, command_id = snapshot['task_id'], attempt['command_id']
        key = (task_id, command_id)
        now = time.monotonic()
        previous = self.failure_sample
        if previous and previous[0] == key:
            if previous[1] and previous[1].get('original_stop_confirmed') and snapshot.get('state') in ('failed','succeeded','cancelled'):
                return
            if now - previous[2] < 6:
                return
        detail = previous[1] if previous and previous[0] == key else None
        try:
            view = self.port.query(command_id, attempt['request'])
            observed = executor_observation(view, attempt, task_id)
            if observed:
                if not detail or observed.get('command_id'):
                    detail = observed
                elif observed['query_error']:
                    detail = dict(detail, **observed)
        except Exception as exc:
            detail = dict(detail or {}, query_error=str(exc)[:300])
        current = self.runtime.snapshot()
        current_attempt = diagnostic_attempt(current)
        if current.get('task_id') != task_id or not current_attempt or current_attempt.get('command_id') != command_id:
            return
        self.failure_sample = (key, detail, now)
        if (current.get('state') in ('failed','recovery_required') and detail and detail.get('message')
                and (not previous or previous[:2] != (key, detail))):
            self.audit('executor_failure_observed', task_id=task_id, phase=current.get('phase'),
                       reason=detail['message'], **detail)

    def monitor(self):
        with self.sample_lock:
            if time.monotonic()-self.sample_at>2:
                began=time.monotonic()
                try:
                    d=self.port.check();s=d['status'];graph=d['graph'];contract=graph['agent_navigation_contract']
                    self.sample=dict(online=True,health=d['health'],navigation_status=s,map_binding=contract['map_binding'],
                        targets=[dict(target_id=l['target_id'],goal_xyt=l['goal_xyt']) for l in contract['legs'] if l['target_id'] in ['office_waypoint_1','office_waypoint_2','office_waypoint_3']],
                        latency_ms=round((time.monotonic()-began)*1000),checked_at=datetime.now(timezone.utc).isoformat())
                except Exception as exc:self.sample=dict(online=False,error=str(exc),checked_at=datetime.now(timezone.utc).isoformat())
                if self.sample.get('online'):
                    task=self.status();command=task.get('control_command_id')
                    snapshot=self.runtime.snapshot()
                    attempts=[a for bucket in snapshot.get('steps',{}).values() for a in bucket.get('attempts',[]) if a.get('request',{}).get('skill')=='navigate' and a.get('command_id')]
                    if command not in [a['command_id']for a in attempts]:command=attempts[-1]['command_id']if attempts else None
                    if command and (task.get('phase') or '').startswith('NAVIGATE_') and hasattr(self.port,'preview'):
                        try:
                            preview=self.port.preview(command)
                            if preview and (preview.get('command_id')!=command or preview.get('task_id')!=task.get('task_id')):raise ValueError('PREVIEW_IDENTITY_MISMATCH')
                            self.sample['planning_preview']=preview
                        except Exception as exc:self.sample['planning_preview_error']=str(exc)
                vla=getattr(self.port,'manipulation_status',None)
                if callable(vla):self.sample['vla']=vla()
                self.sample_at=time.monotonic()
            return dict(project=PROJECT,instance='tianji-phone-navigation',task=self.status(),link=deepcopy(self.sample))
    def logs(self):
        path=self.root/'logs/phone_gateway.jsonl'
        if not path.exists():return []
        with path.open('rb') as f:
            f.seek(max(0,path.stat().st_size-65536));data=f.read().decode('utf-8',errors='replace')
        rows=[]
        for line in data.splitlines()[-150:]:
            try:rows.append(json.loads(line))
            except ValueError:pass
        return rows


def create_app(service,token,monitor_token):
    from flask import Flask,request,jsonify,send_from_directory
    app=Flask('tianji-phone-navigation');app.config['MAX_CONTENT_LENGTH']=4096
    assets=Path(__file__).parent/'phone_assets'
    @app.before_request
    def auth():
        if request.path in ('/','/health') or request.path.startswith('/assets/'):return None
        auth=request.headers.get('Authorization','')
        write=secrets.compare_digest(auth,'Bearer '+token)
        read=secrets.compare_digest(auth,'Bearer '+monitor_token)
        if not write and not (request.method=='GET' and read):return jsonify(error='UNAUTHORIZED',project=PROJECT),401
        if request.method=='POST':
            if request.headers.get('X-Project')!=PROJECT:return jsonify(error='WRONG_PROJECT',project=PROJECT),403
            origin=request.headers.get('Origin')
            if origin and origin!=request.host_url.rstrip('/'):return jsonify(error='CROSS_ORIGIN_DENIED'),403
    @app.after_request
    def secure(response):
        response.headers['Cache-Control']='no-store'
        response.headers['Content-Security-Policy']="default-src 'self'; script-src 'self'; style-src 'self'; frame-ancestors 'none'"
        response.headers['X-Content-Type-Options']='nosniff';return response
    @app.errorhandler(Exception)
    def error(exc):
        from werkzeug.exceptions import HTTPException
        code=exc.code if isinstance(exc,HTTPException) else 409
        details=dict(project=PROJECT,error=str(exc),accepted=False)
        if isinstance(exc, (ExecutorConnectionError, ExecutorNotReady)):
            details['code']=exc.code
        service.audit('http_error',path=request.path,error=str(exc),reason=details.get('code'))
        return jsonify(details),code
    @app.get('/')
    def page():return send_from_directory(assets,'index.html')
    @app.get('/assets/<path:name>')
    def asset(name):return send_from_directory(assets,name)
    @app.get('/health')
    def health():return jsonify(project=PROJECT,instance='tianji-phone-navigation',status='ok',auto_dispatch=False)
    @app.get('/api/status')
    def status():return jsonify(service.status())
    @app.get('/api/executors/<executor>')
    def executor_status(executor):
        return jsonify(project=PROJECT, executor=executor, **service.readiness.get(executor))
    @app.get('/api/monitor')
    def monitor():return jsonify(service.monitor())
    @app.get('/api/logs')
    def logs():return jsonify(project=PROJECT,rows=service.logs())
    @app.post('/api/navigation')
    def navigate():return jsonify(service.publish(request.get_json()))
    @app.post('/api/stop')
    def stop():return jsonify(service.stop(request.get_json()))
    @app.post('/api/cleanup')
    def cleanup():return jsonify(service.publish_cleanup(request.get_json()))
    @app.post('/api/instructions')
    def instruction():return jsonify(service.publish_instruction(request.get_json()))
    @app.post('/api/executor-mode')
    def executor_mode():return jsonify(service.executor.set_mode(request.get_json()))
    @app.get('/api/executor/policy')
    def vla_policy():return jsonify(service.executor.policy())
    @app.post('/api/executor/policy')
    def apply_vla_policy():
        body = request.get_json()
        if not isinstance(body, dict):
            raise ValueError('INVALID_POLICY_SELECTION')
        return jsonify(service.executor.policy(body))
    @app.get('/api/executor/gui-rtc')
    def gui_rtc_status():return jsonify(service.executor.gui_rtc('status'))
    @app.post('/api/executor/gui-rtc/start')
    def gui_rtc_start():return jsonify(service.executor.gui_rtc('start',request.get_json()))
    @app.post('/api/executor/gui-rtc/stop')
    def gui_rtc_stop():return jsonify(service.executor.gui_rtc('stop',request.get_json()))
    @app.post('/api/executor/connect')
    def executor_connect():return jsonify(service.executor.connect(request.get_json()))
    @app.post('/api/executor/release')
    def executor_release():return jsonify(service.executor.release(request.get_json()))
    @app.post('/api/executor/home')
    def executor_home():return jsonify(service.executor.home(request.get_json()))
    @app.get('/api/tasks/<task_id>')
    def task_status(task_id):return jsonify(service.instruction_status(task_id))
    @app.get('/api/sops')
    def sops():return jsonify(project=PROJECT,natural_language=dict(enabled=True,intents=['navigate','cleanup']),sops=[dict(id='tianji.cleanup.short_2to3',
        configured=service.config.get('vla_enabled') is True,
        steps=['GRASP_AT_2','NAVIGATE_TO_3','DISPOSE_AT_3'],
        completion_source='robot_vla_hil_serl',additional_agent_visual_verification=False,
        default_post_success_action='hold')])
    return app


def private_secret(path):
    if not path.exists():
        fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'w') as f:f.write(secrets.token_urlsafe(24)+'\n')
    if path.is_symlink() or path.stat().st_mode&0o077:raise ValueError('PRIVATE_TOKEN_FILE_REQUIRED')
    value=path.read_text().strip()
    if len(value)<24 or any(c.isspace() for c in value):raise ValueError('INVALID_PRIVATE_TOKEN')
    return value


def main():
    p=argparse.ArgumentParser();p.add_argument('--workspace',type=Path,required=True);p.add_argument('--config',type=Path,required=True)
    p.add_argument('--bind',default='192.168.31.144');p.add_argument('--port',type=int,default=15001);a=p.parse_args()
    if a.bind!='192.168.31.144' or a.port!=15001:raise ValueError('DEDICATED_TIANJI_PHONE_BIND_REQUIRED')
    root=configure_workspace(a.workspace)
    if not a.config.resolve().is_relative_to(root):raise ValueError('ISOLATED_CONFIG_REQUIRED')
    config=json.loads(a.config.read_text())
    if config.get('mode')!='real' or config.get('project')!=PROJECT:raise ValueError('EXPLICIT_TIANJI_REAL_CONFIG_REQUIRED')
    os.environ['TIANJI_PHONE_NAV_TOKEN']=(root/'config/jetson_nav_token').read_text().strip()
    if config.get('vla_enabled') is True:
        os.environ['TIANJI_VLA_TOKEN']=(root/'config/jetson_vla_token').read_text().strip()
        os.environ['TIANJI_VLM_TOKEN']=(root/'config/vlm_token').read_text().strip()
    service=PhoneNavigationService(root,config)
    app=create_app(service,private_secret(root/'config/phone_api_token'),private_secret(root/'config/monitor_api_token'))
    from werkzeug.serving import make_server
    server=make_server(a.bind,a.port,app,threaded=True)
    def observer():
        while True:
            time.sleep(2)
            service.reconcile_stop_once()
            service.observe_failure_once()
            try:
                service.executor.reconcile_home()
            except (ValueError, OSError):
                pass  # The original request remains available for Stop.

    threading.Thread(target=observer,name='tianji-stop-receipt-observer',daemon=True).start()
    # Startup restores the ledger only. Closing the UI/SSH does not stop this service.
    server.serve_forever()


if __name__=='__main__':main()
