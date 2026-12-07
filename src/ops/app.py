"""Independent operations UI; task submissions belong to the brain API."""
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, jsonify, render_template, request
from ops.services import *
from ops.control import (_start, _stop, _brain_state, _service_status, _remote_extra, _logs, service_description)
from ops import dream_remote, tmuxctl, vla_remote


def create_app(*, switch_pool=None):
    app = Flask(__name__)
    _STATUS_POOL = ThreadPoolExecutor(max_workers=12, thread_name_prefix='ops-health')

    def panel_services():
        return [service for service in catalog()
                if service.id != 'vla_camera' and (service.layer in {'brain', 'robot'} or service.id == 'simple_o7')]

    @app.get("/")
    def index():
        descriptions = [service_description(service) for service in panel_services()]
        bootstrap = {layer: [item for item in descriptions if item['layer'] == layer]
                     for layer in ('brain', 'environment', 'support', 'robot')}
        return render_template("index.html", bootstrap=bootstrap)


    # Environment application runs outside the request thread; polling reports progress.
    _SWITCH_POOL = switch_pool or ThreadPoolExecutor(max_workers=1, thread_name_prefix="ops-switch")
    switch_state = {"job": None}
    app.extensions["switch"] = switch_state
    import threading
    _SWITCH_GUARD = threading.Lock()
    _SERVICE_GUARD = threading.Lock()
    _SERVICE_LOCKS = {}
    _DIAGNOSTIC_GUARD = threading.BoundedSemaphore(2)
    _REPORT_GUARD = threading.BoundedSemaphore(2)


    @app.get("/api/execution")
    def api_execution():
        from ops.execution import Switcher
        try:
            result = Switcher().status()
            job = switch_state["job"]
            result['applying'] = result['switching'] or bool(job and not job.done())
            result['error'] = str(job.exception()) if job and job.done() and job.exception() else None
            return jsonify(result)
        except Exception as exc:
            return jsonify({'error': str(exc)}), 400


    @app.post("/api/execution/preview")
    def api_execution_preview():
        from ops.execution import Switcher
        try:
            return jsonify(Switcher().preview(request.get_json()))
        except Exception as exc:
            return jsonify({'error': str(exc)}), 400


    @app.post("/api/execution/apply")
    def api_execution_apply():
        from ops.execution import Switcher
        try:
            config = request.get_json()
            switcher = Switcher()
            switcher.preview(config)
            with _SWITCH_GUARD:
                if switch_state["job"] and not switch_state["job"].done():
                    return jsonify({'error': '正在应用环境，请稍后'}), 409
                switch_state["job"] = _SWITCH_POOL.submit(switcher.apply, config)
            return jsonify({'accepted': True}), 202
        except Exception as exc:
            return jsonify({'error': str(exc)}), 400


    @app.get("/api/status")
    def api_status():
        layer = request.args.get('layer')
        if layer and layer not in {'brain', 'environment', 'support', 'robot'}:
            return jsonify({'error': '未知服务层'}), 400
        # Keep the full catalog API for existing maintenance clients. The panel
        # only probes the services it displays, including on the first poll.
        available = panel_services() if request.args.get('view') == 'panel' else catalog()
        services = [s for s in available if not layer or s.layer == layer]
        items = list(_STATUS_POOL.map(lambda s: _service_status(s, include_pids=False), services))
        return jsonify(
            {
                "tmux": tmuxctl.tmux_available(),
                "attach": "tmux ls",
                "brain": [item for item in items if item["layer"] == "brain"],
                "environment": [item for item in items if item["layer"] == "environment"],
                "support": [item for item in items if item["layer"] == "support"],
                "robot": [item for item in items if item["layer"] == "robot"],
            }
        )


    @app.get("/api/services/<service_id>/logs")
    def api_logs(service_id: str):
        try:
            service = by_id(service_id)
        except KeyError:
            return jsonify({"error": "未知服务"}), 404
        raw_lines = request.args.get("lines") or 3000
        try:
            wanted = int(raw_lines)
        except (TypeError, ValueError):
            wanted = 3000
        lines = max(20, min(wanted, 8000))
        kind = request.args.get("kind") or "auto"
        text, path, pin = _logs(service, lines, kind)
        payload = {
                "id": service.id,
                "kind": kind,
                "text": text,
                "path": path,
                "pin": pin,
            }
        return jsonify(payload)

    @app.get('/api/brain/overview')
    def brain_overview():
        from ops.brain_view import overview
        return jsonify(overview())


    @app.get('/api/link')
    def api_link():
        # Status file written by ops.link_monitor; display only.
        from ops.link_monitor import read_status
        response = jsonify(read_status())
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.get('/api/robot')
    def api_robot():
        # Status file written by ops.robot_monitor; display only.
        from ops.robot_monitor import read_status
        response = jsonify(read_status())
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.get('/api/server')
    def api_server():
        # Status file written by ops.server_monitor; display only.
        from ops.server_monitor import read_status
        response = jsonify(read_status())
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.get('/api/brain/diagnostics')
    @app.get('/api/brain/diagnostics/export')
    def brain_diagnostics():
        # Fixed local log root only. Remote imports and filesystem paths belong to
        # the explicitly invoked CLI, never an unauthenticated HTTP file reader.
        from brain.observability.diagnostics import query_diagnostics
        allowed = {'task_id', 'command_id', 'request_id', 'date_from', 'date_to', 'limit'}
        if set(request.args) - allowed or any(len(request.args.getlist(k)) != 1 for k in request.args):
            return jsonify(error='不支持的诊断查询参数'), 400
        if not _DIAGNOSTIC_GUARD.acquire(blocking=False):
            return jsonify(error='诊断查询正在进行，请稍后重试'), 429
        try:
            result = query_diagnostics(**request.args.to_dict())
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        finally:
            _DIAGNOSTIC_GUARD.release()
        response = jsonify(result)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        if request.path.endswith('/export'):
            response.headers['Content-Disposition'] = 'attachment; filename="brain-diagnostics.json"'
        return response


    @app.get('/api/brain/task_diagnostics')
    def robot_diagnostic_report():
        from brain.api.diagnostic_reports import report_query, report_error
        from ops.diagnostic_reports import task_report
        try:
            task_id, refresh = report_query(request.args)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        if not _REPORT_GUARD.acquire(blocking=False):
            return jsonify(report_error(task_id, 'REPORT_QUERY_BUSY', '诊断摘要查询正在进行，请稍后重试')), 429
        try:
            payload, status = task_report(task_id, refresh and request.method == 'GET')
        finally:
            _REPORT_GUARD.release()
        response = jsonify(payload)
        response.status_code = status
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response


    @app.post("/api/services/<service_id>/<action>")
    def api_action(service_id: str, action: str):
        try:
            service = by_id(service_id)
        except KeyError:
            return jsonify({"error": "未知服务"}), 404
        if service.remote_control in {"ssh_dream", "ssh_vla", "ssh_vla_camera"}:
            required = {"start", "stop"} if action == "restart" else {action}
            if not required.issubset(service.remote_actions) or service.remote_control == 'ssh_vla' and action == 'restart':
                return jsonify(ok=False, error=service.disabled_reason or 'VLA 只支持分别启动与停止 HTTP'), 400
        allowed = {"start", "stop", "restart"} | set(service.remote_actions)
        if action not in allowed:
            return jsonify({"error": "不支持的操作"}), 400
        with _SERVICE_GUARD:
            operation = _SERVICE_LOCKS.setdefault(service.id, threading.Lock())
        if not operation.acquire(blocking=False):
            return jsonify(ok=False, service_id=service.id,
                           error='该服务的上一次操作还在进行，请稍候；其他服务可独立操作。'), 409
        try:
            from contextlib import nullcontext
            from shared.execution_profile import admission
            try:
                with nullcontext() if service.remote_control else admission(check_block=False):
                    result = None
                    if action == "start":
                        result = _start(service)
                    elif action == "stop":
                        result = _stop(service)
                    elif action == "restart":
                        _stop(service)
                        _start(service)
                    else:
                        result = _remote_extra(service, action)
            except Exception as exc:
                return jsonify({"ok": False, "confirmed": False, "error": str(exc)}), 400
            if service.remote_control == 'ssh_vla':
                if not isinstance(result, dict) or result.get('confirmed') is not True or result.get('ok') is not True:
                    return jsonify(ok=False, confirmed=False, error='VLA 未返回确认的启停结果'), 502
                return jsonify(ok=True, confirmed=True, message=result['message'], runtime=result['status'])
            return jsonify({"ok": True, "service": _service_status(service)})
        finally:
            operation.release()


    from ops.validation import register
    register(app)
    app.extensions["workers"] = (_STATUS_POOL, _SWITCH_POOL)
    return app
