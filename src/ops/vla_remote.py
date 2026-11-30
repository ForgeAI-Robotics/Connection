"""Run the VLA-owned launcher; the NX gateway has an independent service lifecycle."""

from __future__ import annotations

import os
import copy
import json
import math
import re
import shlex
import subprocess
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from ops.services import _load_dotenv

DEFAULT_REMOTE_DIR = "/home/lgj_4090/文档/sonic_wbc/g1_brain_vla_bridge"
START_ACK = "PHYSICAL_ESTOP_READY"
ASKPASS = Path(__file__).resolve().parent / "ssh_askpass.sh"
ALLOWED_ACTIONS = {"start", "stop", "stop-all", "status"}
ACTION_LABELS = {"start": "启动", "stop": "停止", "stop-all": "停止全部"}
_HISTORY: deque[str] = deque(maxlen=120)
STATUS_SCHEMA = 'fq/vla-runtime-status/v1'
ACTION_SCHEMA = 'fq/vla-runtime-action/v1'
RESULT_PREFIX = 'VLA_RUNTIME_RESULT '
MODEL_OPERATIONS = ('open_fridge', 'grasp_cola')
_STATUS_LOCK = threading.Lock()
_ACTION_LOCK = threading.Lock()
_STATUS_CACHE = None
_STATUS_KEY = None
_STATUS_AT = 0.0
STATUS_TTL_SEC = 5.0
Runner = Callable[..., subprocess.CompletedProcess]


def settings() -> dict[str, str]:
    _load_dotenv()
    from shared.networks import lan

    site = lan()
    return {
        "ssh_target": site.ssh_target("control"),
        "remote_dir": os.getenv("VLA_REMOTE_DIR", DEFAULT_REMOTE_DIR).strip()
        or DEFAULT_REMOTE_DIR,
        "ack": os.getenv("BRAIN_VLA_REAL_ACTION_ACK", START_ACK).strip() or START_ACK,
        "password": os.getenv("VLA_SSH_PASSWORD", "").strip(),
        "http_base": site.http("control"),
    }


def history() -> str:
    return "\n".join(_HISTORY)


_RECORD_LOCK = threading.Lock()


def record(line: str) -> None:
    stamp = datetime.now().astimezone().strftime("%H:%M:%S")
    formatted = f"[{stamp}] {line}"
    with _RECORD_LOCK:
        _HISTORY.append(formatted)
        try:
            from shared.log_setup import append_monitor_log

            append_monitor_log("vla", formatted, stamped=True)
        except OSError:
            return


# Opt-in monitoring capture prepared on the VLA host. Preflight + source must
# happen in the same shell as the original bridge start so BRAIN_VLA_PYTHON is
# inherited; already-running processes are not hot-updated.
TRAINING_CAPTURE_ENABLE_REL = (
    "g1_recovery_memory/training_capture_runs_20261111/launcher/enable.env"
)
TRAINING_CAPTURE_PYTHON_REL = "g1_groot_n17_inference/.venv/bin/python"


