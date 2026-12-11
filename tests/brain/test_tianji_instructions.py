"""Natural language ingress with fake interpretation and physical transports."""
from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from brain.tianji_cleanup.nav_phone import PhoneNavigationService,create_app
from brain.tianji_cleanup.instructions import validate_interpretation
from brain.tianji_cleanup.ports import FixturePorts
from brain.tianji_cleanup.vision import FixtureVision

ROOT=Path(__file__).resolve().parents[2]


class Language:
    def __init__(self):self.value=dict(kind='navigate',goal=2,object_description='',leave_untouched=[],reason='导航到2号位');self.calls=[]
    def interpret(self,text,*,initial_waypoint=None):self.calls.append(dict(text=text,initial_waypoint=initial_waypoint));return deepcopy(self.value)


class Tests(unittest.TestCase):
    def setUp(self):
        self.env=patch.dict(os.environ);self.env.start();self.addCleanup(self.env.stop)  # configure_workspace rewrites process env
        self.temp=tempfile.TemporaryDirectory();root=Path(self.temp.name);(root/'ISOLATED_TIANJI_INSTANCE').touch();self.install=patch('brain.tianji_cleanup.service.INSTALL_ROOT',root);self.install.start();self.addCleanup(self.install.stop)
        self.config=json.loads((ROOT/'config/tianji_cleanup_short.json').read_text());self.config['vla_enabled']=True
        self.port=FixturePorts(self.config);self.language=Language()
        self.service=PhoneNavigationService(root,self.config,port=self.port,vision=FixtureVision(),language=self.language)
    def tearDown(self):
        if self.service.worker:self.service.worker.join(3)
        for h in self.service.logger.handlers[:]:h.close();self.service.logger.removeHandler(h)
        self.temp.cleanup()
    def body(self,ident='language-test',point=None):
        return dict(project='tianji',task_id=ident,text='导航到2号位',initial_waypoint=point)
    def cleanup(self):
        self.language.value=dict(kind='cleanup',goal=None,object_description='the blue cup with the white lid',
            leave_untouched=['the brown cup'],reason='抓蓝色白盖杯，导航到3并投放，棕色杯保持不动')
    def execute(self,body):
        result=self.service.publish_instruction(body);self.service.worker.join(3);return result,self.service.status()
    def test_navigation_and_idempotence_use_original_runtime(self):
        result,status=self.execute(self.body());self.assertEqual(status['state'],'succeeded')
        self.assertEqual(self.port.calls[0]['skill'],'navigate');self.assertEqual(status['task_kind'],'instruction')
        self.assertIsNone(self.language.calls[0]['initial_waypoint'])
        self.assertTrue(self.service.publish_instruction(self.body())['replayed']);self.assertEqual(len(self.language.calls),1)
        changed=self.body();changed['text']='导航到1号位'
        with self.assertRaisesRegex(ValueError,'CONFLICT'):self.service.publish_instruction(changed)
    def test_cleanup_keeps_target_exclusions_and_same_arm(self):
        self.cleanup();body=self.body(point=2);body['text']='把蓝色白盖杯扔掉，棕色杯不要动'
        _,status=self.execute(body);self.assertEqual(status['state'],'succeeded',status)
        self.assertEqual([x['skill'] for x in self.port.calls],['grasp_trash','navigate','dispose_trash'])
        grasp,_,dispose=self.port.calls
        self.assertEqual(grasp['body']['arm'],dispose['body']['arm'])
        self.assertIn('blue cup with the white lid',grasp['body']['prompt']);self.assertIn('brown cup',dispose['body']['prompt'])
        self.assertEqual(self.language.calls[0]['initial_waypoint'],2)
        self.assertIn('已收到GUI',status['interpretation'])
    def test_cleanup_display_uses_validated_gui_declaration(self):
        self.cleanup();self.language.value['reason']='未说明机器人当前是否已在桌点2'
        _,status=self.execute(self.body(point=2))
        self.assertEqual(status['state'],'succeeded')
        self.assertIn('已收到GUI',status['interpretation'])
        self.assertNotIn('未说明',status['interpretation'])

    def test_cleanup_without_declared_point_does_not_move(self):
        self.cleanup();_,status=self.execute(self.body());self.assertEqual(self.port.calls,[])
        self.assertIn('2号',status['blocked_reason'])
    def test_clarification_does_not_invent_a_target(self):
        self.language.value.update(kind='clarify',goal=None,reason='请说明要清理哪个杯子')
        _,status=self.execute(self.body());self.assertEqual(self.port.calls,[]);self.assertIn('哪个杯子',status['blocked_reason'])
    def test_cancel_and_busy_while_language_model_is_pending(self):
        entered=threading.Event();release=threading.Event()
        def delayed(text,*,initial_waypoint=None):entered.set();release.wait(2);return self.language.value
        self.language.interpret=delayed
        self.service.publish_instruction(self.body());self.assertTrue(entered.wait(1))
        with self.assertRaisesRegex(ValueError,'BUSY'):self.service.publish(self.body_navigation())
        self.service.stop(dict(project='tianji',task_id='language-test'));release.set();self.service.worker.join(3)
        self.assertEqual(self.port.calls,[]);self.assertEqual(self.service.status()['state'],'cancelled')
    def body_navigation(self):return dict(project='tianji',task_id='competing',goal=1)
    def test_http_auth_and_wrong_project_cannot_dispatch(self):
        c=create_app(self.service,'control','monitor').test_client()
        self.assertEqual(c.post('/api/instructions',json=self.body(),headers={'Authorization':'Bearer monitor','X-Project':'tianji'}).status_code,401)
        self.assertEqual(c.post('/api/instructions',json=self.body(),headers={'Authorization':'Bearer control','X-Project':'g1'}).status_code,403)
        self.assertEqual(self.port.calls,[])
        self.assertEqual(c.post('/api/instructions',json=self.body(),headers={'Authorization':'Bearer control','X-Project':'tianji'}).status_code,200)
        self.service.worker.join(3)
        self.assertEqual(c.get('/api/tasks/language-test',headers={'Authorization':'Bearer monitor'}).json['state'],'succeeded')
    def test_history_is_query_only_and_cannot_replay(self):
        self.execute(self.body());self.execute(self.body('second'))
        summary=self.service.instruction_status('language-test')
        self.assertTrue(summary['historical']);self.assertEqual(summary['state'],'succeeded')
        with self.assertRaisesRegex(ValueError,'HISTORICAL'):self.service.publish_instruction(self.body())
        self.assertEqual(len(self.port.calls),2)
    def test_model_output_cannot_supply_other_endpoints_or_invalid_goal(self):
        value=deepcopy(self.language.value);value['url']='http://other'
        with self.assertRaises(ValueError):validate_interpretation(value)
        for goal in [True,4,'2']:
            value=deepcopy(self.language.value);value['goal']=goal
            with self.assertRaises(ValueError):validate_interpretation(value)
    def test_vla_manual_mode_survives_restart_and_keeps_navigation_available(self):
        self.execute(self.body())
        self.service.executor.set_mode(dict(project='tianji',task_id='language-test',mode='manual'))
        self.assertTrue(self.service.publish_instruction(self.body())['replayed'])
        restarted=PhoneNavigationService(self.service.root,self.config,port=self.port,vision=FixtureVision(),language=self.language)
        self.assertEqual(restarted.status()['executor_mode'],'manual')
        self.assertFalse(restarted.readiness.get('vla')['ready'])
        self.execute(self.body('new-nav'))
        self.assertEqual(len(self.port.calls),2)
        self.cleanup()
        _,status=self.execute(self.body('new-mixed',2))
        self.assertNotEqual(status['state'],'succeeded')
        self.assertEqual(len(self.port.calls),2)

    def test_release_mode_refuses_unconfirmed_task_and_monitor_token(self):
        entered=threading.Event();release=threading.Event()
        def delayed(text,*,initial_waypoint=None):entered.set();release.wait(2);return self.language.value
        self.language.interpret=delayed;self.service.publish_instruction(self.body());self.assertTrue(entered.wait(1))
        try:
            with self.assertRaisesRegex(ValueError,'STOP_NOT_CONFIRMED'):self.service.executor.set_mode(dict(project='tianji',task_id='language-test',mode='manual'))
            c=create_app(self.service,'control','monitor').test_client()
            self.assertEqual(c.post('/api/executor-mode',json=dict(project='tianji',task_id='language-test',mode='manual'),headers={'Authorization':'Bearer monitor','X-Project':'tianji'}).status_code,401)
        finally:
            self.service.stop(dict(project='tianji',task_id='language-test'));release.set()


