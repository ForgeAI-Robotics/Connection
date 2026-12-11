"""No-device tests of the isolated short SOP and unchanged Runtime ownership."""
from copy import deepcopy
from datetime import datetime,timedelta,timezone
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from brain.tianji_cleanup.service import CleanupService,create_app
from brain.tianji_cleanup.ports import DisposeActionAdapter
from brain.tianji_cleanup.vision import FixtureVision,choose_arm
from contracts.tianji_manipulation import IDENTITY_FIELDS

ROOT=Path(__file__).resolve().parents[2]


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.env=patch.dict(os.environ);self.env.start();self.addCleanup(self.env.stop)  # configure_workspace rewrites process env
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name);(self.root/'ISOLATED_TIANJI_INSTANCE').touch();self.install=patch('brain.tianji_cleanup.service.INSTALL_ROOT',self.root);self.install.start();self.addCleanup(self.install.stop)
        self.config=json.loads((ROOT/'config/tianji_cleanup_short.json').read_text());self.service=CleanupService(self.root,self.config)
    def tearDown(self):
        if self.service.worker:self.service.worker.join(timeout=3)
        self.temp.cleanup()
    def request(self,side='right',ident='short-001'):
        return dict(task='清理桌面（天机）',task_id=ident,initial_waypoint=2,object_description='the blue cup with the white lid',leave_untouched=['the brown cup'],fixture_target_side=side)
    def run_task(self,request=None):
        self.service.publish(request or self.request());self.service.worker.join(timeout=5)
        self.assertFalse(self.service.worker.is_alive());return self.service.status()
    def test_right_and_left_are_selected_by_image_half(self):
        for side in ['right','left']:
            result=self.run_task(self.request(side,'case-'+side));self.assertEqual(result['state'],'succeeded')
            calls=self.service.port.calls[-3:];self.assertEqual([r['skill'] for r in calls],['grasp_trash','navigate','dispose_trash'])
            for row in [calls[0],calls[2]]:
                self.assertEqual(row['body']['arm'],side);self.assertTrue(row['body']['prompt'].startswith('Use the '+side+' arm'))
                self.assertIn('brown cup',row['body']['prompt'])
            leg=next(r for r in self.config['fixture_graph']['agent_navigation_contract']['legs'] if r['target_id']=='office_waypoint_3')
            self.assertEqual(calls[1]['body']['goal_xyt'],leg['goal_xyt'])
            self.assertEqual(result['disposal_effect'],'NOT_EVALUATED');self.assertIsNone(result['table_cleaned'])
            self.assertEqual(self.service.runtime.snapshot()['holding'],'UNKNOWN_AFTER_DISPOSE')
    def test_target_on_image_midline_never_grasps(self):
        result=self.run_task(self.request('ambiguous'));self.assertEqual(result['state'],'recovery_required');self.assertEqual(self.service.port.calls,[])
    def test_grasp_failure_never_moves_base(self):
        self.service.port.config['fixture_fault']='grasp_trash_failure';result=self.run_task()
        self.assertEqual(result['state'],'recovery_required');self.assertEqual([v['skill'] for v in self.service.port.calls],['grasp_trash'])
    def test_navigation_stop_unknown_never_disposes(self):
        self.service.port.config['fixture_fault']='navigate_stop_unknown';result=self.run_task()
        self.assertEqual(result['state'],'recovery_required');self.assertEqual(len(self.service.port.calls),2)
    def test_dispose_stop_unknown_is_not_workflow_complete(self):
        self.service.port.config['fixture_fault']='dispose_trash_stop_unknown';result=self.run_task()
        self.assertEqual(result['state'],'recovery_required');self.assertFalse(result['workflow_finished'])
    def test_same_task_is_not_replayed_and_conflicting_request_is_rejected(self):
        request=self.request();self.run_task(request);self.assertTrue(self.service.publish(request)['replayed']);self.assertEqual(len(self.service.port.calls),3)
        request['object_description']='a different cup'
        with self.assertRaisesRegex(ValueError,'CONFLICT'):self.service.publish(request)
    def test_restart_restores_ledger_without_replaying_actions(self):
        request=self.request();self.run_task(request);second=CleanupService(self.root,self.config)
        self.assertEqual(second.status()['state'],'succeeded');self.assertEqual(second.port.calls,[])
        self.assertTrue(second.publish(request)['replayed']);self.assertEqual(second.port.calls,[])
    def test_cancel_during_vision_and_late_selection_do_not_dispatch(self):
        entered=threading.Event();release=threading.Event();original=self.service.vision
        class Slow:
            def observe(self,request,after):entered.set();release.wait(3);return original.observe(request,after)
        self.service.vision=Slow();self.service.publish(self.request());self.assertTrue(entered.wait(2))
        with self.assertRaises(ValueError):self.service.control('cancel','foreign')
        self.service.control('cancel','short-001');release.set();self.service.worker.join(3)
        self.assertEqual(self.service.status()['state'],'cancelled');self.assertEqual(self.service.port.calls,[])
    def test_api_only_registers_tianji_and_rejects_g1(self):
        client=create_app(self.service,'private-test').test_client();headers={'Authorization':'Bearer private-test'}
        self.assertEqual(client.get('/health').json['instance'],'tianji-cleanup-isolated')
        self.assertEqual(client.get('/api/sops').status_code,401)
        self.assertEqual(len(client.get('/api/sops',headers=headers).json['sops']),1)
        body=self.request();body['task']='开始接待';self.assertEqual(client.post('/publish_task',json=body,headers=headers).status_code,409)
        self.assertEqual(self.service.port.calls,[])
    def test_start_at_two_is_explicit_and_arm_cannot_be_forced(self):
        body=self.request();body['initial_waypoint']=1
        with self.assertRaises(ValueError):self.service.publish(body)
        body=self.request();body['arm']='right'
        with self.assertRaises(ValueError):self.service.publish(body)
    def test_no_real_fallback_without_explicit_tianji_configuration(self):
        cfg=deepcopy(self.config);cfg.update(mode='real',allow_real_dispatch=False)
        with self.assertRaises(ValueError):CleanupService(self.root,cfg)
        cfg.update(allow_real_dispatch=True,vla_url='http://192.168.31.144:18784',camera_url='http://192.168.31.144:18784')
        with self.assertRaisesRegex(ValueError,'ONLY_EXPLICIT_TIANJI'):CleanupService(self.root,cfg)