def _remote_script(action: str) -> tuple[str, float]:
    cfg = settings()
    remote_dir = shlex.quote(cfg["remote_dir"])
    runtime = "./run_agent_vla_runtime.sh"
    if action == "start":
        # Official launcher still owns camera/O6/HTTP. Capture only sets env for
        # the new process; it does not grant real-action authorization.
        # preflight must run with sonic_wbc as cwd so g1_recovery_memory imports.
        # Keep the bridge directory for the original start after source.
        remote = (
            f"cd {remote_dir} && "
            f'workspace="$(cd .. && pwd)" && '
            f'capture_python="$workspace/{TRAINING_CAPTURE_PYTHON_REL}" && '
            f'enable_env="$workspace/{TRAINING_CAPTURE_ENABLE_REL}" && '
            f'test -x "$capture_python" && test -r "$enable_env" && '
            f'(cd "$workspace" && "$capture_python" -m g1_recovery_memory.training_capture_v1 '
            f'preflight --project "$workspace") && '
            f'source "$enable_env" && '
            f"BRAIN_VLA_REAL_ACTION_ACK={shlex.quote(cfg['ack'])} {runtime} start"
        )
        # Includes peripheral startup plus the preparation manager's separate
        # static/model/camera budgets (120 + 180 + 15 + 10 seconds by default).
        # This bounds service startup only, never the per-command 10-second goal.
        return remote, 600.0
    if action == "stop":
        return f"cd {remote_dir} && {runtime} stop", 60.0
    if action == "stop-all":
        # HTTP stop plus O6's existing stop entry, which keeps the operator
        # acknowledgement requirement; the robot camera is not stopped.
        return (f"cd {remote_dir} && BRAIN_VLA_REAL_ACTION_ACK={shlex.quote(cfg['ack'])} "
                f"{runtime} stop-all"), 120.0
    return f"cd {remote_dir} && {runtime} status-json", 15.0


def ssh_argv(action: str) -> tuple[list[str], float, dict[str, str]]:
    if action not in ALLOWED_ACTIONS:
        raise ValueError(f"不支持的 VLA 远程操作: {action}")
    remote, timeout = _remote_script(action)
    return command_argv(remote, timeout)


def command_argv(remote: str, timeout: float) -> tuple[list[str], float, dict[str, str]]:
    """Shared SSH authentication for VLA-owned service launchers."""
    cfg = settings()
    argv = [
        "setsid",
        "-w",
        "ssh",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "NumberOfPasswordPrompts=1",
        "-o",
        "StrictHostKeyChecking=accept-new",
        cfg["ssh_target"],
        remote,
    ]
    env = os.environ.copy()
    password = cfg["password"]
    if password:
        if not ASKPASS.is_file():
            raise RuntimeError(f"缺少 SSH askpass 脚本: {ASKPASS}")
        argv[3:3] = [
            "-o",
            "PreferredAuthentications=password",
            "-o",
            "PubkeyAuthentication=no",
        ]
        env["SSH_ASKPASS"] = str(ASKPASS)
        env["SSH_ASKPASS_REQUIRE"] = "force"
        env["DISPLAY"] = env.get("DISPLAY") or ":0"
        env["SSH_ASKPASS_PASSWORD"] = password
        env["VLA_SSH_ASKPASS_PASSWORD"] = password
    else:
        argv[3:3] = ["-o", "BatchMode=yes"]
    return argv, timeout, env


def _pump(stream, sink: list[str]) -> None:
    try:
        for line in iter(stream.readline, ""):
            sink.append(line)
            text = line.rstrip("\n")
            if text.strip():
                record(text)
    finally:
        stream.close()


def _default_runner(
    argv: list[str], timeout: float, env: Optional[dict[str, str]] = None
) -> subprocess.CompletedProcess:
    """Stream each output line into the panel log while the launcher is still running."""
    process = subprocess.Popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, bufsize=1,
    )
    stdout, stderr = [], []
    pumps = [
        threading.Thread(target=_pump, args=(process.stdout, stdout), daemon=True),
        threading.Thread(target=_pump, args=(process.stderr, stderr), daemon=True),
    ]
    for pump in pumps:
        pump.start()
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)
        for pump in pumps:
            pump.join(timeout=2)
        raise
    for pump in pumps:
        pump.join(timeout=5)
    return subprocess.CompletedProcess(
        argv, process.returncode, "".join(stdout), "".join(stderr),
    )