class PlannerContextTests(unittest.TestCase):
    def test_gui_declaration_is_forwarded_to_model_separately_from_user_text(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock,patch
        from brain.tianji_cleanup.instructions import LanguagePlanner
        client=MagicMock()
        value=dict(kind='cleanup',goal=None,object_description='blue cup',leave_untouched=[],reason='清理蓝杯')
        client.return_value.chat.completions.create.return_value.choices[0].message.content=json.dumps(value)
        with patch.dict('os.environ',TIANJI_VLM_TOKEN='test'),patch.dict('sys.modules',openai=SimpleNamespace(OpenAI=client)):
            planner=LanguagePlanner(dict(base_url='http://language.invalid/v1',model='test'))
            for point in (2,None):
                planner.interpret('把蓝杯扔掉',initial_waypoint=point)
                messages=client.return_value.chat.completions.create.call_args.kwargs['messages']
                self.assertEqual(messages[1]['role'],'system')
                context=json.loads(messages[1]['content'].split(': ',1)[1])
                self.assertEqual(context['initial_waypoint'],point)
                self.assertEqual(messages[-1],dict(role='user',content='把蓝杯扔掉'))
            for bad in (True,'2',1):
                with self.assertRaisesRegex(ValueError,'INVALID_INITIAL_WAYPOINT'):
                    planner.interpret('把蓝杯扔掉',initial_waypoint=bad)


if __name__=='__main__':unittest.main()
