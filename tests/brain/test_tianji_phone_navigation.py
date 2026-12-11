"""No-device phone gateway tests using the unchanged Runtime and fixture port."""
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from brain.tianji_cleanup.nav_phone import PhoneNavigationService,create_app,build_step
from brain.tianji_cleanup.ports import FixturePorts

ROOT=Path(__file__).resolve().parents[2]


class FixtureNav(FixturePorts):
    def navigation_status(self):
        return dict(motion_enabled=True, motion_ready=True, motion_blockers=[],
                    active_command_id=self.check()['status'].get('active_command_id'))
    def check(self):return dict(health=dict(interface_online=True),status=dict(motion_ready=False,motion_blockers=['FIXTURE']),graph=self.graph())


class Tests(unittest.TestCase):
    def setUp(self):
        self.env=patch.dict(os.environ);self.env.start();self.addCleanup(self.env.stop)  # configure_workspace rewrites process env
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name);(self.root/'ISOLATED_TIANJI_INSTANCE').touch();self.install=patch('brain.tianji_cleanup.service.INSTALL_ROOT',self.root);self.install.start();self.addCleanup(self.install.stop)
        self.config=json.loads((ROOT/'config/tianji_cleanup_short.json').read_text());self.config.update(project='tianji',allow_real_dispatch=False)
        self.port=FixtureNav(self.config);self.service=PhoneNavigationService(self.root,self.config,port=self.port)
    def tearDown(self):
        if self.service.worker:self.service.worker.join(3)
        for h in self.service.logger.handlers[:]:h.close();self.service.logger.removeHandler(h)
        self.temp.cleanup()
    def request(self,goal=3,ident='phone-test-001'):return dict(project='tianji',task_id=ident,goal=goal)
    def execute(self,body=None):
        self.service.publish(body or self.request());self.service.worker.join(3)
        self.assertFalse(self.service.worker.is_alive());return self.service.status()
    def test_navigation_works_without_vla_or_agent_ownership(self):
        self.service.executor.mode_state['mode']='manual'
        with patch.object(self.port, 'manipulation_status', side_effect=AssertionError('VLA was queried')):
            self.assertEqual(self.execute()['state'], 'succeeded')

    def test_mixed_task_requires_both_before_acceptance(self):
        from types import SimpleNamespace
        self.service.config.update(vla_enabled=True, grasp_only=False)
        self.service.vision=SimpleNamespace()
        body=dict(project='tianji',task_id='split-mixed',task='清理桌面（天机）',
                  initial_waypoint=2,object_description='blue cup',leave_untouched=[])
        with patch.object(self.port, 'navigation_status',
                          return_value=dict(motion_enabled=False, motion_ready=False,
                                            motion_blockers=['MOTION_DISABLED'], active_command_id=None)):
            with self.assertRaisesRegex(ValueError, 'NAVIGATION_EXECUTOR_NOT_READY'):
                self.service.publish_cleanup(body)
        with patch.object(self.port,'manipulation_status',return_value=dict(online=False)):
            with self.assertRaisesRegex(ValueError, 'VLA_EXECUTOR_NOT_READY'):
                self.service.publish_cleanup(body)
        self.assertFalse(self.port.calls)
        self.assertIsNone(self.service.status()['task_id'])

    def test_task_local_live_proof_does_not_block_initial_navigation(self):
        with patch.object(self.port, 'navigation_status',
                          return_value=dict(motion_enabled=True, motion_ready=False,
                              motion_blockers=['LIVE_ADMISSION_NOT_CONFIRMED'], active_command_id=None)):
            state=self.service.readiness.get('navigation')
            self.assertTrue(state['ready'])

    def test_original_three_goals_run_through_runtime_one_navigation_only(self):
        for goal in (3,2,1):
            result=self.execute(self.request(goal,'goal-'+str(goal)));self.assertEqual(result['state'],'succeeded')
            call=self.port.calls[-1];self.assertEqual(call['skill'],'navigate')
            leg=next(x for x in self.port.graph()['agent_navigation_contract']['legs'] if x['target_id']=='office_waypoint_'+str(goal))
            self.assertEqual(call['body']['goal_xyt'],leg['goal_xyt']);self.assertEqual(result['project'],'tianji')
        self.assertEqual(len(self.port.calls),3)
    def test_duplicate_and_conflicting_ids_never_replay(self):
        self.execute();result=self.service.publish(self.request());self.assertTrue(result['replayed']);self.assertEqual(len(self.port.calls),1)
        with self.assertRaises(ValueError):self.service.publish(self.request(2))
        self.execute(self.request(2,'another'))
        with self.assertRaisesRegex(ValueError,'HISTORICAL'):self.service.publish(self.request())
        self.assertEqual(len(self.port.calls),2)
    def test_stop_before_late_publish_prevents_any_command(self):
        self.service.stop(dict(project='tianji',task_id='late-request'))
        with self.assertRaises(ValueError):self.service.publish(self.request(3,'late-request'))
        self.assertEqual(self.port.calls,[]);self.assertEqual(self.service.status()['state'],'cancelled')
    def test_cancel_during_planning_prevents_dispatch(self):
        entered=threading.Event();release=threading.Event();original=self.port.graph
        def blocked():entered.set();release.wait(2);return original()
        self.port.graph=blocked
        self.service.publish(self.request());self.assertTrue(entered.wait(1))
        self.service.stop(dict(project='tianji',task_id='phone-test-001'));release.set();self.service.worker.join(3)
        self.assertEqual(self.port.calls,[]);self.assertEqual(self.service.status()['state'],'cancelled')
    def test_restore_does_not_drive_or_submit(self):
        self.execute();count=len(self.port.calls)
        restored=PhoneNavigationService(self.root,self.config,port=self.port)
        self.assertIsNone(restored.worker);self.assertEqual(restored.status()['state'],'succeeded');self.assertEqual(len(self.port.calls),count)
    def test_invalid_project_goal_fields_do_not_call_ports(self):
        for body in [dict(self.request(),project='g1'),dict(self.request(),goal=4),dict(self.request(),goal=True),dict(self.request(),goal_xyt=[0,0,0])]:
            with self.assertRaises(ValueError):self.service.publish(body)
        self.assertEqual(self.port.calls,[])
    def test_map_must_publish_office_and_three_original_targets(self):
        graph=deepcopy(self.port.graph());graph['agent_navigation_contract']['map_binding']['scene']='outside'
        with self.assertRaises(ValueError):build_step(3,graph)
        graph=deepcopy(self.port.graph());graph['agent_navigation_contract']['legs']=graph['agent_navigation_contract']['legs'][:2]
        with self.assertRaises(ValueError):build_step(3,graph)
    def test_read_only_monitor_auth_cannot_post_and_g1_rejected(self):
        client=create_app(self.service,'write-secret','read-secret').test_client()
        self.assertEqual(client.get('/health').json['project'],'tianji')
        self.assertEqual(client.get('/api/status').status_code,401)
        self.assertEqual(client.get('/api/monitor',headers={'Authorization':'Bearer read-secret'}).status_code,200)
        self.assertEqual(client.post('/api/navigation',json=self.request(),headers={'Authorization':'Bearer read-secret','X-Project':'tianji'}).status_code,401)
        self.assertEqual(client.post('/api/navigation',json=self.request(),headers={'Authorization':'Bearer write-secret','X-Project':'g1'}).status_code,403)
        self.assertEqual(client.post('/api/navigation',json=self.request(),headers={'Authorization':'Bearer write-secret','X-Project':'tianji','Origin':'http://another-project'}).status_code,403)
        self.assertEqual(self.port.calls,[])
    def test_page_exposes_navigation_stop_and_cleanup(self):
        client=create_app(self.service,'write-secret','read-secret').test_client()
        with client.get('/') as response:
            text=response.text
        for value in ('停止任务','去 3 号位','去 2 号位','去 1 号位','启动清理任务','连接执行端',
                      '释放执行端','双臂与夹爪归位','开始 GUI 复测','停止复测'):
            self.assertIn(value,text)
        self.assertNotIn('grasp_trash',text);self.assertEqual(self.port.calls,[])
    def test_gui_rtc_replay_requires_manual_owner_and_preserves_prompt(self):
        task=self.execute()['task_id']
        self.service.config.update(mode='real',vla_enabled=True,allow_real_dispatch=True)
        client=create_app(self.service,'write-secret','read-secret').test_client()
        route='/api/executor/gui-rtc'
        request=dict(project='tianji',task_id=task,request_id='a'*32,prompt='蓝杯  with the white lid.')
        read={'Authorization':'Bearer read-secret','X-Project':'tianji'}
        write={'Authorization':'Bearer write-secret','X-Project':'tianji'}
        executor=self.service.executor
        with patch.object(executor.nano,'call',return_value={'running':False}) as nano, \
             patch.object(executor,'navigation_status',return_value={'active_command_id':None}):
            self.assertEqual(client.post(route+'/start',json=request,headers=read).status_code,401)
            self.assertEqual(client.post(route+'/start',json=request,headers=write).status_code,409)
            nano.assert_not_called()
            executor.set_mode(dict(project='tianji',task_id=task,mode='manual'))
            result=client.post(route+'/start',json=request,headers=write)
            self.assertEqual(result.status_code,200,result.json)
            self.assertEqual(nano.call_args.args[:2],('gui-rtc/start',
                {'request_id':request['request_id'],'prompt':request['prompt']}))
            self.assertEqual(client.post(route+'/stop',json=dict(project='tianji',
                request_id=request['request_id']),headers=write).status_code,200)
            self.assertEqual(nano.call_args.args[:2],('gui-rtc/stop',{'request_id':request['request_id']}))
            self.assertEqual(client.get(route,headers=read).status_code,200)
            self.assertEqual(nano.call_args.args[:2],('gui-rtc/status',{}))
        self.assertEqual(self.service.status()['task_id'],task)

    def test_release_requires_owner_auth_and_demands_matching_nano_proof(self):
        task=self.execute()['task_id']
        self.service.config.update(mode='real',vla_enabled=True,allow_real_dispatch=True)
        client=create_app(self.service,'write-secret','read-secret').test_client()
        request=dict(project='tianji',task_id=task)
        read={'Authorization':'Bearer read-secret','X-Project':'tianji'}
        write={'Authorization':'Bearer write-secret','X-Project':'tianji'}
        route='/api/executor/release'
        with patch.object(self.service.executor.nano,'call',
                return_value=dict(task_id=task,released=True,head_serial_released=True)) as call, \
             patch.object(self.port,'check',return_value={'status':{'active_command_id':None}}):
            self.assertEqual(client.post(route,json=request,headers=read).status_code,401)
            self.assertEqual(client.post(route,json=dict(request,task_id='wrong'),headers=write).status_code,409)
            call.assert_not_called()
            result=client.post(route,json=request,headers=write)
            self.assertEqual(result.status_code,200,result.json)
            self.assertTrue(result.json['released'])
            self.assertEqual(result.json['status']['executor_mode'],'manual')
            self.assertEqual(call.call_args.args[:2],('release',{'task_id':task}))
            call.return_value['head_serial_released']=False
            self.assertEqual(client.post(route,json=request,headers=write).status_code,409)

    def test_release_blocked_while_s100_or_home_is_active(self):
        task=self.execute()['task_id']
        self.service.config.update(mode='real',vla_enabled=True,allow_real_dispatch=True)
        request=dict(project='tianji',task_id=task)
        with patch.object(self.service.executor.nano,'call') as call, \
             patch.object(self.port,'check',return_value={'status':{'active_command_id':'another-navigation'}}):
            with self.assertRaisesRegex(ValueError,'S100_NAVIGATION_NOT_IDLE'):
                self.service.executor.release(request)
            self.service.executor.pending_home=dict(task_id=task, request_id='home-req')
            with self.assertRaisesRegex(ValueError,'停止确认'):
                self.service.executor.release(request)
            call.assert_not_called()

    def test_connect_distinguishes_recovery_from_unconfirmed_transport(self):
        self.service.config.update(mode='real', vla_enabled=True)
        client = create_app(self.service, 'write-secret', 'read-secret').test_client()
        auth = {'Authorization': 'Bearer write-secret', 'X-Project': 'tianji'}
        body = dict(project='tianji', task_id=None)
        recovery = 'PREVIOUS_CONTROLLER_SESSION_UNCONFIRMED'
        rejection = HTTPError('http://nano/', 409, 'blocked', {}, io.BytesIO(
            json.dumps(dict(error='recovery required', code=recovery)).encode()))
        with patch.dict('os.environ', {'TIANJI_VLA_TOKEN': 'dummy'}), \
             patch('brain.tianji_cleanup.executor_control.urlrequest.build_opener') as opener:
            opener.return_value.open.side_effect = rejection
            response = client.post('/api/executor/connect', json=body, headers=auth)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json['code'], recovery)
            opener.return_value.open.side_effect = TimeoutError()
            response = client.post('/api/executor/connect', json=body, headers=auth)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json['code'], 'EXECUTOR_CONNECTION_UNCONFIRMED')
        self.assertEqual(self.port.calls, [])

    def test_failure_detail_uses_original_read_only_command_and_keeps_recovery(self):
        task_id, command = 'test-task', 'test-command'
        attempt = dict(step_id='PAIR_GRASP_LEFT', command_id=command, request={'skill': 'grasp_trash'})
        snapshot = dict(task_id=task_id, state='recovery_required', open_command_id=command,
                        blocked_reason='timeout', steps={'PAIR_GRASP_LEFT': {'attempts': [attempt]}})
        message = 'RuntimeError:remote inference error: <urlopen error [Errno 111] Connection refused>'
        reply = dict(command_id=command, terminal='failed', stopped=True, resources_released=True,
                     raw=dict(task_id=task_id, command_id=command, error=dict(code='CONTROLLER_FAULT', message=message)),
                     evidence=dict(identity_ok=True, time_ok=True))
        with patch.object(self.service.runtime, 'snapshot', return_value=snapshot), \
             patch.object(self.service.runtime, 'public_status', side_effect=lambda: dict(task_id=task_id, state='recovery_required')), \
             patch.object(self.port, 'query', return_value=reply) as query:
            self.service.observe_failure_once()
            query.assert_called_once_with(command, attempt['request'])
            status = self.service.status()
            detail = status['failure_diagnostic']
            self.assertEqual(status['state'], 'recovery_required')
            self.assertEqual(detail['summary'], 'VLA 推理后端拒绝连接')
            self.assertEqual(detail['message'], message)
            self.assertTrue(detail['original_stop_confirmed'])
            snapshot['open_command_id'] = 'another-command'
            self.assertNotIn('failure_diagnostic', self.service.status())
        self.assertEqual(self.port.calls, [])

    def test_stop_reaches_gateway_while_nano_connect_is_slow(self):
        self.service.config.update(mode='real', vla_enabled=True)
        entered, resume = threading.Event(), threading.Event()
        failures = []
        def slow_connect(*args):
            entered.set()
            if not resume.wait(2):
                raise RuntimeError('TEST_CONNECT_TIMEOUT')
            return {'ready': True}
        def connect():
            try:
                self.service.executor.connect(dict(project='tianji', task_id=None))
            except ValueError as exc:
                failures.append(str(exc))
        with patch.object(self.service.executor.nano, 'call', side_effect=slow_connect):
            worker = threading.Thread(target=connect)
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                result = self.service.stop(dict(project='tianji', task_id=None))
                self.assertTrue(result['executor_connection_cancelled'])
            finally:
                resume.set()
                worker.join(3)
        self.assertEqual(failures, ['任务状态已变化，未交接控制权'])
        self.assertFalse(self.service.status()['executor_connect_in_progress'])

    def test_home_timeout_preserves_stop_identity_until_matching_terminal_receipt(self):
        task = self.execute()['task_id']
        self.service.config.update(mode='real', vla_enabled=True, allow_real_dispatch=True)
        body = dict(task_id=task, request_id='home-timeout')
        control = self.service.executor
        with patch.object(self.port, 'navigation_status', return_value={'active_command_id': None}), \
             patch.object(control.nano, 'call', side_effect=ValueError('response lost')):
            with self.assertRaisesRegex(ValueError, 'response lost'):
                control.home(dict(project='tianji', **body))
        self.assertEqual(json.loads(control.home_file.read_text()), body)
        with patch.object(control.nano, 'call', return_value={'stop_requested': True}) as call:
            self.assertTrue(self.service.stop(dict(project='tianji', task_id=task))['home_stop_requested'])
            self.assertEqual(call.call_args.args[:2], ('home/stop', body))
            call.return_value = dict(body, request_id='different', state='failed')
            control.reconcile_home()
            self.assertTrue(self.service.status()['home_in_progress'])
            call.return_value = dict(body, state='cancelled')
            control.reconcile_home()
            self.assertFalse(self.service.status()['home_in_progress'])
            self.assertFalse(control.home_file.exists())

    def test_stop_without_owned_task_does_not_touch_executor(self):
        result=self.service.stop(dict(project='tianji',task_id=None));self.assertFalse(result['accepted']);self.assertEqual(self.port.calls,[])


if __name__=='__main__':unittest.main()
