"""Composition and thin API; the unchanged TaskRuntime is the only task writer."""
from copy import deepcopy
from datetime import datetime,timezone
import hashlib
import json
import os
from pathlib import Path
import re
import threading
from .workflow import ShortPolicy,build_steps
from .vision import FixtureVision,RealVision
from .ports import FixturePorts,RealPorts


# The code checkout must itself carry ISOLATED_TIANJI_INSTANCE; tests point this at a marked temp root.
INSTALL_ROOT=Path(__file__).resolve().parents[3]


def configure_workspace(root):
    root=Path(root).resolve();installed=INSTALL_ROOT
    if not (installed/'ISOLATED_TIANJI_INSTANCE').is_file() or not root.is_relative_to(installed):raise ValueError('ISOLATED_WORKSPACE_REQUIRED')
    if not(root/'ISOLATED_TIANJI_INSTANCE').is_file():raise ValueError('ISOLATED_MARKER_REQUIRED')
    for name in ('data','logs','reports','config'):
        p=root/name;p.mkdir(parents=True,exist_ok=True)
        if p.is_symlink() or not p.resolve().is_relative_to(root):raise ValueError('WORKSPACE_LINK_ESCAPE')
    os.environ['CONNECTION_WORKSPACE']=str(root)
    for name,file in [('FQ_EXECUTION_STATE','execution.json'),('FQ_EXECUTION_LOCK','execution.lock'),('FQ_EXECUTION_BLOCK','execution.blocked')]:
        os.environ[name]=str(root/'data/system'/file)
    for name in ('MASTER_URL','LARK_BRAIN_URL','CONNECTION_OPS_URL'):os.environ.pop(name,None)
    return root


class CleanupService:
    def __init__(self,root,config,*,port=None,vision=None):
        self.root=configure_workspace(root);self.config=deepcopy(config);self.lock=threading.RLock();self.worker=None
        mode=config.get('mode')
        if mode not in ('offline','real'):raise ValueError('EXPLICIT_TIANJI_MODE_REQUIRED')
        if mode=='real':
            from urllib.parse import urlsplit
            if config.get('allow_real_dispatch') is not True:raise ValueError('REAL_DISPATCH_NOT_AUTHORIZED')
            for name in ('nav_url','vla_url','camera_url'):
                u=urlsplit(config.get(name,''))
                if u.scheme not in ('http','https') or u.hostname!='192.168.31.150':raise ValueError('ONLY_EXPLICIT_TIANJI_JETSON_ENDPOINTS_ALLOWED:'+name)
            if not (config.get('vlm') or {}).get('robot_serial'):raise ValueError('TIANJI_ROBOT_IDENTITY_REQUIRED')
            from brain.adapters.tianji_camera import TianjiHeadCamera
            self.port=port or RealPorts(config)
            self.vision=vision or RealVision(TianjiHeadCamera(config['camera_url']),config['vlm'])
        else:
            if config.get('allow_real_dispatch') is not False:raise ValueError('OFFLINE_MUST_EXPLICITLY_DISABLE_REAL_DISPATCH')
            self.port=port or FixturePorts(config);self.vision=vision or FixtureVision()
        from brain.kernel.runtime import TaskRuntime
        from brain.storage.tasks import KernelStore
        self.runtime=TaskRuntime(KernelStore(self.root/'data/tasks'),self.port,policy=ShortPolicy(),
            release_reader=lambda config,package:dict(version_id='tianji.short.2to3.v1',rules=[]),
            config={},package='tianji_cleanup')
        loaded=self.runtime.snapshot()
        if loaded.get('task_id') and loaded.get('execution_backend')!='tianji_cleanup_'+mode:
            raise ValueError('TASK_STORE_MODE_MISMATCH_DO_NOT_REUSE')
        # Restore the ledger only. Never restart planning or physical actions on boot.
    def status(self):
        value=self.runtime.snapshot();result=self.runtime.public_status()
        result.update(instance='tianji-cleanup-isolated',mode=self.config['mode'],physical_execution=self.config['mode']=='real',
            workflow='2 -> VLM near-arm selection -> grasp -> original point 3 -> same-arm dispose action',
            initial_position='USER_DECLARED_POINT_2',disposal_effect='NOT_EVALUATED',table_cleaned=None,
            workflow_finished=value.get('state')=='succeeded',real_robot_outcome_verified=False if self.config['mode']=='offline' else None)
        result['execution_target']=value.get('execution_target');result['phase_specs']=value.get('phase_specs',[])
        return result
    def validate(self,body,*,allowed_initial_waypoints=(2,)):
        allowed={'task_id','task','initial_waypoint','object_description','leave_untouched'}
        if self.config['mode']=='offline':allowed.add('fixture_target_side')
        if not isinstance(body,dict) or set(body)-allowed:raise ValueError('INVALID_TASK_REQUEST')
        if body.get('task') not in ('清理桌面（天机）','天机2-3短流程'):raise ValueError('ONLY_TIANJI_SHORT_TASK_ALLOWED')
        point=body.get('initial_waypoint')
        if type(point) is not int or point not in allowed_initial_waypoints:
            raise ValueError('INITIAL_POINT_2_DECLARATION_REQUIRED' if allowed_initial_waypoints==(2,)
                             else 'INITIAL_POINT_2_OR_3_DECLARATION_REQUIRED')
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}',str(body.get('task_id',''))):raise ValueError('INVALID_TASK_ID')
        text=body.get('object_description')
        if not isinstance(text,str) or not text.strip() or len(text)>1024:raise ValueError('EXPLICIT_TARGET_DESCRIPTION_REQUIRED')
        untouched=body.get('leave_untouched',[])
        if not isinstance(untouched,list) or len(untouched)>10 or any(not isinstance(x,str)or not x.strip()or len(x)>256 for x in untouched):raise ValueError('INVALID_UNTOUCHED_CONSTRAINTS')
        return deepcopy(body)
    def publish(self,body):
        body=self.validate(body)
        with self.lock:
            previous=self.runtime.snapshot()
            if previous.get('task_id')==body['task_id']:
                if previous.get('execution_target')!=body:raise ValueError('TASK_ID_CONFLICT')
                return dict(accepted=True,replayed=True,status=self.status())
            if self.worker and self.worker.is_alive():raise ValueError('ISOLATED_TASK_BUSY')
            self.runtime.open_task(body['task_id'],task_desc=body['task'],planning=True,
                execution_backend='tianji_cleanup_'+self.config['mode'],execution_target=body,reflection_enabled=False,
                origin=dict(entry='isolated_tianji_http_api'))
            accepted=datetime.now(timezone.utc).isoformat()
            def planner():
                selection,image=self.vision.observe(body,accepted);self.port.preflight(selection)
                graph=self.port.graph();steps=build_steps(body,selection,graph)
                folder=self.root/'data/evidence'/body['task_id'];folder.mkdir(parents=True,exist_ok=True)
                (folder/'selection.json').write_text(json.dumps(selection,ensure_ascii=False,indent=2))
                if image:(folder/'source_head.jpg').write_bytes(image)
                return steps
            def run():
                try:self.runtime.plan(planner);self.runtime.drive()
                except Exception as exc:self.runtime.fail_closed(str(exc))
            self.worker=threading.Thread(target=run,daemon=True,name='tianji-short-runtime');self.worker.start()
            return dict(accepted=True,replayed=False,status=self.status())
    def owned(self,task_id):
        if task_id!=self.runtime.snapshot().get('task_id'):raise ValueError('TASK_ID_MISMATCH')
    def control(self,action,task_id):
        with self.lock:
            self.owned(task_id)
            if action=='pause':self.runtime.request_pause(wait_for_stop=True)
            elif action=='continue':
                if self.worker and self.worker.is_alive():raise ValueError('PREVIOUS_WORKER_STILL_ACTIVE')
                if self.runtime.state=='paused':self.runtime.resume_paused()
                else:self.runtime.requery()
                self.worker=threading.Thread(target=self.runtime.drive,daemon=True);self.worker.start()
            elif action=='cancel':
                snapshot=self.runtime.snapshot();command=snapshot.get('open_command_id')
                request=next((a['request'] for v in snapshot.get('steps',{}).values() for a in v.get('attempts',[]) if a.get('command_id')==command),None)
                # Close future dispatch FIRST using the existing runtime. Then
                # request stop only for that task's frozen original command.
                self.runtime.request_cancel()
                if command and request:
                    self.port.cancel(command,request)
                    try:self.runtime.reconcile_cancelled_resources()
                    except Exception:pass  # Unknown remains unknown in the ledger.
            else:raise ValueError('UNKNOWN_CONTROL')
            return self.status()