def _friendly_error(exc: BaseException, output: str = "") -> str:
    text = " ".join(part for part in (str(exc), output) if part).strip()
    lowered = text.lower()
    if "permission denied" in lowered:
        target = settings()["ssh_target"]
        return (
            "操控机 SSH 登录失败。"
            f"请确认 VLA_SSH_PASSWORD 与 {target} 的密码一致。"
        )
    if "timed out" in lowered or "timeout" in lowered:
        return "SSH 等待超时，启停结果尚未确认；请查看组件状态与 VLA 日志。"
    if "name or service not known" in lowered or "could not resolve" in lowered:
        return f"找不到操控机 {settings()['ssh_target']}。请核对 config/networks.yaml 里的当前 WiFi。"
    return " ".join(text.split())[:400] or "SSH 调用失败"


def _sanitize_argv(argv: list[str]) -> str:
    visible = []
    for part in argv:
        if part.startswith("BRAIN_VLA_REAL_ACTION_ACK="):
            visible.append("BRAIN_VLA_REAL_ACTION_ACK=PHYSICAL_ESTOP_READY")
        else:
            visible.append(part)
    return " ".join(visible[:8]) + " …"


def _validate_status(value):
    if not isinstance(value, dict) or value.get('schema') != STATUS_SCHEMA:
        raise ValueError('VLA 未提供新版状态合同，请先部署匹配的 VLA 启动器')
    try:
        observed = datetime.fromisoformat(value['observed_at'])
        age = (datetime.now(timezone.utc) - observed).total_seconds()
        if observed.tzinfo is None or not -5 <= age <= 60:
            raise ValueError('stale')
    except (KeyError, TypeError, ValueError, OverflowError):
        raise ValueError('VLA 状态时间缺失或已过期') from None
    for name in ('http', 'camera', 'o6'):
        part = value.get(name)
        states = {'running', 'stopped', 'unknown'}
        if name == 'camera':
            states.add('present')
        if name == 'o6':
            states |= {'initializing', 'recovering', 'blocked'}
        if (not isinstance(part, dict) or part.get('state') not in states
                or part.get('ready') is not None and type(part.get('ready')) is not bool
                or part.get('state') == 'present' and part.get('ready') is True
                or part.get('state') in {'initializing', 'recovering', 'blocked'} and part.get('ready') is not False):
            raise ValueError('VLA 组件状态合同无效')
    recovery = value['o6'].get('recovery')
    if recovery is not None:
        if (not isinstance(recovery, dict) or recovery.get('schema') != 'fq/o6-recovery/v1'
                or type(recovery.get('enabled')) is not bool
                or recovery.get('state') not in {'initializing', 'recovering', 'blocked', 'ready', 'stopped'}):
            raise ValueError('O6 自动恢复状态合同无效')
        for field in ('generation', 'restart_count_in_window'):
            if field in recovery and (type(recovery[field]) is not int or recovery[field] < 0):
                raise ValueError('O6 自动恢复计数无效')
    if type(value['http'].get('can_stop')) is not bool:
        raise ValueError('VLA 缺少停止能力核查结果')
    if value['http'].get('managed') is not None and type(value['http']['managed']) is not bool:
        raise ValueError('VLA 服务归属字段无效')
    if type(value['camera'].get('frames_verified')) is not bool:
        raise ValueError('VLA 缺少图像核验范围')
    streams = value['camera'].get('streams', {})
    if not isinstance(streams, dict):
        raise ValueError('VLA 三路图像状态合同无效')
    for key, stream in streams.items():
        if key not in {'ego_view', 'left_wrist', 'right_wrist'} or not isinstance(stream, dict):
            raise ValueError('VLA 三路图像状态合同无效')
        if stream.get('ready') is not None and type(stream['ready']) is not bool:
            raise ValueError('VLA 图像就绪字段无效')
        for field in ('fps', 'age_ms'):
            number = stream.get(field)
            if number is not None and (type(number) not in (int, float) or not math.isfinite(number)
                    or number < 0 and (field == 'fps' or stream.get('ready') is True)):
                raise ValueError('VLA 图像测量字段无效')
    execution = value.get('execution_readiness')
    if execution is not None:
        if not isinstance(execution, dict):
            raise ValueError('VLA 动作依赖状态合同无效')
        unchecked = execution.get('checked') is False and execution.get('ready') is None
        if ((type(execution.get('ready')) is not bool and not unchecked)
                or execution.get('checked') is False and execution.get('ready') is not None
                or not isinstance(execution.get('blockers'), list)
                or any(not isinstance(item, str) for item in execution['blockers'])
                or execution.get('ready') is True and execution['blockers']):
            raise ValueError('VLA 动作依赖状态合同无效')
    preparation = value.get('preparation')
    if preparation is not None:
        if (not isinstance(preparation, dict) or preparation.get('schema') != 'fq/vla-preparation/v1'
                or type(preparation.get('enabled')) is not bool):
            raise ValueError('VLA 模型准备状态合同无效')
        if preparation['enabled']:
            models = preparation.get('operations')
            if not isinstance(models, dict):
                raise ValueError('VLA 模型准备状态合同无效')
            for operation in MODEL_OPERATIONS:
                if operation not in models:
                    continue  # Missing model is unknown, never complete readiness.
                model = models[operation]
                if (not isinstance(model, dict) or type(model.get('warm_ready')) is not bool
                        or model.get('state') not in {'cold', 'checking', 'loading', 'warming', 'ready', 'busy', 'invalidated', 'failed', 'stopping'}
                        or model['warm_ready'] is True and model['state'] != 'ready'):
                    raise ValueError('VLA 模型准备状态不一致：' + operation)
    return value


