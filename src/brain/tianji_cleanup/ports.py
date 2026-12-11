"""Existing Tianji transports; no G1 endpoints or alternate physical loop."""
from copy import deepcopy
from datetime import datetime,timezone
import math
from brain.adapters.tianji_navigation import TianjiNavigationAdapter
from brain.adapters.tianji_manipulation import TianjiManipulationAdapter
from contracts.tasks import CONTRACT_VERSION
from contracts.vla import machine_id
from contracts.tianji_manipulation import timestamp,effect_time_status,IDENTITY_FIELDS


class DisposeActionAdapter(TianjiManipulationAdapter):
    """Only the isolated short SOP skips disposal EFFECT verification."""
    def _view(self,command_id,raw,body):
        if body['operation']!='dispose_trash':return super()._view(command_id,raw,body)
        from brain.adapters.execution import _unconfirmed
        if not isinstance(raw,dict):return _unconfirmed(command_id,'invalid_dispose_receipt')
        result=raw.get('result') or {};state=raw.get('state');terminal=state if state in ('succeeded','failed','cancelled') else ''
        identity=all(raw.get(k)==body[k] for k in IDENTITY_FIELDS) and raw.get('prompt')==body.get('prompt')
        scope=(raw.get('simulated') is True and raw.get('physical_execution') is False) if self.offline else not (raw.get('simulated') is True or raw.get('physical_execution') is False)
        started=timestamp(raw.get('started_at'))
        timing=effect_time_status(raw,require_observed=False)
        time_ok=timing['valid']
        stopped=all(result.get(k) is True for k in ('policy_stopped','publisher_stopped','action_port_released'))
        identity=identity and machine_id(raw.get('run_id')) and isinstance(raw.get('event_id'),str) and bool(raw['event_id'])
        if not identity or not scope or raw.get('execution_mode')!='direct' or result.get('execution_mode')!='direct':return _unconfirmed(command_id,'dispose_identity_scope_mismatch',raw=raw)
        return dict(command_id=command_id,terminal=terminal,timed_out=False,started=bool(started),stopped=stopped,resources_released=stopped,raw=deepcopy(raw),
                    evidence=dict(identity_ok=identity,time_ok=time_ok,effect_time=timing,
                                  verification_reason='VERIFIED' if terminal=='succeeded' and stopped and time_ok else timing['reason'] if not time_ok else 'STOP_EVIDENCE_INCOMPLETE',
                                  supports=terminal=='succeeded' and stopped and time_ok,
                                  contradicts=terminal in ('failed','cancelled'),grade='action',effect='dispose_action_ended',
                                  disposal_effect_evaluated=False,simulated=self.offline,physical_execution=not self.offline))


