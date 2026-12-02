"""direct-v1 VLA + existing Runtime; no physical devices or remote services."""
from copy import deepcopy
import os
import unittest
from unittest.mock import patch

from brain.adapters.source_gate import SourceGateBodyAdapter, SourceGateNavigationAdapter
from brain.adapters.simulated_navigation import DirectSimulatedNavigationAdapter
from brain.adapters.simulated_manipulation import HybridReceptionAdapter
from brain.adapters.execution import interpret_observation
from brain.adapters.ports import build_port
from brain.adapters.http_client import HttpContractError
from brain.app import create_service
from brain.packages.reception import FRIDGE_START_TASK, RELAY2_START_TASK
from brain.packages.reception_skill import BASELINE_PATH
from contracts.vla_direct import FIELDS
from contracts.tasks import Rejected
from tests.brain import test_source_gate as source_gate_fixture
from tests.brain.test_native_vla import FakeVla, evidence, now
from tests.brain.test_body_control import nav_request


class DirectVla(FakeVla):
    def __init__(self):
        super().__init__()
        self.current_queries = 0
        self.alignment_outcome = 'succeeded'

    def capabilities(self):
        raise AssertionError('No remote VLA readiness checks from brain')

    def submit_task(self, body):
        expected = set(FIELDS)
        if body.get('operation') == 'open_fridge' and body.get('start_position') == 'operator_placed':
            expected.add('start_position')
        if body.get('operation') == 'place_cola' and body.get('align_before_place') is True:
            expected.add('align_before_place')
        if body.get('hands_only') is True:
            expected.add('hands_only')
        if 'operator_holding' in body:
            expected.add('operator_holding')
            self.holding = body['operator_holding']['holding']
        assert set(body) == expected, body
        super().submit_task(body)
        row = self.commands[body['command_id']]
        row['execution_mode'] = 'direct'
        if body.get('hands_only') is True:
            row['execution_ready_at'] = now()
        if body['operation'] == 'align_station':
            observed = dict(source='harness', observed_at=now(), run_id='harness-run',
                            accepted_pose=dict(valid=True, target_id='relay_2'))
            outcome = self.alignment_outcome
            row.update(state='failed' if outcome == 'failed' else 'succeeded', completed_at=now(),
                       result=dict(success=outcome != 'failed', object_id=body['object_id'],
                                   evidence=observed, evidence_level='harness',
                                   holding=self.holding, policy_stopped=True))
            self._stop(row)
            if outcome == 'unreleased':
                row['exit_state']['action_port_released'] = False
        return dict(accepted=True, command_id=body['command_id'], task_id=body['task_id'])

    def finish(self, task_id, command_id, observed, authorization):
        super().finish(task_id, command_id, observed, authorization)
        row = self.commands[command_id]
        self._stop(row)
        if row.get('hands_only') is True:
            row['result']['body_stopped'] = row['exit_state']['body_stopped'] = None
            row['completion'] = dict(requested_from='running', status='completed', evidence=deepcopy(observed),
                                     evidence_window_start=row['execution_ready_at'])
        from contracts.vla import visual_arm_grasp
        if row['operation'] == 'grasp_cola' and not visual_arm_grasp(observed):
            row['result']['holding_evidence'] = dict(deepcopy(observed), task_id=task_id, command_id=command_id,
                receiver_instance_id='o6-1', valid=True)
        return self.task(command_id)

    @staticmethod
    def _stop(row):
        row['result'].pop('navigation_port_ready', None)
        row['result'].update(execution_mode='direct', body_stopped=True, hands_stopped=True, hold_verified=True)
        row['exit_state'] = dict(policy_stopped=True, publisher_stopped=True, output_fenced=True, action_port_released=True,
                                body_stopped=True, hands_stopped=True, hold_verified=True, action_started=True)

    def cancel(self, task_id, command_id):
        super().cancel(task_id, command_id)
        self._stop(self.commands[command_id])
        return self.task(command_id)

    def control_status(self):
        self.current_queries += 1
        last = next(reversed(self.commands.values()), {})
        active = next((key for key,row in self.commands.items() if row['state'] not in {'succeeded','failed','cancelled'}), None)
        value = dict(execution_mode='direct', current_holding=self.holding,
                     service_instance_id='vla-current', status_generated_at=now(),
                     active_command_id=active, policy_running=bool(active), action_port_released=not active,
                     holding_evidence=deepcopy((last.get('result') or {}).get('holding_evidence')))
        value.update(self.status_override)
        return value