def unknown_status(reason):
    return {'schema': STATUS_SCHEMA, 'observed_at': None, 'error': reason,
            'http': {'state': 'unknown', 'ready': None, 'managed': None, 'can_stop': False, 'reason': reason},
            'camera': {'state': 'unknown', 'ready': None, 'frames_verified': False, 'streams': {}},
            'o6': {'state': 'unknown', 'ready': None}}


def invalidate_status():
    global _STATUS_CACHE, _STATUS_AT, _STATUS_KEY
    with _STATUS_LOCK:
        _STATUS_CACHE, _STATUS_AT, _STATUS_KEY = None, 0.0, None


def runtime_status(*, runner=None, force=False):
    """A bounded, single-flight SSH read; never opens camera subscriptions."""
    global _STATUS_CACHE, _STATUS_AT, _STATUS_KEY
    cfg = settings()
    key = (cfg['ssh_target'], cfg['remote_dir'])
    with _STATUS_LOCK:
        if not force and _STATUS_CACHE is not None and _STATUS_KEY == key and time.monotonic() - _STATUS_AT < STATUS_TTL_SEC:
            return copy.deepcopy(_STATUS_CACHE)
        try:
            argv, timeout, env = ssh_argv('status')
            response = (runner or _default_runner)(argv, timeout, env)
            if response.returncode:
                raise RuntimeError(_friendly_error(RuntimeError(
                    f'状态查询退出码 {response.returncode}；请核对已部署支持 status-json 的 VLA 启动器'), response.stderr))
            if len(response.stdout) > 65536:
                raise ValueError('VLA 状态响应过大')
            value = _validate_status(json.loads(response.stdout))
        except (OSError, subprocess.TimeoutExpired, ValueError, RuntimeError) as exc:
            value = unknown_status(str(exc))
        _STATUS_CACHE, _STATUS_AT, _STATUS_KEY = copy.deepcopy(value), time.monotonic(), key
        return value


def _model_ready(status):
    preparation = status.get('preparation') or {}
    models = preparation.get('operations') or {}
    return (preparation.get('enabled') is True
            and all((models.get(op) or {}).get('warm_ready') is True
                    and (models.get(op) or {}).get('state') == 'ready' for op in MODEL_OPERATIONS))


