"""Brain HTTP application factory. No web templates or import-time services."""
import json
import re
import time
import uuid
import psutil
from flask import Flask, g, jsonify, request
from flask_cors import CORS
from shared.brain_journal import emit as journal_emit, inbound_from_flask
from contracts.intent import Intent, classify_task
from brain.api.facade import HttpFacade
from brain.extensions import ReconcileExtensionRequest, registered_extensions
from shared.diagnostic_context import diagnostic_context, diagnostic_event, report_exception
_TASK_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


def create_app(application, *, facade=None):
    app = Flask(__name__)
    CORS(app, resources={r"/*": {"origins": "*"}})
    master_agent = facade if facade is not None else HttpFacade(application)
    app.extensions['brain'] = application
    from brain.api.body_control import register_body_control
    register_body_control(app, application)
    from shared.quiet_http_log import install_poll_diagnostics
    install_poll_diagnostics(app)

    @app.before_request
    def bind_diagnostic_request():
        body = request.get_json(silent=True) if request.is_json else None
        body = body if isinstance(body, dict) else {}
        known = {}
        for key in ('task_id', 'command_id', 'step_id'):
            value = body.get(key)
            known[key] = value if isinstance(value, str) and _TASK_ID_PATTERN.fullmatch(value) else None
        if request.path == '/publish_task':
            from contracts.task_control import control_action
            task = body.get('task')
            if isinstance(task, list) and len(task) == 1:
                task = task[0]
            if isinstance(task, str) and control_action(task.strip()):
                # publish_task's submitted task_id is not a control target.
                target = body.get('target_task_id')
                known['task_id'] = target if isinstance(target, str) and _TASK_ID_PATTERN.fullmatch(target) else None
        context = diagnostic_context(replace=True, trace_id=uuid.uuid4().hex, call_id=None,
                                     attempt_id=None, control_id=None, job_id=None, **known)
        context.__enter__()
        g.brain_diagnostic_context = context
        g.brain_request_started = time.monotonic()
        # Read-only successful heartbeat traffic stays silent. Individual writes
        # are recorded without bodies, headers, user text or credentials.
        if request.method not in {'GET', 'HEAD', 'OPTIONS'}:
            diagnostic_event('REQUEST', 'started', component='brain.api',
                method=request.method, path=request.path, _human_suppressed=True)

    @app.after_request
    def finish_diagnostic_request(response):
        if request.method not in {'GET', 'HEAD', 'OPTIONS'}:
            body = response.get_json(silent=True) if response.is_json else None
            body = body if isinstance(body, dict) else {}
            details = {'component': 'brain.api', 'method': request.method, 'path': request.path,
                       'http_status': response.status_code,
                       'duration_s': round(time.monotonic() - getattr(g, 'brain_request_started', time.monotonic()), 6),
                       'accepted': body.get('accepted'), '_human_suppressed': response.status_code < 400}
            returned = body.get('task_id')
            if isinstance(returned, str) and _TASK_ID_PATTERN.fullmatch(returned):
                details['task_id'] = returned
            diagnostic_event('REQUEST', 'completed', **details)
        return response

    @app.teardown_request
    def clear_diagnostic_request(error):
        if error is not None:
            report_exception(error, component='brain.api', method=request.method, path=request.path)
        context = getattr(g, 'brain_diagnostic_context', None)
        if context is not None:
            context.__exit__(None, None, None)
            g.brain_diagnostic_context = None

    def _validated_task_id(value):
        if value is None:
            return None
        if not isinstance(value, str) or not _TASK_ID_PATTERN.fullmatch(value):
            raise ValueError(
                "task_id 必须是 1-128 位 ASCII 标识符，"
                "仅允许字母、数字、点、下划线、冒号和连字符"
            )
        return value

    def _inbound():
        fields = inbound_from_flask(request)
        fields['method'] = request.method
        fields['path'] = request.path
        return fields

    def _control(action):
        data = request.get_json(silent=True) or {}
        try:
            target = _validated_task_id(data.get('task_id'))
        except (ValueError, AttributeError) as exc:
            return jsonify({'accepted': False, 'error': str(exc)}), 400
        options = {}
        if action == 'skip':
            step_id = data.get('step_id')
            if not target or not isinstance(step_id, str) or not step_id or len(step_id) > 160:
                return jsonify({'accepted': False, 'error': '跳过必须指定 task_id 和 step_id'}), 400
            options['step_id'] = step_id
        if action in {'continue', 'skip'}:
            for key in ('step_id', 'expected_command_id'):
                if key in data:
                    value = data[key]
                    if not isinstance(value, str) or len(value) > 160:
                        return jsonify({'accepted': False, 'error': key + ' 必须为字符串'}), 400
                    options[key] = value
        return jsonify(master_agent.control(action, task_id=target, **options)), 200

    @app.get("/api/execution_profile")
    def execution_profile_status():
        from shared.execution_profile import applied_profile
        profile = applied_profile()
        return jsonify(profile or {"revision": None, "mode": "legacy_config"})

    @app.route("/system_status", methods=["GET"])
    def system_status():
        """
        Get the system status.

        Returns:
            JSON response with system status
        """
        cpu_load = psutil.cpu_percent(interval=1)

        memory = psutil.virtual_memory()
        memory_usage = memory.percent

        return jsonify(
            {
                "cpu_load": round(cpu_load, 1),
                "memory_usage": round(memory_usage, 1),
            }
        )

    @app.route("/api/task_status", methods=["GET"])
    def task_status():
        """返回当前任务的执行进度。"""
        return jsonify(master_agent.get_task_status()), 200

    @app.route("/api/task_pause", methods=["POST"])
    def task_pause():
        """暂停当前 Runtime 任务。"""
        return _control('pause')

    @app.post('/api/task_control_recovery')
    def recover_body_control():
        from contracts.body_control import ControlError
        data = request.get_json(silent=True)
        try:
            if (not isinstance(data, dict) or not {'task_id', 'expected_lease_id'} <= set(data)
                    or set(data) - {'task_id', 'expected_lease_id', 'new_exit_check'}):
                raise ValueError('必须指定当前 task_id 与原 expected_lease_id')
            if type(data.get('new_exit_check', False)) is not bool:
                raise ValueError('new_exit_check 必须为布尔值')
            task_id = _validated_task_id(data['task_id'])
            lease = _validated_task_id(data['expected_lease_id'])
            if not task_id:
                raise ValueError('缺少当前 task_id')
            if getattr(application, 'body_control', None) is None:
                raise ControlError('HANDOFF_DISABLED', '联合控制未启用', 501)
            value = application.recover_control(task_id, lease,
                **({'new_exit_check': True} if data.get('new_exit_check') else {}))
            return jsonify({'accepted': True, 'control_recovery': value}), 202
        except ValueError as exc:
            return jsonify({'accepted': False, 'error': str(exc)}), 400
        except ControlError as exc:
            return jsonify({'accepted': False, 'error': str(exc), 'code': exc.code}), exc.status

    @app.post('/api/task_vla/<action>')
    def vla_effect(action):
        from contracts.tasks import KernelError
        data = request.get_json(silent=True)
        keys = {'task_id', 'command_id'} | ({'evidence'} if action == 'finish' else set())
        allowed = keys | ({'auto_advance'} if action == 'finish' else set())
        if (action not in {'query', 'pause', 'finish'} or not isinstance(data, dict)
                or not keys <= set(data) or set(data) - allowed
                or type(data.get('auto_advance', False)) is not bool):
            return jsonify({'accepted': False, 'error': 'VLA 核验参数无效'}), 400
        try:
            task_id = _validated_task_id(data['task_id'])
            command_id = _validated_task_id(data['command_id'])
            if not task_id or not command_id:
                raise ValueError('必须指定原 task_id 与 command_id')
            result = application.vla_effect(task_id, command_id, action,
                evidence=data.get('evidence'), authorization=request.headers.get('Authorization', ''),
                **({'auto_advance': True} if data.get('auto_advance') else {}))
            return jsonify(result), 200
        except ValueError as exc:
            return jsonify({'accepted': False, 'error': str(exc)}), 400
        except KernelError as exc:
            return jsonify({'accepted': False, 'error': str(exc)}), 409

    @app.post('/api/task_advice/confirm')
    def confirm_advice():
        from contracts.tasks import KernelError
        data = request.get_json(silent=True)
        if (not isinstance(data, dict) or set(data) != {'task_id', 'advice_id', 'expected_revision'}
                or not isinstance(data.get('advice_id'), str)
                or not re.fullmatch(r'[0-9a-f]{32}', data['advice_id'])
                or type(data.get('expected_revision')) is not int or data['expected_revision'] < 0):
            return jsonify({'accepted': False, 'error': '建议确认参数无效'}), 400
        try:
            task_id = _validated_task_id(data['task_id'])
            if not task_id:
                raise ValueError('必须指定 task_id')
        except ValueError as exc:
            return jsonify({'accepted': False, 'error': str(exc)}), 400
        try:
            result = application.confirm_advice(task_id, data['advice_id'], data['expected_revision'])
            return jsonify(result), 200 if result.get('accepted') else 409
        except (KernelError, ValueError) as exc:
            return jsonify({'accepted': False, 'error': str(exc)}), 409

    @app.route("/api/task_continue", methods=["POST"])
    def task_continue():
        """从暂停或人工等待继续。开关关闭时不写旧账本。"""
        return _control('continue')

    @app.post("/api/task_skip")
    def task_skip():
        """人工跳过指定失败步骤；下一步仍执行真实前置核验。"""
        return _control("skip")

    @app.route("/api/task_cancel", methods=["POST"])
    def task_cancel():
        """废弃本轮大脑任务，不向执行端发送停止指令。"""
        return _control('cancel')

    @app.route("/api/task_preflight", methods=["POST"])
    def task_preflight():
        """提交前只读预检；不创建任务、不发送 DREAM/VLA 命令。"""
        data = {}
        try:
            data = request.get_json() or {}
            task = data.get("task")
            if not isinstance(task, str) or not task.strip():
                return jsonify({"ready": False, "error": "缺少有效 task 字段"}), 400
            task = task.strip()
            report = master_agent.get_task_preflight(task)
            journal_emit(
                "INBOUND",
                event="preflight",
                text=task,
                inherit_task=False,
                **_inbound(),
            )
            journal_emit(
                "PREFLIGHT",
                event="http",
                text=task,
                ready=report.get("ready"),
                required=report.get("required"),
                blockers=report.get("blockers"),
                inherit_task=False,
            )
            return jsonify(report), 200
        except Exception as exc:
            return jsonify({
                "ready": False,
                "required": True,
                "blockers": [str(exc)],
                "error_type": type(exc).__name__,
            }), 200

    @app.route("/api/exploration_rate", methods=["GET"])
    def exploration_rate():
        """当前 exploration_rate;benchmark preflight 用它确认经验没被高探索率忽略。"""
        return jsonify({"exploration_rate": master_agent._exploration_rate}), 200

    @app.route("/api/success_pending", methods=["GET"])
    def success_pending():
        """返回是否有等待人工决定的成功经验。"""
        info = master_agent._pending_success
        if info:
            return jsonify({"pending": True, **info}), 200
        return jsonify({"pending": False}), 200

    @app.route("/api/save_success_experience", methods=["POST"])
    def save_success_experience():
        """接收人工输入的成功经验（可选），LLM 归类后写入 skill 文件。"""
        try:
            data = request.get_json() or {}
            raw_input = (data.get("note") or "").strip()
            if not raw_input:
                master_agent._pending_success = None
                return jsonify({"success": True, "message": "已跳过"}), 200
            result = master_agent.classify_and_save_success_experience(raw_input)
            return jsonify(result), 200
        except Exception as e:
            return jsonify({"success": False, "message": str(e)}), 500

    @app.route("/api/failure_pending", methods=["GET"])
    def failure_pending():
        """返回是否有等待人工录入的失败经验。"""
        info = master_agent._pending_failure
        if info:
            return jsonify({"pending": True, **info}), 200
        return jsonify({"pending": False}), 200

    @app.route("/api/save_failure_experience", methods=["POST"])
    def save_failure_experience():
        """接收人工录入的失败经验，LLM 自动归类后写入对应 skill 文件。"""
        try:
            data = request.get_json() or {}
            raw_input = (data.get("note") or "").strip()
            if not raw_input:
                master_agent._pending_failure = None
                return jsonify({"success": True, "message": "已跳过"}), 200
            result = master_agent.classify_and_save_failure_experience(raw_input)
            return jsonify(result), 200
        except Exception as e:
            return jsonify({"success": False, "message": str(e)}), 500

    @app.route("/api/save_experience", methods=["POST"])
    def save_experience():
        """兼容旧前端的经验保存接口。"""
        try:
            data = request.get_json() or {}
            task_id = data.get("task_id", "")
            exp_type = data.get("type")
            note = data.get("note", "")

            if exp_type not in ("positive", "negative"):
                return jsonify({"success": False, "message": "type 必须是 positive 或 negative"}), 400

            result = master_agent.save_experience(task_id, exp_type, note)
            return jsonify(result), 200
        except Exception as e:
            return jsonify({"success": False, "message": str(e)}), 500

    @app.route("/api/experiences", methods=["GET"])
    def experiences():
        """查看经验库全文。"""
        return jsonify({"success": True, "data": master_agent.get_experiences()}), 200

    def publish_extension(task, task_id):
        from contracts.tasks import KernelError
        try:
            result = application.publish(task, task_id, options={"entry": request.headers.get("X-FQ-Source")})
        except ValueError as exc:
            return jsonify({"accepted": False, "requested_task_id": task_id, "error": str(exc)}), 400
        except ReconcileExtensionRequest as exc:
            return jsonify({"accepted": None, "requested_task_id": task_id, "error": str(exc)}), 409
        except KernelError as exc:
            return jsonify({"accepted": False, "requested_task_id": task_id, "error": str(exc)}), 409
        return jsonify(result), 200 if result.get("accepted") else 409

    @app.route("/publish_task", methods=["POST", "GET"])
    def publish_task():
        """
        Publish a task through the configured brain scheduler.

        Request JSON format:
        {
            "task": "task_content"  # The task to be published
            "refresh": "true" # Boolean value, default is true, indicating whether to refresh the cached robot memory
        }

        Returns:
            JSON response with status or error message
        """
        if request.method == "GET":
            return jsonify({"statis": "success"}), 200
        try:
            data = request.get_json()
            if not data or "task" not in data:
                return jsonify({"error": "Invalid request - 'task' field required"}), 400
            extensions = registered_extensions(application)
            if isinstance(data["task"], dict) and extensions and extensions.kinds:
                try:
                    if set(data) != {"task", "task_id"} or not _validated_task_id(data.get("task_id")):
                        raise ValueError("结构化任务需要 task 与显式 task_id")
                except ValueError as exc:
                    return jsonify({"accepted": False, "error": str(exc)}), 400
                return publish_extension(data["task"], data["task_id"])
            tasks = data["task"] if isinstance(data["task"], list) else [data["task"]]
            if len(tasks) != 1:
                return jsonify({"error": "每次只能发布一个顶层任务"}), 400
            if "refresh" not in data:
                data["refresh"] = False

            task_id = _validated_task_id(data.get("task_id"))
            for task in tasks:
                if not isinstance(task, str):
                    return jsonify({"error": "Invalid task format - must be a string"}), 400
                task = task.strip()
                from contracts.task_control import control_action
                action = control_action(task)
                if action:
                    # The submitted ID identifies a new request, not its control target.
                    target = _validated_task_id(data.get('target_task_id'))
                    result = master_agent.control(action, task_id=target)
                    return jsonify(dict(result, status='success', intent='control', action=action)), 200
                resume = bool(data.get("resume"))
                route = extensions.route_text(task) if extensions and not resume else None
                if route:
                    if route.task is None:
                        return jsonify({"accepted": False, "status": "clarify", "error": route.message}), 422
                    return publish_extension(route.task, task_id or uuid.uuid4().hex)
                entry = classify_task(task)
                from brain.config_flags import scheduler_runtime
                if resume and not scheduler_runtime(master_agent.config) and not master_agent._is_reception_task(task):
                    return jsonify(
                        {
                            "status": "rejected",
                            "accepted": False,
                            "error": "断点继续只支持开始接待",
                            "task": task,
                        }
                    ), 200
                if entry.intent is Intent.CHAT:
                    journal_emit(
                        "INBOUND",
                        event="chat",
                        text=task,
                        intent="chat",
                        risk=entry.risk.value,
                        inherit_task=False,
                        **_inbound(),
                    )
                    journal_emit(
                        "REJECTED",
                        event="chat",
                        text=task,
                        error="闲聊不会发给大脑",
                        ok=False,
                        inherit_task=False,
                    )
                    return jsonify(
                        {
                            "status": "rejected",
                            "accepted": False,
                            "intent": "chat",
                            "error": "闲聊不会发给大脑",
                            "task": task,
                        }
                    ), 200
                journal_emit(
                    "INBOUND",
                    event="publish",
                    text=task,
                    intent=entry.intent.value,
                    risk=entry.risk.value,
                    force_new=bool(data.get("force_new_task")),
                    resume=resume,
                    id=task_id,
                    inherit_task=False,
                    **_inbound(),
                )
                if not resume:
                    report = master_agent.get_task_preflight(task)
                    journal_emit(
                        "PREFLIGHT",
                        event="http",
                        text=task,
                        ready=report.get("ready"),
                        required=report.get("required"),
                        blockers=report.get("blockers"),
                        id=task_id,
                        inherit_task=False,
                    )
                    if report.get("required") and not report.get("ready"):
                        blockers = report.get("blockers") or []
                        journal_emit(
                            "REJECTED",
                            event="preflight",
                            text=task,
                            blockers=blockers,
                            error="；".join(str(item) for item in blockers) or "下游服务未就绪",
                            ok=False,
                            id=task_id,
                            inherit_task=False,
                        )
                        return jsonify(
                            {
                                "status": "rejected",
                                "accepted": False,
                                "ready": False,
                                "required": True,
                                "blockers": blockers,
                                "error": "；".join(str(item) for item in blockers)
                                or "下游服务未就绪",
                                "task": task,
                            }
                        ), 200
                subtask_list = master_agent.publish_global_task(
                    task, data["refresh"], task_id,
                    force_new_task=bool(data.get("force_new_task")),
                    resume=resume, options={"entry": request.headers.get("X-FQ-Source") or "api",
                                            'worksite_confirmed': data.get('worksite_confirmed') is True},
                )

            accepted = not (
                isinstance(subtask_list, dict) and subtask_list.get("ignored") is True
            )
            actual_task_id = (subtask_list.get("task_id") if isinstance(subtask_list, dict) else None) or master_agent.current_task_id
            error = (
                subtask_list.get("error") or subtask_list.get("reasoning_explanation")
                if isinstance(subtask_list, dict) else None
            )

            return (
                jsonify(
                    {
                        "status": "success",
                        "accepted": accepted,
                        "task_id": actual_task_id,
                        "requested_task_id": task_id,
                        "message": (
                            "Task published successfully"
                            if accepted
                            else (error or "Task was not accepted")
                        ),
                        "error": None if accepted else error,
                        "blocks_new_motion": bool(
                            isinstance(subtask_list, dict)
                            and subtask_list.get("blocks_new_motion")
                        ),
                        "data": subtask_list,
                    }
                ),
                200,
            )

        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            return jsonify({"error": "Internal server error", "details": str(e)}), 500

    @app.route("/api/reception/run", methods=["POST"])
    def reception_demo():
        """Same admission, status and controls as every other task; mock execution only."""
        from brain.config_flags import scheduler_runtime
        import uuid
        if not scheduler_runtime(master_agent.config):
            return jsonify({"success": False, "error": "接待演示需要统一 Runtime"}), 409
        body = request.get_json(silent=True) or {}
        options = {"mock": True, "headcount": body.get("headcount", 4),
                   "scenario": body.get("scenario", "normal"), "reflect": body.get("reflect", True)}
        task_id = "task-" + uuid.uuid4().hex
        result = master_agent.publish_global_task("开始接待", False, task_id, options=options)
        accepted = result.get("ignored") is not True
        return jsonify({"success": accepted, "accepted": accepted, "task_id": task_id,
                        "error": result.get("error"), "status": master_agent.get_task_status()}), 200

    @app.route("/api/reception/report", methods=["GET"])
    def reception_report():
        status = master_agent.get_task_status()
        if status.get("task_type") != "reception":
            return jsonify({"success": False, "error": "当前没有接待任务"}), 404
        from brain.api.reporting import reception_report as build_report
        return jsonify({"success": True, "report": build_report(status)})

    @app.get('/health')
    def health():
        return jsonify(application.health())

    from brain.api.views import register_views
    register_views(app, application)
    return app
