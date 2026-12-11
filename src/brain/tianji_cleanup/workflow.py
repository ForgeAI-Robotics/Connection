"""Deterministic short plan; original three navigation points remain unchanged."""
from copy import deepcopy
from contracts.steps import StepSpec
from contracts.tasks import CONTRACT_VERSION
from brain.skills.tianji_navigation import navigation_request
from brain.skills.tianji_manipulation import manipulation_request


def office_waypoint_snapshot(graph):
    contract=graph['agent_navigation_contract'];binding=contract['map_binding']
    if binding.get('scene')!='office':raise ValueError('OFFICE_MAP_REQUIRED')
    legs={row['target_id']:row for row in contract['legs']}
    if not {'office_waypoint_2','office_waypoint_3'}<=legs.keys():raise ValueError('ORIGINAL_POINTS_2_3_REQUIRED')
    return dict(map_binding=deepcopy(binding),point_2=deepcopy(legs['office_waypoint_2']),point_3=deepcopy(legs['office_waypoint_3']))


def build_steps(request,selection,graph):
    snapshot=office_waypoint_snapshot(graph)
    arm=selection['arm'];target=request['object_description'];untouched=request.get('leave_untouched',[])
    suffix=(' Leave '+', '.join(untouched)+' untouched.') if untouched else ''
    from .pair_grasp import PAIR_TARGETS
    action = 'pick up' if target in dict(PAIR_TARGETS).values() else 'grasp and lift'
    grasp=f'Use the {arm} arm to {action} {target}.'+suffix
    dispose=f'Use the {arm} arm to throw {target} into the trash bin.'+suffix
    common=dict(selection=deepcopy(selection),waypoint_snapshot=snapshot,initial_position_source='USER_DECLARED_POINT_2')
    return [
        StepSpec('GRASP_AT_2','grasp_trash',prefix='tianji-grasp',display_name='2号位：按目标画面左右选择同侧臂抓取',object_id='selected_cup',target_area='office_waypoint_2',requires_object_evidence=True,requires_gate=True,deadline_sec=300,
                 navigation=dict(common,arm=arm,prompt=grasp,moving_vla=True)),
        StepSpec('NAVIGATE_TO_3','navigate',prefix='tianji-nav',display_name='导航到原3号位',object_id='selected_cup',required_holding='selected_cup',requires_gate=True,deadline_sec=900,
                 handoff_before='tianji_grasp_to_nav',navigation=dict(common,leg=deepcopy(snapshot['point_3']))),
        StepSpec('DISPOSE_AT_3','dispose_trash',prefix='tianji-dispose',display_name='3号位：同臂投放，仅确认动作结束',object_id='selected_cup',target_area='office_waypoint_3',required_holding='selected_cup',requires_gate=True,requires_object_evidence=False,deadline_sec=300,
                 handoff_before='tianji_nav_to_dispose',navigation=dict(common,arm=arm,prompt=dispose))]


class ShortPolicy:
    def phases(self,name):
        if name!='tianji_cleanup':raise ValueError('ONLY_TIANJI_PACKAGE_ALLOWED')
        return []
    def physical(self,kind):return kind in ('navigate','grasp_trash','dispose_trash')
    def enabled(self,step,config):return True
    def object_id(self,step):return step.object_id
    def recovery_mode(self,name):return 'disabled'
    def request(self,step,task_id,command_id,last_command):
        data=step.navigation
        if step.kind=='navigate':
            leg=data['leg'];body=navigation_request(task_id,command_id,target_id=leg['target_id'],goal_xyt=leg['goal_xyt'],route_phase=leg.get('route_phase',''),leg_index=leg['leg_index'],motion_mode=leg['motion_mode'])
        else:
            body=manipulation_request(task_id,command_id,operation=step.kind,object_id=step.object_id,target_area=step.target_area,arm=data['arm'],prompt=data['prompt'])
        return dict(skill=step.kind,task_id=task_id,step_id=step.step_id,deadline_sec=step.deadline_sec,poll_interval_sec=.5,body=body,
                    selection=deepcopy(data['selection']),**({'pair_grasp': True, 'target': data['target'],
                    'leave_untouched': deepcopy(data['leave_untouched']), 'prior_object': data['prior_object']}
                    if data.get('pair_grasp') else {'waypoint_snapshot': deepcopy(data['waypoint_snapshot'])}),
                    **({'pair_hold': deepcopy(data['pair_hold'])} if 'pair_hold' in data else {}))
    def effects(self,step,*,final):
        if step.kind=='grasp_trash' and (not final or step.navigation.get('pair_grasp')):return dict(holding=step.object_id,object_location='in_gripper')
        if step.kind=='dispose_trash' and step.navigation.get('remaining_object'):
            return dict(holding=step.navigation['remaining_object'],object_location='in_gripper',disposal_effect='NOT_EVALUATED')
        if step.kind=='dispose_trash' and final:return dict(holding='UNKNOWN_AFTER_DISPOSE',object_location='UNKNOWN_AFTER_DISPOSE',disposal_effect='NOT_EVALUATED')
        return {}
