"""Jetson executor transport and ownership for the Tianji phone gateway."""
from datetime import datetime, timezone
import json
import os
import re
from urllib import error as urlerror, request as urlrequest

PROJECT = 'tianji'
RECOVERY_BLOCKER='PREVIOUS_CONTROLLER_SESSION_UNCONFIRMED'


class ExecutorConnectionError(ValueError):
    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


class NanoExecutor:
    def __init__(self, config):
        self.config = config

    def call(self, action, body, timeout, unconfirmed):
        if self.config.get('mode') != 'real' or self.config.get('vla_enabled') is not True:
            raise ValueError('VLA_NOT_CONFIGURED')
        token = os.environ.get('TIANJI_VLA_TOKEN')
        if not token:
            raise ValueError('VLA_CONTROL_TOKEN_UNAVAILABLE')
        req = urlrequest.Request('http://192.168.31.150:8096/v1/executor/'+action,
            data=json.dumps(body, ensure_ascii=False).encode(),
            headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'})
        try:
            # A fixed Nano LAN endpoint must bypass workstation proxy settings.
            opener = urlrequest.build_opener(urlrequest.ProxyHandler({}))
            with opener.open(req, timeout=timeout) as response:
                return json.load(response)
        except urlerror.HTTPError as exc:
            try:
                payload = json.load(exc)
                detail = payload.get('error', 'EXECUTOR_REQUEST_REJECTED')
                code = payload.get('code')
            except (ValueError, AttributeError):
                detail, code = 'EXECUTOR_REQUEST_REJECTED', None
            if action == 'connect' and code == RECOVERY_BLOCKER:
                raise ExecutorConnectionError(detail, code) from None
            raise ValueError(detail) from None
        except OSError:
            if action == 'connect':
                raise ExecutorConnectionError(unconfirmed, 'EXECUTOR_CONNECTION_UNCONFIRMED') from None
            raise ValueError(unconfirmed) from None

class ExecutorControl:
    def __init__(self, mode_file, config, lock, *, status, worker_active,
                 navigation_status, manipulation_status, audit):
        self.mode_file = mode_file
        self.config = config
        self.lock = lock
        self.status = status
        self.worker_active = worker_active
        self.navigation_status = navigation_status
        self.manipulation_status = manipulation_status
        self.audit = audit
        self.nano = NanoExecutor(config)
        self.mode_state = (
            json.loads(mode_file.read_text()) if mode_file.exists()
            else dict(mode='agent', task_id=None)
        )
        self.home_file = mode_file.with_name('pending_home.json')
        self.pending_home = json.loads(self.home_file.read_text()) if self.home_file.exists() else None
        self.connecting_task = None
        self.executor_release_in_progress = False

    @property
    def home_request_id(self):
        return self.pending_home['request_id'] if self.pending_home else None

    def _record_home(self, request):
        self.home_file.parent.mkdir(parents=True, exist_ok=True)
        temp = self.home_file.with_suffix('.tmp')
        temp.write_text(json.dumps(request))
        temp.replace(self.home_file)
        self.pending_home = request

    def _finish_home(self, request):
        if self.pending_home == request:
            self.home_file.unlink(missing_ok=True)
            self.pending_home = None

    def reconcile_home(self):
        with self.lock:
            request = self.pending_home
        if request is None:
            return
        result = self.call_home_executor('/status', request, 5)
        if (result.get('state') not in ('completed', 'failed', 'cancelled')
                or any(result.get(k) != v for k, v in request.items())):
            return
        with self.lock:
            if self.pending_home == request:
                self._finish_home(request)
                self.audit('home_terminal_observed', state=result['state'], **request)

    @property
    def mode(self):
        return self.mode_state['mode']

    def public_status(self):
        return dict(executor_mode=self.mode,
                    executor_connect_in_progress=self.connecting_task is not None,
                    home_in_progress=self.home_request_id is not None,
                    executor_release_in_progress=self.executor_release_in_progress)

    def set_mode(self,body):
        if not isinstance(body,dict) or set(body)!={'project','task_id','mode'} or body['project']!=PROJECT or body['mode'] not in ('manual','agent'):
            raise ValueError('EXACT_EXECUTOR_MODE_REQUEST_REQUIRED')
        with self.lock:
            s=self.status()
            if self.connecting_task is not None:raise ValueError('EXECUTOR_CONNECT_IN_PROGRESS')
            if body['task_id']!=s.get('task_id'):raise ValueError('TASK_ID_MISMATCH')
            if s.get('active') or s.get('blocks_new_motion') or s.get('stop_confirmation')!='CONFIRMED':raise ValueError('ORIGINAL_STOP_NOT_CONFIRMED')
            if body['mode']=='agent' and self.home_request_id:raise ValueError('HOME_IN_PROGRESS')
            if body['mode']=='agent' and self.config.get('mode')!='offline':
                status=self.manipulation_status()
                if status.get('online') is not True or status.get('control_status',{}).get('ready') is not True:raise ValueError('EXECUTOR_NOT_READY')
            self._write_mode(body['mode'], body['task_id'])
            return dict(accepted=True,status=self.status())

    def _write_mode(self, mode, task_id):
        state = dict(mode=mode, task_id=task_id, changed_at=datetime.now(timezone.utc).isoformat())
        self.mode_file.parent.mkdir(parents=True, exist_ok=True)
        temp = self.mode_file.with_suffix('.tmp')
        temp.write_text(json.dumps(state))
        temp.replace(self.mode_file)
        self.mode_state = state
        self.audit('executor_mode_changed', **state)

    def require_agent(self):
        if self.connecting_task is not None:
            raise ValueError('EXECUTOR_CONNECT_IN_PROGRESS')
        if self.mode_state['mode']!='agent':raise ValueError('EXECUTOR_RELEASED_FOR_MANUAL_CONTROL')

    def connect(self, body):
        if not isinstance(body, dict) or set(body) != {'project','task_id'} or body['project'] != PROJECT:
            raise ValueError('EXACT_TIANJI_EXECUTOR_CONNECT_REQUIRED')
        with self.lock:
            before = self.status()
            if body['task_id'] != before.get('task_id'):
                raise ValueError('TASK_ID_MISMATCH')
            if self.connecting_task is not None or self.home_request_id or before.get('active') or before.get('blocks_new_motion') or self.worker_active():
                raise ValueError('TASK_BUSY')
            if before['executor_mode'] == 'manual' and before.get('stop_confirmation') != 'CONFIRMED':
                raise ValueError('ORIGINAL_STOP_NOT_CONFIRMED')
            reservation = {'task_id': body['task_id'], 'cancelled': False}
            self.connecting_task = reservation
        try:
            reply = self.nano.call('connect', {}, 420, '无法连接 Nano 的执行端连接服务')
            if reply.get('ready') is not True:
                raise ValueError('EXECUTOR_NOT_READY')
            # The ready response comes from Nano, where the controller is checked.
            # Revalidate task ownership before persisting the mode locally.
            with self.lock:
                after = self.status()
                if (reservation['cancelled'] or after.get('task_id') != body['task_id']
                        or after.get('active') or after.get('blocks_new_motion')):
                    raise ValueError('任务状态已变化，未交接控制权')
                if after['executor_mode'] == 'manual':
                    if after.get('stop_confirmation') != 'CONFIRMED':
                        raise ValueError('ORIGINAL_STOP_NOT_CONFIRMED')
                    self._write_mode('agent', body['task_id'])
                self.connecting_task = None
                return dict(accepted=True, status=self.status())
        finally:
            with self.lock:
                if self.connecting_task is reservation:
                    self.connecting_task = None

    def policy(self, body=None):
        if body is None:
            return dict(project=PROJECT, **self.nano.call('policy/status', {}, 5, '模型配置状态未确认'))
        required = {'project','model','checkpoint','expected_checkpoint'}
        if (not isinstance(body, dict) or set(body) not in (required, required | {'modules','expected_modules'})
                or body['project'] != PROJECT):
            raise ValueError('INVALID_POLICY_SELECTION')
        with self.lock:
            state = self.status()
            if (self.mode != 'manual' or state.get('active') or state.get('blocks_new_motion')
                    or (state.get('task_id') and state.get('stop_confirmation') not in ('CONFIRMED','NO_REMOTE_COMMAND'))
                    or self.worker_active() or self.connecting_task is not None or self.home_request_id
                    or self.executor_release_in_progress):
                raise ValueError('请先停止任务、确认停止并释放执行端')
            result = self.nano.call('policy/apply', {k:v for k,v in body.items() if k!='project'},
                                    8, '配置写入结果未确认，请刷新后核对')
        self.audit('vla_policy_configured', model=result['model'], checkpoint=result['checkpoint'], modules=result.get('modules'))
        return dict(project=PROJECT, **result)

    def gui_rtc(self, action, body=None):
        """Relay the manual GUI experiment without creating a mission task."""
        if action == 'status':
            return dict(project=PROJECT, **self.nano.call('gui-rtc/status', {}, 5, 'GUI 复测状态未确认'))
        if not isinstance(body, dict) or body.get('project') != PROJECT:
            raise ValueError('INVALID_GUI_RTC_PROJECT')
        if action == 'stop':
            if set(body) != {'project','request_id'}:
                raise ValueError('INVALID_GUI_RTC_STOP')
            return dict(project=PROJECT, **self.nano.call('gui-rtc/stop',
                {'request_id':body['request_id']}, 5, '停止请求未确认，请查询原复测'))
        if set(body) != {'project','task_id','request_id','prompt'} or self.config.get('allow_real_dispatch') is not True:
            raise ValueError('INVALID_GUI_RTC_START')
        with self.lock:
            state = self.status()
            if body['task_id'] != state.get('task_id'):
                raise ValueError('TASK_ID_MISMATCH')
            if (self.mode != 'manual' or state.get('active') or state.get('blocks_new_motion')
                    or state.get('stop_confirmation') != 'CONFIRMED' or self.worker_active()
                    or self.connecting_task is not None or self.home_request_id
                    or self.executor_release_in_progress):
                raise ValueError('请先停止任务并释放执行端，切到手动模式')
            nav = self.navigation_status()
            if 'active_command_id' not in nav or nav['active_command_id']:
                raise ValueError('S100_NAVIGATION_NOT_IDLE')
            result = self.nano.call('gui-rtc/start',
                {key:body[key] for key in ('request_id','prompt')}, 18, '启动回执未确认，请查询原复测')
        self.audit('gui_rtc_requested', request_id=body['request_id'])
        return dict(project=PROJECT, **result)

    def call_home_executor(self, suffix, body, timeout):
        return self.nano.call('home'+suffix, body, timeout,
            'Nano 归位结果未确认，请核查现场后再操作')

    def release(self, body):
        if not isinstance(body,dict) or set(body)!={'project','task_id'} or body['project']!=PROJECT:
            raise ValueError('EXACT_TIANJI_EXECUTOR_RELEASE_REQUIRED')
        ident = body['task_id']
        if not isinstance(ident,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}',ident):
            raise ValueError('INVALID_EXECUTOR_RELEASE_IDENTITY')
        if self.config.get('mode')!='real' or self.config.get('vla_enabled') is not True or self.config.get('allow_real_dispatch') is not True:
            raise ValueError('VLA_NOT_CONFIGURED')
        with self.lock:
            status = self.status()
            if ident != status.get('task_id'):
                raise ValueError('TASK_ID_MISMATCH')
            if (not status.get('terminal') or status.get('active') or status.get('blocks_new_motion')
                    or status.get('stop_confirmation')!='CONFIRMED' or status.get('home_in_progress')
                    or self.worker_active() or self.connecting_task is not None):
                raise ValueError('请先停止当前任务或归位，等待停止确认')
            navigation = self.navigation_status()
            if 'active_command_id' not in navigation or navigation['active_command_id']:
                raise ValueError('S100_NAVIGATION_NOT_IDLE')
            if status['executor_mode']!='manual':
                self.set_mode(dict(project=PROJECT,task_id=ident,mode='manual'))
            self.executor_release_in_progress = True
            try:
                proof = self.nano.call('release', dict(task_id=ident), 64,
                    'Nano 执行端释放未确认，请核查后重试')
                if (proof.get('task_id') != ident or proof.get('released') is not True
                        or proof.get('head_serial_released') is not True):
                    raise ValueError('EXECUTOR_RELEASE_UNCONFIRMED')
                self.audit('executor_released',task_id=ident,head_serial_released=True)
            finally:
                self.executor_release_in_progress = False
        return dict(project=PROJECT,accepted=True,released=True,status=self.status())

    def home(self, body):
        if not isinstance(body,dict) or set(body)!={'project','task_id','request_id'} or body['project']!=PROJECT:
            raise ValueError('EXACT_TIANJI_HOME_REQUEST_REQUIRED')
        for field in ('task_id','request_id'):
            if not isinstance(body[field],str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}',body[field]):
                raise ValueError('INVALID_HOME_IDENTITY')
        if self.config.get('mode')!='real' or self.config.get('vla_enabled') is not True or self.config.get('allow_real_dispatch') is not True:
            raise ValueError('VLA_NOT_CONFIGURED')
        with self.lock:
            s=self.status()
            if body['task_id']!=s.get('task_id'):raise ValueError('TASK_ID_MISMATCH')
            if s.get('active') or s.get('blocks_new_motion') or not s.get('terminal') or s.get('stop_confirmation')!='CONFIRMED':
                raise ValueError('请先停止当前任务并等待停止确认')
            if self.home_request_id or self.worker_active() or self.connecting_task is not None:
                raise ValueError('HOME_IN_PROGRESS')
            # Reject active independent S100 navigation in addition to the Agent ledger.
            status=self.navigation_status()
            if 'active_command_id' not in status or status['active_command_id']:
                raise ValueError('S100_NAVIGATION_NOT_IDLE')
            if s['executor_mode']!='manual':
                self.set_mode(dict(project=PROJECT,task_id=body['task_id'],mode='manual'))
            request = {k: body[k] for k in ('task_id', 'request_id')}
            self._record_home(request)
        self.audit('home_requested', **request)
        result = self.call_home_executor('', request, 220)
        if result.get('completed') is not True or any(result.get(k) != v for k, v in request.items()):
            raise ValueError('HOME_COMPLETION_UNCONFIRMED')
        with self.lock:
            self._finish_home(request)
        self.audit('home_confirmed', **request)
        return dict(project=PROJECT,accepted=True,status=self.status(),completed=True)

    def stop_transition(self, task_id):
        with self.lock:
            connection = self.connecting_task
            if connection is not None and connection['task_id'] == task_id:
                connection['cancelled'] = True
                return dict(accepted=True, status=self.status(), executor_connection_cancelled=True)
            request = self.pending_home
            if request is None:
                return None
            if task_id != request['task_id']:
                raise ValueError('TASK_ID_MISMATCH')
        self.call_home_executor('/stop', request, 5)
        return dict(accepted=True, status=self.status(), home_stop_requested=True)