class VisionTests(unittest.TestCase):
    def test_waits_for_frame_after_task_boundary_before_vlm(self):
        from unittest.mock import MagicMock,patch
        from types import SimpleNamespace
        from brain.tianji_cleanup.vision import RealVision
        selected,_=FixtureVision().observe(dict(object_description='blue cup',fixture_target_side='left'),'')
        after=datetime.now(timezone.utc)-timedelta(seconds=.1)
        old=dict(selected['frame'],captured_at=(after-timedelta(seconds=.1)).isoformat())
        new=dict(selected['frame'],captured_at=(after+timedelta(seconds=.01)).isoformat())
        camera=MagicMock();camera.capture.side_effect=[(old,b'old'),(new,b'new')]
        cfg=dict(robot_serial=new['robot_serial'],base_url='http://vlm.invalid/v1',model='test',extra_body={'enable_thinking':False})
        client=MagicMock()
        with patch.dict('os.environ',TIANJI_VLM_TOKEN='test'),patch.dict('sys.modules',openai=SimpleNamespace(OpenAI=client)),patch('brain.tianji_cleanup.vision.time.sleep'):
            client.return_value.chat.completions.create.return_value.choices[0].message.content=json.dumps(selected['vlm'])
            result,image=RealVision(camera,cfg).observe(dict(object_description='blue cup'),after.isoformat())
            self.assertEqual(camera.capture.call_count,2);self.assertEqual(image,b'new');self.assertEqual(result['arm'],'left')
            self.assertEqual(client.return_value.chat.completions.create.call_args.kwargs['extra_body'],cfg['extra_body'])
    def test_no_new_frame_does_not_call_vlm(self):
        from unittest.mock import MagicMock,patch
        from types import SimpleNamespace
        from brain.tianji_cleanup.vision import RealVision
        camera=MagicMock();camera.capture.return_value=({'captured_at':'2020-01-01T00:00:00+00:00'},b'old')
        client=MagicMock()
        with patch('brain.tianji_cleanup.vision.time.monotonic',side_effect=[0.,3.]),patch.dict('sys.modules',openai=SimpleNamespace(OpenAI=client)):
            with self.assertRaisesRegex(ValueError,'NO_NEW_HEAD_FRAME'):
                RealVision(camera,{'robot_serial':'test'}).observe({},datetime.now(timezone.utc).isoformat())
            client.assert_not_called()
    def test_stale_frame_low_confidence_and_invalid_box_are_blocked(self):
        selection,_=FixtureVision().observe(dict(object_description='blue cup'),'')
        for fault in ['stale','confidence','box']:
            answer=deepcopy(selection['vlm']);frame=deepcopy(selection['frame'])
            if fault=='stale':frame['captured_at']=(datetime.now(timezone.utc)-timedelta(seconds=20)).isoformat()
            if fault=='confidence':answer['target_confidence']=.5
            if fault=='box':answer['target_bbox']=[.8,.2,.7,.4]
            with self.assertRaises(ValueError):choose_arm(answer,frame,'blue cup')

    def test_image_center_overrides_missing_or_contradictory_arm_detection(self):
        selection,_=FixtureVision().observe(dict(object_description='blue cup'),'')
        for x,side in [(.2,'left'),(.499,'left'),(.501,'right'),(.8,'right')]:
            answer=dict(target_found=True,target_confidence=.95,target_bbox=[x-.01,.2,x+.01,.4],
                        arm_identity_confidence=0,robot_arm_identities_confirmed=False,
                        arm_references=dict(left=None,right=None),nearest_arm='right' if side=='left' else 'left')
            result=choose_arm(answer,selection['frame'],'blue cup')
            self.assertEqual(result['arm'],side)
            self.assertEqual(result['selection_basis'],'USER_IMAGE_HORIZONTAL_HALF')
            self.assertAlmostEqual(result['target_center_normalized'][0],x)
            self.assertFalse(result['reachability_verified'])

    def test_qwen_grounding_scale_selects_the_actual_image_half(self):
        from brain.tianji_cleanup.vision import normalize_vlm_answer
        selection,_=FixtureVision().observe(dict(object_description='blue cup'),'')
        for box,side in [([734,86,865,338],'right'),([134,86,265,338],'left')]:
            answer=dict(target_found=True,target_confidence=.95,target_bbox=box)
            normalized=normalize_vlm_answer(answer,'qwen3-vl-plus')
            self.assertEqual(choose_arm(normalized,selection['frame'],'blue cup')['arm'],side)
            self.assertEqual(answer['target_bbox'],box)
        for box in ([400,86,600,338],[734,86,1001,338]):
            answer=dict(target_found=True,target_confidence=.95,target_bbox=box)
            with self.assertRaises(ValueError):
                choose_arm(normalize_vlm_answer(answer,'qwen3-vl-plus'),selection['frame'],'blue cup')

    def test_invalid_target_and_missing_frame_identity_remain_blocked(self):
        selection,_=FixtureVision().observe(dict(object_description='blue cup'),'')
        for fault in ['missing','not_found','nan_confidence','out_of_range','bool_coordinate','identity']:
            answer=deepcopy(selection['vlm']);frame=deepcopy(selection['frame'])
            if fault=='missing':answer.pop('target_bbox')
            if fault=='not_found':answer['target_found']=False
            if fault=='nan_confidence':answer['target_confidence']=float('nan')
            if fault=='out_of_range':answer['target_bbox']=[.8,.2,1.1,.4]
            if fault=='bool_coordinate':answer['target_bbox']=[True,.2,.9,.4]
            if fault=='identity':frame.pop('robot_serial')
            with self.subTest(fault=fault),self.assertRaises(ValueError):choose_arm(answer,frame,'blue cup')