def vla_request(command='open-1', operation='open_fridge'):
    r = nav_request(command)
    r['skill'] = operation
    r['body'] = dict(contract_version='fq/reception-lan/v1', task_id='test-task', command_id=command,
                     operation=operation, object_id='fridge_1' if operation=='open_fridge' else 'cola_can_1',
                     target_area='fridge', navigation_proof={'dream_command_id':'nav-1','target_id':'fridge','state':'succeeded'})
    return r


class DirectVlaTests(unittest.TestCase):
    # Reuse only the offline fixture, not the inherited NAV test methods.
    setUp = source_gate_fixture.SourceGateTests.setUp
    tearDown = source_gate_fixture.SourceGateTests.tearDown
    schedule = source_gate_fixture.SourceGateTests.schedule

    def setup_vla(self):
        self.vla = DirectVla()
        self.port = SourceGateBodyAdapter(self.nav, self.vla, self.control)

    def start(self, r):
        self.schedule(r, 'reception_real')
        self.assertTrue(self.port.submit(r['body']['command_id'], r)['accepted'])

    def finish(self, r):
        cid = r['body']['command_id']
        self.port.effect_control('pause', cid, r)
        return self.port.effect_control('finish', cid, r, evidence=evidence(r['skill']), authorization='Bearer test-only')

    def test_business_only_submission_selects_once_and_does_not_check_dependencies(self):
        self.setup_vla()
        for r in (vla_request(), vla_request('grasp-1', 'grasp_cola')):
            self.start(r)
            self.assertTrue(self.finish(r)['evidence']['supports'])
        self.assertEqual([x['source'] for x in self.gate.puts], ['vla'])
        self.assertEqual(self.vla.current_queries, 0)
        self.assertEqual(len(self.vla.posts), 2)
        self.assertEqual(set(self.vla.posts[0]), set(FIELDS))

    def test_direct_stop_fields_reject_missing_false_conflicting_and_old_receipts(self):
        self.setup_vla(); r=vla_request(); self.start(r); self.finish(r)
        raw=self.vla.task('open-1')
        self.assertTrue(self.port._view('open-1',raw,r)['stopped'])
        for field in ('body_stopped','hands_stopped','hold_verified','policy_stopped'):
            changed=deepcopy(raw);changed['result'][field]=False
            self.assertFalse(self.port._view('open-1',changed,r)['stopped'],field)
        changed=deepcopy(raw);changed['exit_state']['publisher_stopped']=None
        self.assertFalse(self.port._view('open-1',changed,r)['stopped'])
        changed=deepcopy(raw);changed.pop('execution_mode')
        self.assertFalse(self.port._view('open-1',changed,r)['evidence']['identity_ok'])
        # The general/legacy parser is not silently relaxed for direct results.
        self.assertFalse(interpret_observation('open-1',raw,r)['stopped'])

    def test_preparation_failure_clears_only_command_slot_not_physical_stop(self):
        self.setup_vla(); r=vla_request(); self.start(r)
        row=self.vla.commands['open-1']
        row.update(state='failed',completed_at=now(),result=dict(success=False,execution_mode='direct',
            object_id='fridge_1',action_started=False,policy_stopped=True,body_stopped=None,hold_verified=None),
            exit_state=dict(action_started=False,policy_stopped=True,publisher_stopped=True,output_fenced=True))
        viewed=self.port.query('open-1',r)
        self.assertFalse(viewed['started']);self.assertTrue(viewed['resources_released'])
        self.assertIsNone(viewed['raw']['result']['body_stopped'])
        self.assertFalse(viewed['evidence']['supports'])

    def test_cancel_calls_vla_and_records_its_stop_separately_from_gate(self):
        self.setup_vla();r=vla_request();self.start(r)
        record=self.store.load_state();record.update(state='cancelled',dispatch_closed=True);self.store.save_state(record)
        self.vla.http=type('HTTP',(),{})()
        with patch('brain.kernel.source_gate.VlaClient',return_value=self.vla):
            self.control.cancel_task('test-task');self.control._futures['test-task'].result(2)
        self.assertEqual(self.vla.cancels,['open-1']);self.assertEqual(self.nav.cancels,[])
        state=self.control._read()['tasks']['test-task']
        self.assertTrue(state['vla_stopped']);self.assertTrue(state['gate_closed'])
        self.assertEqual([x['source'] for x in self.gate.puts],['vla','none'])

    def test_cancelled_task_cannot_send_late_effect_confirmation(self):
        self.setup_vla();r=vla_request();self.start(r)
        record=self.store.load_state();record.update(state='cancelled',dispatch_closed=True);self.store.save_state(record)
        with self.assertRaises(Exception):self.port.effect_control('pause','open-1',r)
        self.assertEqual(self.vla.pause_calls,0)

    def test_vla_post_timeout_only_queries_original(self):
        self.setup_vla();r=vla_request();self.schedule(r,'reception_real')
        original=self.vla.submit_task
        def lost(body):original(body);raise HttpContractError('lost accepted response')
        self.vla.submit_task=lost
        self.assertTrue(self.port.submit('open-1',r)['unclear'])
        self.port.query('open-1',r);self.port.submit('open-1',r)
        self.assertEqual(len(self.vla.posts),1)
        self.assertEqual(len(self.gate.puts),1)

    def test_all_three_ports_have_their_intended_execution_sides(self):
        first=build_port(self.config,'reception_real',body_control=self.control).port
        second=build_port(self.config,'reception_real_sim_manipulation',body_control=self.control).port
        third=build_port(self.config,'reception_sim_navigation_real',body_control=self.control).port
        self.assertIs(type(first),SourceGateBodyAdapter)
        self.assertIsInstance(second,HybridReceptionAdapter)
        self.assertIs(type(second.navigation),SourceGateNavigationAdapter)
        self.assertIsInstance(third,DirectSimulatedNavigationAdapter)
        self.assertIsNone(third.dream)
        self.assertEqual(self.gate.puts,[])

    def fail_delivery_legs(self):
        submit = self.nav.submit_navigation

        def fail_two_legs(body):
            answer = submit(body)
            if body['leg_index'] in {3, 5}:
                row = self.nav.commands[body['command_id']]
                row.update(state='failed', result={'success': False, 'reached': False, 'navigation_stopped': True})
            return answer

        self.nav.submit_navigation = fail_two_legs

    def run_flow(self, *, simulated_nav=False, from_fridge=False, confirmed=True, alignment='succeeded',
                 skip_delivery_failures=False):
        self.setup_vla()
        self.vla.alignment_outcome = alignment
        if skip_delivery_failures:
            self.fail_delivery_legs()
        if simulated_nav:self.port=DirectSimulatedNavigationAdapter(self.vla,self.control)
        self.config.update(brain={'reception_backend':'real','capture_timeline':False,
                           'reasoning':{'recovery_advice':False}},reflection={'enabled':False})
        self.config['reception_real']['skill_file']=str(BASELINE_PATH.with_name('reception_single_can_v2.yaml'))
        service=create_service(self.config,model=lambda _:self.fail('No model'),port_factory=lambda _:self.port)
        service.body_control=self.control
        env={k:str(self.root/name) for k,name in [('FQ_EXECUTION_STATE','execution.json'),
             ('FQ_EXECUTION_LOCK','execution.lock'),('FQ_EXECUTION_BLOCK','execution.blocked')]}
        with patch.dict(os.environ,env):
            task = '开始接待（导航模拟＋操控真机）' if simulated_nav else '开始接待（导航真机＋操控真机）'
            service.publish(FRIDGE_START_TASK if from_fridge else task, 'test-task',
                            options={'reflect':False,'worksite_confirmed':confirmed})
            if not confirmed:
                return service
            rt=service.runtime
            if from_fridge:
                self.assertEqual(self.nav.posts, [])
            operations = ('open_fridge','grasp_cola','close_fridge')
            if not simulated_nav:
                operations += ('place_cola',)
            for operation in operations:
                if operation == 'place_cola' and skip_delivery_failures:
                    for step_id in ('NAVIGATING_TO_RELAY2', 'VLA_ALIGN_RELAY2', 'NAVIGATING_TO_TABLE1'):
                        self.assertEqual(rt.record['phase'], step_id)
                        self.assertEqual(rt.state, 'recovery_required', rt.public_status())
                        self.assertTrue(rt.public_status()['can_skip'])
                        rt.skip_current(step_id=step_id)
                        rt.drive()
                elif operation == 'place_cola' and alignment != 'succeeded':
                    self.assertEqual(rt.record['phase'], 'VLA_ALIGN_RELAY2')
                    self.assertEqual(rt.state, 'recovery_required', rt.public_status())
                    self.assertTrue(rt.public_status()['can_skip'])
                    return service
                self.assertEqual(rt.state,'waiting_human',rt.public_status())
                cid=rt.record['open_command_id']
                service.vla_effect('test-task',cid,'pause')
                observed=evidence(operation)
                if operation == 'grasp_cola':
                    observed.update(source='visual_verifier',visual_contract='fq/vla-grasp-cola-wrist-return-evidence/v2',
                        left_grasped=True,right_grasped=True,arms_returned=True,
                        arm_return=dict(schema='fq/vla-arm-return/v1',valid=True,event_id='offline',return_dwell_s=.8))
                service.vla_effect('test-task',cid,'finish',evidence=observed,authorization='Bearer test-only')
                self.assertEqual(rt.state,'waiting_human')  # No auto-next on finish.
                rt.continue_current();rt.drive()
            expected_state = 'failed' if skip_delivery_failures else 'succeeded'
            self.assertEqual(rt.state, expected_state, rt.public_status())
        return service

    def test_full_real_workflow_nav_open_grasp_nav_and_no_repeated_vla_switch(self):
        runtime = self.run_flow().runtime
        self.assertTrue(all('start_position' not in body for body in self.vla.posts))
        self.assertEqual([r['require_final_orientation'] for r in self.nav.posts], [True, True, False, True, False])
        self.assertEqual([r['operation'] for r in self.vla.posts],
                         ['open_fridge', 'grasp_cola', 'close_fridge', 'align_station', 'place_cola'])
        self.assertEqual(self.vla.posts[-2]['target_area'], 'relay_2')
        original_arrival = runtime.record['steps']['VLA_ALIGN_RELAY2']['attempts'][0]['request']['body']['navigation_proof']
        self.assertEqual(original_arrival['dream_command_id'], self.nav.posts[2]['command_id'])
        self.assertEqual(original_arrival['target_id'], 'door_1')
        self.assertIs(self.vla.posts[-1]['align_before_place'], True)
        self.assertEqual([x['source'] for x in self.gate.puts], ['vla','navigation','vla','navigation','vla'])

    def test_alignment_failure_keeps_lateral_goal_unsubmitted(self):
        self.run_flow(alignment='failed')
        self.assertEqual([r['leg_index'] for r in self.nav.posts], [1, 2, 3])
        self.assertEqual(self.vla.posts[-1]['operation'], 'align_station')

    def test_alignment_with_unreleased_port_keeps_lateral_goal_unsubmitted(self):
        self.run_flow(alignment='unreleased')
        self.assertEqual([r['leg_index'] for r in self.nav.posts], [1, 2, 3])
        self.assertEqual(self.vla.posts[-1]['operation'], 'align_station')

    def check_delivery_skip(self, from_fridge):
        runtime = self.run_flow(from_fridge=from_fridge, alignment='failed', skip_delivery_failures=True).runtime
        self.assertTrue(runtime.record['flow_finished'])
        self.assertEqual([row['leg_index'] for row in self.nav.posts],
                         [2, 3, 4, 5] if from_fridge else [1, 2, 3, 4, 5])
        self.assertEqual([row['operation'] for row in self.vla.posts],
                         ['open_fridge', 'grasp_cola', 'close_fridge', 'align_station', 'place_cola'])
        for row in runtime.record['manual_skips']:
            self.assertEqual(runtime.record['steps'][row['step_id']]['status'], 'manual_skipped')
            self.assertNotEqual(runtime._latest(row['step_id'])['verdict'], 'PASS')
        for step_id in ('VLA_ALIGN_RELAY2', 'VLA_PLACE_COLA'):
            body = runtime._latest(step_id)['request']['body']
            self.assertNotIn('navigation_proof', body)
            self.assertNotIn('operator_holding', body)

    def test_full_reception_can_skip_delivery_failures_without_repeating_fridge(self):
        self.check_delivery_skip(from_fridge=False)

    def test_fridge_start_can_skip_delivery_failures_without_repeating_fridge(self):
        self.check_delivery_skip(from_fridge=True)

    def test_fridge_start_opens_first_and_keeps_delivery_route(self):
        rt = self.run_flow(from_fridge=True).runtime
        self.assertEqual(rt.record['execution_backend'], 'reception_real')
        self.assertEqual(rt.record['selection']['workflow_variant'], 'real_from_fridge')
        self.assertNotIn('NAVIGATING_TO_FRIDGE', rt.record['phase_order'])
        self.assertEqual([body.get('start_position') for body in self.vla.posts],
                         ['operator_placed', None, None, None, None])
        self.assertEqual([row['door_operation'] for row in rt.public_status()['subtask_list']
                          if row.get('start_position') == 'operator_placed'], ['open_fridge'])
        self.assertEqual([body['operation'] for body in self.vla.posts],
                         ['open_fridge', 'grasp_cola', 'close_fridge', 'align_station', 'place_cola'])
        self.assertEqual([body['leg_index'] for body in self.nav.posts], [2, 3, 4, 5])

    def test_fridge_start_requires_site_confirmation(self):
        rt = self.run_flow(from_fridge=True, confirmed=False).runtime
        self.assertEqual(rt.state, 'recovery_required')
        self.assertEqual(self.nav.posts, [])
        self.assertEqual(self.vla.posts, [])

    def relay2_service(self):
        self.setup_vla()
        self.config.update(brain={'reception_backend':'real','capture_timeline':False,
                           'reasoning':{'recovery_advice':False}}, reflection={'enabled':False})
        self.config['reception_real'].update(
            skill_file=str(BASELINE_PATH.with_name('reception_single_can_v2.yaml')),
            door_verification={'enabled':True, 'mode':'auto'})
        service = create_service(self.config, model=lambda _: self.fail('No model'), port_factory=lambda _: self.port)
        service.body_control = self.control
        env = {key: str(self.root / name) for key, name in [('FQ_EXECUTION_STATE', 'execution.json'),
               ('FQ_EXECUTION_LOCK', 'execution.lock'), ('FQ_EXECUTION_BLOCK', 'execution.blocked')]}
        environment = patch.dict(os.environ, env)
        environment.start()
        self.addCleanup(environment.stop)
        service.publish(RELAY2_START_TASK, 'test-task', options={'reflect':False,'worksite_confirmed':True})
        return service

    def test_relay2_button_holds_hands_before_real_delivery_without_selecting_body(self):
        from brain.adapters.door_verification import GRASP_SCHEMA
        from contracts.vla import VISUAL_HANDS_GRASP_CONTRACT
        service = self.relay2_service()
        rt = service.runtime
        self.assertEqual(rt.state, 'waiting_human', rt.public_status())
        rows = rt.public_status()['subtask_list']
        self.assertEqual([row['step_id'] for row in rows], [
            'VLA_GRASP_COLA', 'VERIFYING_COLA_GRASP', 'NAVIGATING_TO_RELAY2', 'LATERAL_TO_RELAY3',
            'NAVIGATING_TO_TABLE1', 'VLA_PLACE_COLA', 'VERIFYING_COLA_PLACED'])
        labels = [row['display_name'] for row in rows]
        self.assertEqual(labels[:2], ['双手握持', '确认左右手均持有可乐'])
        self.assertTrue(rt.public_status()['can_skip'])
        self.assertTrue(self.vla.posts[0]['hands_only'])
        self.assertEqual(self.gate.puts, [])
        self.assertEqual(self.nav.posts, [])
        self.assertFalse(rt.apply_door_observation(rt.door_observation_context(),
            dict(schema=GRASP_SCHEMA, status='unknown', vlm_calls=1)))
        self.assertEqual(self.nav.posts, [])
        context = rt.door_observation_context()
        observed = dict(source='visual_verifier', observed_at=now(), reference='offline-wrists',
            binding={key: context[key] for key in ('task_id', 'command_id')},
            visual_contract=VISUAL_HANDS_GRASP_CONTRACT, object_grasped=True, left_grasped=True,
            right_grasped=True, holding='cola_can_1')
        self.assertTrue(rt.apply_door_observation(context, dict(schema=GRASP_SCHEMA,
            status='pass', vlm_calls=1, evidence=observed), authorization='Bearer test-only'))
        rt.await_vla_completion()
        rt.drive()
        self.assertEqual([row['leg_index'] for row in self.nav.posts], [3, 4, 5],
                         (rt.state, rt.record['phase'], rt.record.get('blocked_reason')))
        self.assertEqual([row['require_final_orientation'] for row in self.nav.posts], [False, True, False])
        self.assertEqual(self.nav.posts[1]['motion_mode'], 'lateral_path_aligned')
        self.assertEqual([row['operation'] for row in self.vla.posts], ['grasp_cola', 'place_cola'])
        self.assertEqual([row['source'] for row in self.gate.puts], ['vla'])
        relay3 = next(step for step in rt.phases if step.step_id == 'LATERAL_TO_RELAY3')
        self.assertEqual(relay3.handoff_before, 'to_nav')
        self.assertEqual(self.vla.current_queries, 0)
        self.assertTrue(self.vla.posts[-1]['align_before_place'])
        cid = rt.record['open_command_id']
        service.vla_effect('test-task', cid, 'pause')
        service.vla_effect('test-task', cid, 'finish', evidence=evidence('place_cola'),
                           authorization='Bearer test-only')
        rt.continue_current()
        rt.drive()
        self.assertEqual(rt.state, 'succeeded', rt.public_status())

    def test_cancelling_relay2_hand_only_step_leaves_sonic_source_untouched(self):
        runtime = self.relay2_service().runtime
        command = runtime.record['open_command_id']
        runtime.request_cancel()
        self.vla.http = type('HTTP', (), {})()
        with patch('brain.kernel.source_gate.VlaClient', return_value=self.vla):
            self.control.cancel_task('test-task')
            self.control._futures['test-task'].result(2)
        cleanup = self.control._read()['tasks']['test-task']
        self.assertEqual(self.vla.cancels, [command])
        self.assertTrue(cleanup['completed'])
        self.assertFalse(cleanup['gate_closed'])
        self.assertEqual(self.gate.puts, [])

    def test_relay2_manual_skip_continues_with_original_stop_and_human_effects(self):
        rt = self.relay2_service().runtime
        self.fail_delivery_legs()
        hand_command = rt.record['open_command_id']
        for step_id in ('VLA_GRASP_COLA', 'NAVIGATING_TO_RELAY2', 'NAVIGATING_TO_TABLE1'):
            status = rt.public_status()
            self.assertTrue(status['can_skip'], (rt.state, rt.record.get('blocked_reason')))
            self.assertEqual(status['skip_step_id'], step_id)
            rt.skip_current(step_id=step_id)
            rt.drive()
        self.assertEqual(self.vla.cancels, [hand_command])
        self.assertEqual([body['leg_index'] for body in self.nav.posts], [3, 4, 5])
        self.assertEqual([body['operation'] for body in self.vla.posts], ['grasp_cola', 'place_cola'])
        self.assertEqual(self.vla.posts[-1]['operator_holding']['command_id'], hand_command)
        self.assertEqual(self.vla.posts[-1]['operator_holding']['source'], 'human_skip')
        skips = rt.record['manual_skips']
        self.assertEqual(len(skips), 3)
        self.assertTrue(all(rt.record['steps'][row['step_id']]['status'] == 'manual_skipped' for row in skips))
        self.assertTrue(all(rt._latest(row['step_id']).get('verdict') != 'PASS' for row in skips))

    def test_manipulation_only_button_never_contacts_real_nav(self):
        self.run_flow(simulated_nav=True)
        self.assertEqual(self.nav.posts,[]);self.assertEqual(len(self.vla.posts),3)
        self.assertEqual([x['source'] for x in self.gate.puts],['vla'])

    def test_holding_not_inferred_from_old_grasp_success(self):
        self.setup_vla();r=vla_request('grasp-1','grasp_cola');self.start(r);self.finish(r)
        nav=nav_request('carry');nav['required_holding']='cola_can_1';self.schedule(nav,'reception_real')
        self.vla.commands['grasp-1']['result']['holding_evidence']['valid']=False
        self.assertFalse(self.port.submit('carry',nav)['accepted']);self.assertEqual(self.nav.posts,[])

    def test_explicit_service_disabled_is_rejected_but_generic_503_stays_unknown(self):
        self.setup_vla()
        for index, code in enumerate(('REAL_ACTIONS_DISABLED', 'VLA_EXECUTION_NOT_READY', 'SERVICE_UNAVAILABLE')):
            r=vla_request('disabled-'+str(index));self.schedule(r,'reception_real')
            def reject(body, code=code):
                raise HttpContractError(code,status_code=503,payload={'success':False,'error':{
                    'code':code,'message':code,'details':{'action_started':False,'action_state_uncertain':False}}})
            self.vla.submit_task=reject
            value=self.port.submit(r['body']['command_id'],r)
            self.assertEqual(value['unclear'],code=='SERVICE_UNAVAILABLE')

    def test_holding_conflict_before_task_creation_is_a_submission_refusal(self):
        self.setup_vla();r=vla_request();self.schedule(r,'reception_real')
        raw={'success':False,'error':{'code':'HOLDING_STATE_CONFLICT',
             'message':'open_fridge requires holding=null','details':{}}}
        with patch.object(self.vla,'submit_task',side_effect=HttpContractError(
                'holding conflict',status_code=409,payload=raw)):
            value=self.port.submit(r['body']['command_id'],r)
        self.assertFalse(value['accepted'])
        self.assertFalse(value['unclear'])
        self.assertEqual(value['submission_rejected']['code'],'HOLDING_STATE_CONFLICT')
        self.assertEqual(self.vla.commands,{})
        self.assertEqual(self.nav.posts,[])

    def test_gate_closed_never_certifies_vla_body_stop(self):
        self.setup_vla();r=vla_request();self.start(r)
        original=self.vla.cancel
        def unconfirmed(task,cid):
            original(task,cid)
            self.vla.commands[cid]['result']['body_stopped']=None
            self.vla.commands[cid]['exit_state']['body_stopped']=None
            return self.vla.task(cid)
        self.vla.cancel=unconfirmed;self.vla.http=type('HTTP',(),{})()
        record=self.store.load_state();record.update(state='cancelled',dispatch_closed=True);self.store.save_state(record)
        with patch('brain.kernel.source_gate.VlaClient',return_value=self.vla):
            self.control.cancel_task('test-task');self.control._futures['test-task'].result(2)
        state=self.control._read()['tasks']['test-task']
        self.assertTrue(state['gate_closed']);self.assertFalse(state['vla_stopped']);self.assertFalse(state['completed'])
        self.assertEqual(self.vla.cancels,['open-1'])


if __name__ == '__main__':
    unittest.main()
