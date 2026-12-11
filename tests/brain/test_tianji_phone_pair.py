"""Exercise the phone pair option through Runtime without hardware."""
from types import SimpleNamespace
from unittest.mock import Mock
from tests.brain import test_tianji_phone_navigation as phone_tests
from brain.tianji_cleanup.ports import RealPorts


class PairTests(phone_tests.Tests):
    def pair_request(self,ident):
        return dict(project='tianji',task_id=ident,task='清理桌面（天机）',
                    initial_waypoint=2,cleanup_mode='pair_grasp',
                    leave_untouched=['the brown cup'])

    def prepare_pair(self,sides):
        self.service.config['vla_enabled']=True
        result=[(dict(arm=side,frame=dict(frame_id=side)),b'') for side in sides]
        self.service.vision=SimpleNamespace(observe=Mock(side_effect=result))

    def test_pair_grasps_only_the_two_selected_sides(self):
        self.prepare_pair(('right','left'))
        self.service.publish_cleanup(self.pair_request('pair-test'))
        self.service.worker.join(3)
        status=self.service.status()
        self.assertEqual(status['state'],'succeeded',status)
        self.assertEqual(status['cleanup_mode'],'pair_grasp')
        self.assertEqual([call['skill'] for call in self.port.calls],['grasp_trash','grasp_trash'])
        first,second=self.port.calls
        self.assertEqual([first['body']['arm'],second['body']['arm']],['right','left'])
        self.assertEqual(first['body']['prompt'],'Use the right arm to pick up the clear bottle with the green label and the white cap. Leave the brown cup untouched.')
        self.assertEqual(second['body']['prompt'],'Use the left arm to pick up the Luckin Coffee cup. Leave the brown cup untouched.')
        self.assertEqual(second['prior_object'],'pair-cestbon')

    def test_right_arm_goes_first_when_cestbon_is_on_the_left(self):
        self.prepare_pair(('left','right'))
        self.service.publish_cleanup(self.pair_request('pair-cestbon-left'))
        self.service.worker.join(3)
        self.assertEqual(self.service.status()['state'],'succeeded')
        self.assertEqual([(c['body']['object_id'],c['body']['arm']) for c in self.port.calls],
                         [('pair-luckin','right'),('pair-cestbon','left')])
        self.assertEqual(self.port.calls[1]['prior_object'], 'pair-luckin')

    def test_grasp_only_keeps_single_grasp_and_blocks_disposal_workflow(self):
        self.prepare_pair(('left',))
        self.service.config['grasp_only'] = True
        body = dict(self.pair_request('single-grasp-fixture'), object_description='the clear bottle')
        with self.assertRaisesRegex(ValueError, '投放流程暂不可用'):
            self.service.publish_cleanup(dict(body, cleanup_mode='single'))
        self.service.publish_cleanup(dict(body, cleanup_mode='single_grasp'))
        self.service.worker.join(3)
        self.assertEqual(self.service.status()['state'], 'succeeded')
        self.assertTrue(self.service.status()['grasp_only'])
        self.assertEqual([call['skill'] for call in self.port.calls], ['grasp_trash'])
        self.assertEqual(self.port.calls[0]['body']['arm'], 'left')

    def test_pair_cleanup_runs_five_steps_in_order_and_keeps_held_identity(self):
        self.prepare_pair(('right','left'))
        self.port.preflight_pair_cleanup = Mock()
        self.service.publish_cleanup(dict(self.pair_request('pair-cleanup'),cleanup_mode='pair_cleanup'))
        self.service.worker.join(3)
        self.assertEqual(self.service.status()['state'],'succeeded',self.service.status())
        self.port.preflight_pair_cleanup.assert_called_once()
        self.assertEqual([call['skill'] for call in self.port.calls],
                         ['grasp_trash','grasp_trash','navigate','dispose_trash','dispose_trash'])
        nav, first, second = self.port.calls[2:]
        self.assertEqual([c['body']['target_area'] for c in self.port.calls[:2]],
                         ['office_waypoint_2_pair_cleanup'] * 2)
        self.assertEqual(nav['body']['target_id'],'office_waypoint_3')
        self.assertEqual(nav['pair_hold'],{'right':'pair-cestbon','left':'pair-luckin'})
        self.assertEqual(first['pair_hold'],nav['pair_hold'])
        self.assertEqual(second['pair_hold'],{'right':'pair-cestbon'})
        self.assertEqual([first['body']['arm'],second['body']['arm']],['left','right'])

    def test_pair_cleanup_preflight_accepts_current_executor_contract(self):
        port = RealPorts.__new__(RealPorts)
        ops = {name: dict(configured=True, arms=['left','right'], executor_client=client, completion='hil_serl')
               for name, client in (('grasp_trash','lerobot_rtc'),('dispose_trash','serial'))}
        port.grasp = SimpleNamespace(check=lambda: {'capabilities': {'pair_cleanup':True, 'operations':ops}})
        port.preflight_pair_cleanup()
        ops['dispose_trash']['configured'] = False
        with self.assertRaisesRegex(ValueError,'PAIR_CLEANUP_POLICY_UNAVAILABLE:dispose_trash'):
            port.preflight_pair_cleanup()

    def test_pair_cleanup_blocks_dispatch_when_model_is_unavailable(self):
        self.prepare_pair(('right','left'))
        self.port.preflight_pair_cleanup = Mock(side_effect=ValueError('PAIR_CLEANUP_EXECUTOR_UNAVAILABLE'))
        with self.assertRaisesRegex(ValueError, 'PAIR_CLEANUP_EXECUTOR_UNAVAILABLE'):
            self.service.publish_cleanup(dict(self.pair_request('pair-blocked'),cleanup_mode='pair_cleanup'))
        self.assertEqual(self.port.calls,[])
        self.assertIsNone(self.service.worker)

    def test_pair_cleanup_does_not_dispose_after_failed_navigation(self):
        self.prepare_pair(('left','right'))
        self.port.preflight_pair_cleanup = Mock()
        self.port.config['fixture_fault'] = 'navigate_failure'
        self.service.publish_cleanup(dict(self.pair_request('pair-nav-failed'),cleanup_mode='pair_cleanup'))
        self.service.worker.join(3)
        self.assertEqual([call['skill'] for call in self.port.calls],
                         ['grasp_trash','grasp_trash','navigate'])
        self.assertNotEqual(self.service.status()['state'],'succeeded')

    def test_pair_grasp_at_point_three_keeps_right_first_and_uses_point_three_scope(self):
        self.prepare_pair(('left','right'))
        self.service.publish_cleanup(dict(self.pair_request('pair-point-three'),initial_waypoint=3))
        self.service.worker.join(3)
        self.assertEqual(self.service.status()['state'],'succeeded')
        self.assertEqual([call['skill'] for call in self.port.calls],['grasp_trash','grasp_trash'])
        self.assertEqual([call['body']['arm'] for call in self.port.calls],['right','left'])
        self.assertEqual([call['body']['target_area'] for call in self.port.calls],
                         ['office_waypoint_3_pair_grasp'] * 2)

    def test_only_pair_grasp_can_start_at_point_three(self):
        self.prepare_pair(())
        for mode, point in [('single_grasp',3),('single',3),('pair_cleanup',3),('pair_grasp',1)]:
            body=dict(self.pair_request('invalid-start'), cleanup_mode=mode, initial_waypoint=point,
                      object_description='the clear bottle')
            with self.assertRaisesRegex(ValueError,'INITIAL_POINT_2'):
                self.service.publish_cleanup(body)
        self.assertFalse(self.port.calls)

    def test_same_side_dispatches_nothing(self):
        self.prepare_pair(('left','left'))
        self.service.publish_cleanup(self.pair_request('pair-same'))
        self.service.worker.join(3)
        self.assertFalse(self.port.calls)

    def test_pair_checks_refresh_side_and_respects_stop_before_post(self):
        port=RealPorts.__new__(RealPorts)
        port.config={'allow_real_dispatch':True}
        req=dict(body=dict(arm='right',task_id='test',target_area='scope',command_id='known'),
                 prior_object='cup1',target='cup2',leave_untouched=[])
        hold=dict(task_id='test',target_area='scope',object_id='cup1')
        port.grasp=SimpleNamespace(check=lambda:dict(capabilities={'pair_grasp':True},
                           control_status=dict(ready=True,holding_by_arm={'left':hold},controller_hold_alive=True)),
                           submit=Mock())
        vision=SimpleNamespace(observe=Mock(return_value=(dict(arm='left'),b'')))
        with self.assertRaisesRegex(ValueError,'PAIR_GRASP_TARGET_CHANGED_SIDE'):
            port.submit_pair('known',req,vision,self.service.send_current_pair_grasp)
        vision.observe.return_value=(dict(arm='right'),b'')
        with self.assertRaisesRegex(ValueError,'PAIR_GRASP_NO_LONGER_AUTHORIZED'):
            port.submit_pair('known',req,vision,self.service.send_current_pair_grasp)
        port.grasp.submit.assert_not_called()