class RealPorts:
    contract_version=CONTRACT_VERSION
    requires_authoritative_handoff=False
    def __init__(self, config, *, navigation=None):
        self.config = config
        self.nav = navigation if navigation is not None else TianjiNavigationAdapter(
            config['nav_url'], token_env=config.get('nav_token_env', 'TIANJI_NAV_TOKEN'),
            allow_motion=config.get('allow_real_dispatch') is True,
        )
        self.grasp=TianjiManipulationAdapter(config['vla_url'],allow_motion=config.get('allow_real_dispatch') is True)
        self.dispose=DisposeActionAdapter(config['vla_url'],allow_motion=config.get('allow_real_dispatch') is True)
    @property
    def gate_open(self):return self.config.get('allow_real_dispatch') is True
    def graph(self):return self.nav.check()['graph']
    def preflight(self,selection):
        caps=self.grasp.check()['capabilities']['operations']
        for operation in ('grasp_trash','dispose_trash'):
            spec=caps.get(operation) or {}
            if spec.get('configured') is not True or selection['arm'] not in spec.get('arms',[]):raise ValueError('SELECTED_ARM_OPERATION_UNAVAILABLE:'+operation)
            if self.config.get('require_hil_serl',False) and spec.get('completion')!='hil_serl':
                raise ValueError('AUTOMATIC_CLASSIFIER_UNAVAILABLE:'+operation)
    def preflight_pair_cleanup(self):
        caps = self.grasp.check()['capabilities']
        if caps.get('pair_cleanup') is not True:
            raise ValueError('PAIR_CLEANUP_EXECUTOR_UNAVAILABLE')
        for operation, executor in (('grasp_trash','lerobot_rtc'),('dispose_trash','serial')):
            spec = caps.get('operations',{}).get(operation) or {}
            if (spec.get('configured') is not True or spec.get('executor_client') != executor
                    or not {'left','right'}.issubset(spec.get('arms',[]))
                    or spec.get('completion') != 'hil_serl'):
                raise ValueError('PAIR_CLEANUP_POLICY_UNAVAILABLE:'+operation)

    def _check_pair_hold(self, request):
        status = self.grasp.vla.control_status()
        held = status.get('holding_by_arm')
        expected = request['pair_hold']
        if (status.get('controller_hold_alive') is not True or status.get('active_command_id')
                or not isinstance(held, dict) or set(held) != set(expected)
                or any(held[arm].get('task_id') != request['task_id']
                       or held[arm].get('object_id') != object_id
                       for arm, object_id in expected.items())):
            raise ValueError('PAIR_CLEANUP_HOLD_UNCONFIRMED')

    def _port(self,request):return self.nav if request['skill']=='navigate' else self.dispose if request['skill']=='dispose_trash' else self.grasp
    def _validate_map(self,request):
        current=self.graph()['agent_navigation_contract'];snapshot=request['waypoint_snapshot']
        if current['map_binding']!=snapshot['map_binding']:raise ValueError('TASK_MAP_BINDING_CHANGED')
        legs={v['target_id']:v for v in current['legs']}
        if any(legs.get('office_waypoint_'+str(n))!=snapshot['point_'+str(n)] for n in (2,3)):raise ValueError('TASK_WAYPOINT_CHANGED')
    def submit(self,command_id,request):
        if not self.gate_open:raise ValueError('REAL_DISPATCH_DISABLED')
        self._validate_map(request)
        if 'pair_hold' in request:
            self._check_pair_hold(request)
        if request['skill']=='grasp_trash':
            stamp=timestamp(request['selection']['frame']['captured_at'])
            if not stamp or not 0<=(datetime.now(timezone.utc)-stamp).total_seconds()<=15:raise ValueError('SELECTION_FRAME_EXPIRED')
        return self._port(request).submit(command_id,request)
    def submit_pair(self,command_id,request,vision,send):
        if not self.gate_open:raise ValueError('REAL_DISPATCH_DISABLED')
        if vision is None:raise ValueError('TIANJI_VLM_NOT_CONFIGURED')
        body=request['body']
        checked=self.grasp.check()
        status=checked['control_status'];caps=checked['capabilities']
        if caps.get('pair_grasp') is not True or not status.get('ready') or status.get('active_command_id'):
            raise ValueError('PAIR_GRASP_EXECUTOR_NOT_READY')
        held=status.get('holding_by_arm')
        if not isinstance(held,dict):raise ValueError('PAIR_GRASP_HOLDING_STATE_UNAVAILABLE')
        prior=request['prior_object']
        other='left' if body['arm']=='right' else 'right'
        if prior:
            first=held.get(other) or {}
            if (set(held)!={other} or not status.get('controller_hold_alive')
                    or first.get('task_id')!=body['task_id'] or first.get('object_id')!=prior
                    or first.get('target_area')!=body['target_area']):
                raise ValueError('PAIR_GRASP_FIRST_HOLD_UNCONFIRMED')
        elif held or status.get('holding_now') not in (None,'UNKNOWN'):
            raise ValueError('PAIR_GRASP_REQUIRES_EMPTY_START')
        fresh,_=vision.observe(dict(object_description=request['target'],
                                    leave_untouched=request['leave_untouched']),
                              datetime.now(timezone.utc).isoformat())
        if fresh['arm']!=body['arm']:
            raise ValueError('PAIR_GRASP_TARGET_CHANGED_SIDE')
        return send(body,lambda:self.grasp.submit(command_id,request))
    def wait(self,command_id,request):return self._port(request).wait(command_id,request)
    def query(self,command_id,request):return self._port(request).query(command_id,request)
    def cancel(self,command_id,request):return self._port(request).cancel(command_id,request)
    def handoff_with_context(self,context):
        cid,request=context.get('source_command_id'),context.get('source_request')
        if not cid or not request:return dict(available=True,confirmed=False,reason='original_command_missing')
        viewed=self.query(cid,request)
        ok=viewed.get('terminal')=='succeeded' and viewed.get('stopped') is True and viewed.get('evidence',{}).get('supports') is True
        if context['kind']=='tianji_grasp_to_nav':
            status=self.grasp.vla.control_status();raw=viewed.get('raw') or {}
            ok=ok and status.get('controller_hold_alive') is True and status.get('holding_now')==request['body']['object_id'] and status.get('controller_session_id')==raw.get('controller_session_id')
        return dict(available=True,confirmed=bool(ok),reason='original_success_and_stop' if ok else 'handoff_unconfirmed',source_observation=viewed)


class FixturePorts:
    """Nonphysical receipt fixture only. Runtime remains the task-state owner."""
    contract_version=CONTRACT_VERSION
    requires_authoritative_handoff=False
    gate_open=True
    def __init__(self,config):self.receipts={};self.calls=[];self.config=config
    def graph(self):return deepcopy(self.config['fixture_graph'])
    def navigation_status(self):
        return dict(motion_enabled=True, motion_ready=True, motion_blockers=[], active_command_id=None)
    def manipulation_status(self):
        return dict(online=True, control_status=dict(ready=True, blockers=[], active_command_id=None))
    def preflight(self,selection):pass
    def handoff_with_context(self,context):
        viewed=self.query(context.get('source_command_id'),context.get('source_request'))
        return dict(available=True,confirmed=viewed.get('terminal')=='succeeded' and viewed.get('stopped') is True)
    def submit(self,command_id,request):
        if command_id not in self.receipts:
            self.calls.append(deepcopy(request));kind=request['skill'];fault=self.config.get('fixture_fault','')
            stopped=fault!=kind+'_stop_unknown';supports=fault!=kind+'_failure'
            self.receipts[command_id]=dict(command_id=command_id,terminal='succeeded' if supports else 'failed',started=True,stopped=stopped,resources_released=stopped,
                raw=dict(simulated=True,physical_execution=False,disposal_effect='not_evaluated' if kind=='dispose_trash' else None),
                evidence=dict(identity_ok=True,time_ok=True,supports=supports and stopped,contradicts=not supports,grade='object' if kind=='grasp_trash' else 'action',simulated=True,physical_execution=False,disposal_effect_evaluated=False))
        return dict(accepted=True,command_id=command_id,simulated=True,physical_execution=False)
    def query(self,command_id,request):
        return deepcopy(self.receipts.get(command_id,dict(command_id=command_id,terminal='',stopped=False,resources_released=False,error='fixture receipt unavailable after restart; never replay',evidence={})))
    def wait(self,command_id,request):return self.query(command_id,request)
    def cancel(self,command_id,request):
        if command_id in self.receipts:self.receipts[command_id].update(terminal='cancelled',stopped=True,resources_released=True)
        return dict(accepted=command_id in self.receipts,command_id=command_id,physical_execution=False)