class DisposeActionTests(unittest.TestCase):
    def raw(self):
        body=dict(contract_version='fq/reception-lan/v1',task_id='task-1',command_id='cmd-1',operation='dispose_trash',object_id='cup',target_area='office_waypoint_3',arm='right',prompt='Use the right arm to dispose of the cup.')
        now=datetime.now(timezone.utc);raw=dict(body,state='succeeded',execution_mode='direct',run_id='run-1',event_id='run-1:done',started_at=(now-timedelta(seconds=1)).isoformat(),completed_at=(now-timedelta(seconds=.1)).isoformat(),result=dict(execution_mode='direct',policy_stopped=True,publisher_stopped=True,action_port_released=True,success=False,released=False,bin_verified=False,object_at_target=False))
        return body,raw
    def test_landing_effect_is_unchecked_without_fabricating_success_fields(self):
        body,raw=self.raw();result=DisposeActionAdapter('http://127.0.0.1:9')._view('cmd-1',raw,body)
        self.assertTrue(result['evidence']['supports']);self.assertFalse(result['evidence']['disposal_effect_evaluated']);self.assertFalse(result['raw']['result']['bin_verified']);self.assertEqual(result['evidence']['grade'],'action')
    def test_identity_and_stopping_remain_required(self):
        body,raw=self.raw();raw['arm']='left';result=DisposeActionAdapter('http://127.0.0.1:9')._view('cmd-1',raw,body);self.assertFalse(result.get('stopped'))
        body,raw=self.raw();raw['result']['publisher_stopped']=False;result=DisposeActionAdapter('http://127.0.0.1:9')._view('cmd-1',raw,body);self.assertFalse(result['evidence']['supports'])

if __name__=='__main__':unittest.main()
