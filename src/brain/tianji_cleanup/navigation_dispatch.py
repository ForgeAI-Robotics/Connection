"""Navigation planning requests and dispatch for the Tianji phone Runtime."""
from copy import deepcopy

from .workflow import ShortPolicy

class NavigationPolicy:
    def phases(self,name):return []
    def physical(self,kind):return kind in ('navigate','grasp_trash','dispose_trash')
    def enabled(self,step,config):return self.physical(step.kind)
    def object_id(self,step):return step.object_id
    def recovery_mode(self,name):return 'disabled'
    def effects(self,step,*,final):return ShortPolicy().effects(step,final=final)
    def request(self,step,task_id,command_id,last_command):
        if 'selection' in step.navigation:
            request = ShortPolicy().request(step, task_id, command_id, last_command)
            request['dispatch_scope'] = 'pair_grasp' if request.get('pair_grasp') else 'cleanup'
            if step.navigation.get('moving_vla') is True:
                request['moving_vla'] = True
            return request
        from brain.skills.tianji_navigation import navigation_request
        leg=step.navigation['leg']
        body=navigation_request(task_id,command_id,target_id=leg['target_id'],goal_xyt=leg['goal_xyt'],
             route_phase=leg.get('route_phase',''),leg_index=leg['leg_index'],motion_mode=leg['motion_mode'])
        return dict(skill='navigate',task_id=task_id,step_id=step.step_id,deadline_sec=900,poll_interval_sec=.5,
                    body=body,dispatch_scope='navigation',map_binding=deepcopy(step.navigation['map_binding']))


class NavigationPort:
    contract_version='fq/reception-lan/v1'
    requires_authoritative_handoff=False
    def __init__(self, config, *, pair_vision, pair_send):
        from brain.adapters.tianji_navigation import TianjiNavigationAdapter
        if config.get('nav_url')!='http://192.168.31.150:18769':raise ValueError('ONLY_TIANJI_JETSON_ALLOWED')
        self.adapter=TianjiNavigationAdapter(config['nav_url'],token_env='TIANJI_PHONE_NAV_TOKEN',
            allow_motion=config.get('allow_real_dispatch') is True,request_timeout_sec=12)
        self.require_executors = None
        self.cancelled_before_dispatch = None
        self.pair_vision = pair_vision
        self.pair_send = pair_send
        self.cleanup=None
        if config.get('vla_enabled') is True:
            if config.get('vla_url')!='http://192.168.31.150:8095':raise ValueError('ONLY_TIANJI_VLA_ALLOWED')
            from .ports import RealPorts
            self.cleanup=RealPorts(config, navigation=self.adapter)
    @property
    def gate_open(self):return self.adapter.gate_open
    def check(self):return self.adapter.check()
    def navigation_status(self):return self.adapter.navigation_status()
    def graph(self):return self.check()['graph']
    def preview(self,command_id):return self.adapter.dream.command(command_id).get('planning_preview')
    @staticmethod
    def _dispatch_scope(request):
        scope = request.get('dispatch_scope')
        if scope is None:
            # Earlier Runtime ledgers retain their original command envelope.
            if request.get('pair_grasp'):
                return 'pair_grasp'
            if 'waypoint_snapshot' in request:
                return 'cleanup'
            return 'navigation'
        if scope not in {'navigation', 'cleanup', 'pair_grasp'}:
            raise ValueError('INVALID_TIANJI_DISPATCH_SCOPE')
        return scope

    def _port(self, request):
        if self._dispatch_scope(request) == 'navigation':
            return self.adapter
        if self.cleanup is None:
            raise ValueError('VLA_NOT_CONFIGURED')
        return self.cleanup

    def submit(self, command_id, request):
        scope = self._dispatch_scope(request)
        port = self._port(request)
        if self.require_executors is None:
            raise ValueError('EXECUTOR_READINESS_NOT_CONFIGURED')
        if request['skill'] == 'navigate':
            self.require_executors('navigation')
        elif request['skill'] == 'grasp_trash' and request.get('moving_vla') is True:
            self.require_executors('navigation', 'vla')
        else:
            self.require_executors('vla')
        if scope == 'pair_grasp':
            return port.submit_pair(command_id, request, self.pair_vision, self.pair_send)
        if scope == 'navigation':
            binding = self.graph()['agent_navigation_contract']['map_binding']
            if binding != request['map_binding']:
                raise ValueError('NAVIGATION_MAP_CHANGED')
        return port.submit(command_id, request)

    def wait(self,cid,request):return self._port(request).wait(cid,request)
    def query(self,cid,request):
        if self.cancelled_before_dispatch is not None:
            proof=self.cancelled_before_dispatch(cid,request)
            if proof is not None:return proof
        return self._port(request).query(cid,request)
    def cancel(self,cid,request):
        if self.cancelled_before_dispatch is not None:
            proof=self.cancelled_before_dispatch(cid,request)
            if proof is not None:return dict(accepted=True,completed=True,**proof)
        return self._port(request).cancel(cid,request)
    def preflight(self,selection):
        if self.cleanup is None:raise ValueError('VLA_NOT_CONFIGURED')
        return self.cleanup.preflight(selection)
    def preflight_pair_cleanup(self):
        if self.cleanup is None:raise ValueError('VLA_NOT_CONFIGURED')
        self.cleanup.preflight_pair_cleanup()
    def manipulation_status(self):
        if self.cleanup is None:return dict(online=False,configured=False)
        try:
            data=self.cleanup.grasp.check()
            return dict(online=True,configured=True,health=data['health'],
                capabilities=data['capabilities'],control_status=data['control_status'])
        except Exception as exc:return dict(online=False,configured=True,error=str(exc))
    def handoff_with_context(self,context):
        if self.cleanup is None:return dict(available=True,confirmed=False)
        return self.cleanup.handoff_with_context(context)


def build_step(goal,graph):
    from contracts.steps import StepSpec
    contract=graph['agent_navigation_contract'];binding=contract['map_binding']
    if binding.get('scene')!='office':raise ValueError('OFFICE_MAP_REQUIRED')
    legs={x['target_id']:x for x in contract['legs']}
    if not all('office_waypoint_'+str(n) in legs for n in (1,2,3)):raise ValueError('THREE_OFFICE_TARGETS_REQUIRED')
    leg=deepcopy(legs['office_waypoint_'+str(goal)])
    return StepSpec('NAVIGATE_TO_'+str(goal),'navigate',prefix='tianji-phone-nav',display_name='天机导航到'+str(goal)+'号位',
        requires_gate=True,deadline_sec=900,navigation=dict(leg=leg,map_binding=deepcopy(binding)))