def create_app(service,token):
    from flask import Flask,request,jsonify
    import secrets
    app=Flask('tianji-cleanup-isolated')
    @app.before_request
    def auth():
        if request.path=='/health':return None
        if not secrets.compare_digest(request.headers.get('Authorization',''),'Bearer '+token):return jsonify(error='UNAUTHORIZED'),401
    @app.errorhandler(Exception)
    def error(exc):return jsonify(error=str(exc),accepted=False,instance='tianji-cleanup-isolated'),409
    @app.get('/health')
    def health():return jsonify(status='ok',instance='tianji-cleanup-isolated',mode=service.config['mode'],physical_execution=service.config['mode']=='real',auto_dispatch=False)
    @app.get('/api/sops')
    def sops():return jsonify(sops=[dict(id='tianji.cleanup.short_2to3',version='1',triggers=['清理桌面（天机）','天机2-3短流程'],steps=['GRASP_AT_2','NAVIGATE_TO_3','DISPOSE_AT_3'],disposal_effect_check=False)])
    @app.get('/api/task_status')
    def status():
        if request.args.get('task_id'):service.owned(request.args['task_id'])
        return jsonify(service.status())
    @app.post('/publish_task')
    def publish():return jsonify(service.publish(request.get_json()))
    def control(action):
        body=request.get_json()
        if not isinstance(body,dict) or set(body)!={'task_id'}:raise ValueError('EXACT_TASK_ID_REQUIRED')
        return jsonify(service.control(action,body['task_id']))
    app.add_url_rule('/api/task_pause','pause',lambda:control('pause'),methods=['POST'])
    app.add_url_rule('/api/task_continue','continue',lambda:control('continue'),methods=['POST'])
    app.add_url_rule('/api/task_cancel','cancel',lambda:control('cancel'),methods=['POST'])
    return app