def health(service):
    from ops.services import _record_probe
    value = runtime_status()
    http = value['http']
    if http['state'] == 'unknown':
        state, detail = 'unknown', http.get('reason') or 'VLA 状态未核清'
    elif http['state'] == 'stopped':
        state, detail = 'stopped', 'HTTP 已停止；相机与 O6 分别显示实际状态'
    else:
        components_ready = all(value[name].get('ready') is True for name in ('http', 'camera', 'o6'))
        ready = components_ready and _model_ready(value)
        state, detail = (('up', 'VLA 开冰箱、抓可乐模型及组件已就绪') if ready
                         else ('partial', 'HTTP 运行中，开冰箱／抓可乐模型或组件尚未全部就绪'))
        active = isinstance(http.get('active_command_id'), str) and bool(http['active_command_id'])
        prep = value.get('preparation') or {}
        models = prep.get('operations') or {}
        occupied = active and (any((models.get(op) or {}).get('state') == 'busy' for op in MODEL_OPERATIONS) if prep.get('enabled') is True
                               else http.get('policy_running') is True)
        if occupied:
            state, detail = (('busy', '当前任务占用 VLA；不能接收新动作') if components_ready
                             else ('partial', '当前任务占用 VLA，且组件检查未全部通过'))
    _record_probe(service.id, detail, ok=state in {'up', 'busy'}, signature=(state, detail))
    return {'ok': state in {'up', 'busy'}, 'state': state, 'detail': detail,
            'url': settings()['http_base'], 'runtime': value}


def _action_result(action, stdout):
    lines = [line[len(RESULT_PREFIX):] for line in stdout.splitlines() if line.startswith(RESULT_PREFIX)]
    if len(lines) != 1 or len(lines[0]) > 65536:
        raise RuntimeError('VLA 未返回唯一的启停核验结果；结果未确认，请核对匹配版本和实际服务状态')
    try:
        result = json.loads(lines[0])
        if not isinstance(result, dict) or result.get('schema') != ACTION_SCHEMA or result.get('action') != action:
            raise ValueError('identity')
        status = _validate_status(result['status'])
        if result.get('ok') is not True or result.get('confirmed') is not True:
            raise RuntimeError(result.get('message') or 'VLA 启停结果未确认')
        http = status['http']
        if action == 'stop':
            confirmed = http['state'] == 'stopped'
        elif action == 'stop-all':
            confirmed = http['state'] == 'stopped' and status['o6'].get('state') == 'stopped'
        else:
            confirmed = (http['state'] == 'running' and all(status[n].get('ready') is True for n in ('http', 'camera', 'o6'))
                         and _model_ready(status))
        if not confirmed:
            raise RuntimeError('VLA 回执与组件状态不一致，不能确认操作完成')
        if not isinstance(result.get('message'), str) or not result['message'].strip():
            raise ValueError('message')
        return result
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError('VLA 启停回执合同无效，操作结果未确认') from exc


def run(action: str, *, runner: Optional[Runner] = None):
    if action == 'status':
        return runtime_status(runner=runner, force=True)
    if action not in ACTION_LABELS:
        raise ValueError('VLA 仅支持启动、停止 HTTP 和停止全部')
    if not _ACTION_LOCK.acquire(blocking=False):
        raise RuntimeError('已有 VLA 启停操作正在进行，请等待原操作结果')
    try:
        return _run_action(action, runner=runner)
    finally:
        invalidate_status()
        _ACTION_LOCK.release()


_EXCEPTION_LINE = re.compile(
    r'^(?:[\w.]+\.)?[A-Za-z_][A-Za-z0-9_]*(?:Error|Exception|Interrupt): \S'
)
_WRAPPER_ERROR = ('CalledProcessError', 'TimeoutExpired')
_TRACE_PREFIX = (
    'Traceback (most recent call last)',
    'During handling of the above exception',
    'The above exception was the direct cause',
    'File ',
    'raise ',
)


