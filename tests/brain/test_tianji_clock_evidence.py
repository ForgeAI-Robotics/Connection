"""Clock tolerance and original-command evidence recovery, with no physical IO."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
import unittest
from unittest.mock import patch

from brain.adapters.tianji_manipulation import TianjiManipulationAdapter
from brain.adapters.http_client import HttpContractError
from brain.tianji_cleanup.ports import DisposeActionAdapter
from contracts.tianji_manipulation import validate_effect, effect_time_status

NOW = datetime(2026,11,18,6,47,28,475471,tzinfo=timezone.utc)


class FixedClock(datetime):
    @classmethod
    def now(cls,tz=None):return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


def case(ahead=0.):
    body=dict(contract_version='fq/reception-lan/v1',task_id='phone-cleanup-test',command_id='tianji-grasp-test',
              operation='grasp_trash',object_id='selected_cup',target_area='office_waypoint_2',arm='right',
              prompt='Use the right arm to grasp and lift 蓝色白盖杯.')
    done=(NOW+timedelta(seconds=ahead)).isoformat()
    proof=dict(body,source='visual_verifier',reference='command-tianji-grasp-test.json',run_id='run-test',
               event_id='run-test:completed',target_identity_verified=True,observed_at=done)
    raw=dict(body,execution_mode='direct',run_id='run-test',event_id='run-test:completed',state='succeeded',
             started_at=(NOW-timedelta(seconds=20)).isoformat(),completed_at=done,physical_execution=True,simulated=False,
             result=dict(execution_mode='direct',success=True,object_grasped=True,holding='selected_cup',holding_at_event=True,
                         policy_stopped=True,publisher_stopped=True,action_port_released=True,evidence=proof))
    request=dict(task_id=body['task_id'],skill='grasp_trash',body=body,deadline_sec=2.,poll_interval_sec=.001)
    return body,raw,request


class ClockTests(unittest.TestCase):
    def test_one_second_future_bound_including_reported_17ms_case(self):
        for offset,expected in [(0.,True),(.017311,True),(.07,True),(.999999,True),(1.,True),(1.000001,False),(3600.,False)]:
            with self.subTest(offset=offset):
                body,raw,_=case(offset)
                self.assertIs(validate_effect(raw,body,now=NOW),expected)
                status=effect_time_status(raw,now=NOW)
                self.assertIs(status['valid'],expected)
                self.assertEqual(status['clock_skew_tolerance_sec'],1.)

    def test_internal_order_and_bad_timestamps_are_not_relaxed(self):
        body,original,_=case(.017311)
        for kind in ['before_start','after_completion','naive','malformed','missing']:
            raw=deepcopy(original)
            if kind=='before_start':raw['result']['evidence']['observed_at']=(NOW-timedelta(seconds=21)).isoformat()
            if kind=='after_completion':raw['result']['evidence']['observed_at']=(NOW+timedelta(seconds=.1)).isoformat()
            if kind=='naive':raw['completed_at']='2026-11-18T06:47:28.49'
            if kind=='malformed':raw['completed_at']='bad'
            if kind=='missing':raw['result']['evidence'].pop('observed_at')
            with self.subTest(kind=kind):self.assertFalse(validate_effect(raw,body,now=NOW))

    def test_identity_event_prompt_and_success_requirements_still_apply(self):
        body,original,_=case(.017311)
        for key,value in [('run_id','foreign'),('event_id','foreign'),('arm','left'),('prompt','foreign'),('target_identity_verified',False)]:
            raw=deepcopy(original);raw['result']['evidence'][key]=value
            with self.subTest(key=key):self.assertFalse(validate_effect(raw,body,now=NOW))
        raw=deepcopy(original);raw['result']['success']=False
        self.assertFalse(validate_effect(raw,body,now=NOW))

    def test_adapter_time_diagnostic_is_accurate(self):
        body,raw,_=case(2.)
        port=TianjiManipulationAdapter('http://127.0.0.1:9')
        with patch('brain.adapters.tianji_manipulation.datetime',FixedClock):view=port._view(body['command_id'],raw,body)
        self.assertFalse(view['evidence']['time_ok'])
        self.assertEqual(view['evidence']['verification_reason'],'EFFECT_COMPLETED_IN_FUTURE')
        self.assertEqual(view['evidence']['effect_time']['future_skew_sec'],2.)

    def test_failed_action_can_confirm_stop_without_an_object_observation(self):
        body, raw, _ = case(-2.)
        raw.update(state='failed', controller_session_id='session-test',
                   accepted_at=(NOW-timedelta(seconds=21)).isoformat())
        original = raw['result']
        original.pop('evidence')
        original.update(success=False, stop_evidence=dict(
            verified=True, source='executor_cleanup_and_passive_feedback',
            verified_wall_time=(NOW-timedelta(seconds=1)).timestamp(),
            identity={key: raw[key] for key in
                      ('task_id', 'command_id', 'run_id', 'controller_session_id', 'completed_at')}))
        adapter = TianjiManipulationAdapter('http://127.0.0.1:9')
        with patch('brain.adapters.tianji_manipulation.datetime', FixedClock):
            view = adapter._view(body['command_id'], raw, body)
            self.assertEqual(view['terminal'], 'failed')
            self.assertTrue(view['resources_released'])
            self.assertTrue(view['evidence']['time_ok'])
            self.assertFalse(view['evidence']['supports'])
            self.assertEqual(view['evidence']['verification_reason'], 'FAULT_STOP_CONFIRMED')
            for change in ('no_proof', 'wrong_session', 'too_early', 'future', 'port_open'):
                with self.subTest(change=change):
                    changed = deepcopy(raw)
                    result = changed['result']
                    proof = result['stop_evidence']
                    if change == 'no_proof':
                        result.pop('stop_evidence')
                    elif change == 'wrong_session':
                        proof['identity']['controller_session_id'] = 'different-session'
                    elif change == 'too_early':
                        proof['verified_wall_time'] = NOW.timestamp()-3
                    elif change == 'future':
                        proof['verified_wall_time'] = NOW.timestamp()+2
                    else:
                        result['action_port_released'] = False
                    rejected = adapter._view(body['command_id'], changed, body)
                    self.assertFalse(rejected['evidence']['time_ok'])
                    self.assertFalse(rejected['evidence']['supports'])

    def test_action_only_disposal_uses_same_clock_bound_without_inventing_effect(self):
        body,raw,_=case(.017311)
        body['operation']=raw['operation']='dispose_trash';raw['result'].pop('evidence')
        port=DisposeActionAdapter('http://127.0.0.1:9')
        with patch('contracts.tianji_manipulation.datetime',FixedClock):view=port._view(body['command_id'],raw,body)
        self.assertTrue(view['evidence']['supports']);self.assertEqual(view['evidence']['grade'],'action')
        self.assertFalse(view['evidence']['disposal_effect_evaluated'])


class RecheckTests(unittest.TestCase):
    def setUp(self):
        self.port=TianjiManipulationAdapter('http://127.0.0.1:9',request_timeout_sec=.3)
        self.body,self.raw,self.request=case()
        self.incomplete=deepcopy(self.raw);self.incomplete['result'].pop('evidence')
        self.clock=patch('brain.adapters.tianji_manipulation.datetime',FixedClock);self.clock.start();self.addCleanup(self.clock.stop)
        self.delay=patch.object(self.port.vla,'wait_interrupted',return_value=False);self.delay.start();self.addCleanup(self.delay.stop)

    def execute(self,initial=None,replies=None):
        with patch.object(self.port.vla,'wait_task',return_value=self.incomplete if initial is None else initial), \
             patch.object(self.port.vla,'task',side_effect=replies if replies is not None else [self.raw]) as lookup, \
             patch.object(self.port.vla,'submit_task') as submit,patch.object(self.port.vla,'cancel') as cancel:
            result=self.port.wait(self.body['command_id'],self.request)
            submit.assert_not_called();cancel.assert_not_called()
        return result,lookup

    def test_delayed_evidence_is_requeried_by_same_command_id(self):
        result,lookup=self.execute(replies=[self.incomplete,self.raw])
        self.assertTrue(result['evidence']['supports']);self.assertEqual(lookup.call_count,2)
        for call in lookup.call_args_list:
            self.assertEqual(call.args,('tianji-grasp-test',));self.assertLessEqual(call.kwargs['timeout_sec'],1.)
        self.assertEqual(result['evidence_recheck']['run_id'],'run-test')

    def test_supported_success_and_real_failure_do_not_requery(self):
        result,lookup=self.execute(initial=self.raw);self.assertTrue(result['evidence']['supports']);lookup.assert_not_called()
        raw=deepcopy(self.raw);raw['state']='failed';raw['result']['success']=False
        result,lookup=self.execute(initial=raw);lookup.assert_not_called();self.assertTrue(result['evidence']['contradicts'])

    def test_persistent_missing_proof_is_bounded(self):
        result,lookup=self.execute(replies=[self.incomplete]*3)
        self.assertEqual(lookup.call_count,3);self.assertFalse(result['evidence']['supports'])

    def test_future_clock_evidence_is_revalidated_without_rewriting_remote_time(self):
        _,raw,_=case(1.05)
        with patch('brain.adapters.tianji_manipulation.datetime') as clock:
            clock.now.side_effect=[NOW,NOW+timedelta(seconds=.1)]
            result,lookup=self.execute(initial=raw,replies=[raw])
        self.assertEqual(lookup.call_count,1);self.assertTrue(result['evidence']['supports'])
        self.assertEqual(result['raw']['completed_at'],raw['completed_at'])

    def test_stop_evidence_must_arrive_before_success_can_pass(self):
        raw=deepcopy(self.raw);raw['result']['publisher_stopped']=False
        result,lookup=self.execute(initial=raw,replies=[self.raw])
        self.assertEqual(lookup.call_count,1);self.assertTrue(result['evidence']['supports'])

    def test_network_errors_and_404_do_not_resubmit(self):
        result,lookup=self.execute(replies=[HttpContractError('not found',status_code=404),HttpContractError('timeout'),self.raw])
        self.assertTrue(result['evidence']['supports']);self.assertEqual(lookup.call_count,3)

    def test_auth_error_stops_rechecks(self):
        result,lookup=self.execute(replies=[HttpContractError('unauthorized',status_code=401)])
        self.assertEqual(lookup.call_count,1);self.assertFalse(result['evidence']['supports'])

    def test_changed_run_event_command_and_prompt_never_pass(self):
        for key,value in [('run_id','foreign-run'),('event_id','foreign-event'),('command_id','foreign-command'),('prompt','foreign prompt')]:
            raw=deepcopy(self.raw);raw[key]=value
            result,lookup=self.execute(replies=[raw])
            with self.subTest(key=key):self.assertIsNot(result.get('evidence',{}).get('supports'),True)
            self.assertEqual(lookup.call_count,1)

    def test_cancellation_during_lookup_discards_late_success(self):
        with patch.object(self.port.vla,'wait_interrupted',side_effect=[False,True]):
            result,lookup=self.execute()
        self.assertEqual(lookup.call_count,1);self.assertIsNot(result['evidence'].get('supports'),True)
        self.assertIn('cancelled',str(result))

    def test_cancellation_during_delay_performs_no_lookup(self):
        with patch.object(self.port.vla,'wait_interrupted',return_value=True):result,lookup=self.execute()
        lookup.assert_not_called();self.assertIn('cancelled',str(result))

    def test_large_clock_error_does_not_turn_into_success(self):
        _,raw,_=case(30.)
        result,lookup=self.execute(initial=raw,replies=[raw]*3)
        self.assertEqual(lookup.call_count,3);self.assertFalse(result['evidence']['supports'])

    def test_invalid_internal_time_order_does_not_requery(self):
        raw=deepcopy(self.raw);raw['started_at']=(NOW+timedelta(seconds=5)).isoformat()
        result,lookup=self.execute(initial=raw);lookup.assert_not_called();self.assertFalse(result['evidence']['supports'])

    def test_evidence_recheck_cannot_extend_original_deadline(self):
        self.request['deadline_sec']=.01
        def late(*args,**kwargs):time.sleep(.02);return self.raw
        result,lookup=self.execute(replies=late)
        self.assertEqual(lookup.call_count,1);self.assertIn('deadline_expired',str(result))
        self.assertIsNot(result.get('evidence',{}).get('supports'),True)


class HTTPTests(unittest.TestCase):
    def test_actual_http_only_gets_original_command_after_delayed_evidence(self):
        body,raw,request=case();now=datetime.now(timezone.utc)
        raw['started_at']=(now-timedelta(seconds=20)).isoformat()
        raw['completed_at']=raw['result']['evidence']['observed_at']=now.isoformat()
        incomplete=deepcopy(raw);incomplete['result'].pop('evidence');calls=[]
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*unused):pass
            def do_GET(self):
                calls.append(('GET',self.path));payload=incomplete if len(calls)==1 else raw
                data=json.dumps(payload).encode();self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
            def do_POST(self):calls.append(('POST',self.path));self.send_error(500)
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            port=TianjiManipulationAdapter('http://127.0.0.1:'+str(server.server_port))
            port.vla.http.auth_token_env='TIANJI_CLOCK_TEST_TOKEN'
            with patch.dict('os.environ',TIANJI_CLOCK_TEST_TOKEN='fixture-private-test'):
                view=port.wait(body['command_id'],request)
            self.assertTrue(view['evidence'].get('supports'),view)
            self.assertEqual(calls,[('GET','/v1/vla/tasks/tianji-grasp-test')]*2)
        finally:server.shutdown();server.server_close();thread.join()


if __name__=='__main__':unittest.main()