def _failure_detail(stdout, stderr):
    """Inner exception text for the panel line.

    Traceback frames and the command embedded in CalledProcessError stay in the log.
    """
    causes, wrappers, fallback = [], [], []
    for raw in (stderr or '').splitlines() + (stdout or '').splitlines():
        if raw[:1] in ' \t' or raw.startswith(RESULT_PREFIX):
            continue
        line = ' '.join(raw.split())
        if not line or line.startswith(_TRACE_PREFIX):
            continue
        if _EXCEPTION_LINE.match(line):
            head, _, rest = line.partition(': ')
            if any(name in head for name in _WRAPPER_ERROR):
                wrappers.append(head)
                continue
            command_at = rest.find('Command [')
            if command_at >= 0:
                rest = rest[:command_at].rstrip(' :')
            causes.append(((head + ': ' + rest).strip() if rest else head)[:240])
            continue
        if any(c in line for c in '{}[]'):
            continue
        fallback.append(line[:180])
    chosen = []
    for item in causes:
        if any(item in previous or previous in item for previous in chosen):
            continue
        chosen.append(item)
        if len(chosen) == 2:
            break
    if chosen:
        return '；'.join(chosen)[:480]
    if wrappers:
        return wrappers[0][:180]
    return fallback[-1] if fallback else ''


def _action_failure_message(action, completed):
    """Extract a bounded error summary; the complete receipt stays in the log."""
    lines = [line[len(RESULT_PREFIX):] for line in (completed.stdout or '').splitlines()
             if line.startswith(RESULT_PREFIX)]
    message = None
    if len(lines) == 1 and len(lines[0]) <= 65536:
        try:
            receipt = json.loads(lines[0])
            if (isinstance(receipt, dict) and receipt.get('schema') == ACTION_SCHEMA
                    and receipt.get('action') == action and receipt.get('ok') is False
                    and receipt.get('confirmed') is False
                    and isinstance(receipt.get('message'), str)):
                message = ' '.join(receipt['message'].split())[:220]
        except ValueError:
            pass
    detail = _failure_detail(completed.stdout, completed.stderr)
    if not message:
        message = _friendly_error(RuntimeError(f'SSH 退出码 {completed.returncode}'), detail)[:220]
        detail = ''
    elif detail and detail in message:
        detail = ''
    label = ACTION_LABELS.get(action, '停止')
    text = f'VLA {label}未完成：{message}' + ('；' + detail if detail else '') + '。详情见 VLA 日志。'
    return text[:700]


def _run_action(action: str, *, runner: Optional[Runner] = None):
    argv, timeout, env = ssh_argv(action)
    if action == "start":
        record("先做训练采集 preflight／source，再调用 VLA 官方启动器；SSH 后同时准备 HTTP（含两个模型加载）、相机与 O6，在运行的直接复用；NX 网关独立管理；仅新进程继承采集配置")
    elif action == "stop-all":
        record("停止全部：HTTP 先停止接任务，再停 O6，最后停 HTTP（两个模型随之卸载）；相机不停")
    else:
        record(f"远程执行 VLA {action}")
    record(_sanitize_argv(argv))
    streamed = runner is None
    try:
        completed = (runner or _default_runner)(argv, timeout, env)
    except subprocess.TimeoutExpired as exc:
        message = _friendly_error(exc)
        record(message)
        raise RuntimeError(message) from exc
    except OSError as exc:
        message = _friendly_error(exc)
        record(message)
        raise RuntimeError(message) from exc

    output = "\n".join(
        part.strip()
        for part in (completed.stdout or "", completed.stderr or "")
        if part and part.strip()
    )
    if completed.returncode != 0:
        if output and not streamed:
            record(f'ssh 退出码 {completed.returncode} ' + output)
        elif streamed:
            record(f'ssh 退出码 {completed.returncode}')
        message = _action_failure_message(action, completed)
        record(message)
        raise RuntimeError(message)
    if output and not streamed:
        record(output)
    result = _action_result(action, completed.stdout or '')
    record(result['message'])
    return result
