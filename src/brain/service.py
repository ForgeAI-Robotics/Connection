"""Application bridge to the shared Runtime. External entry points keep their contracts."""
from __future__ import annotations

import threading
import uuid
from copy import deepcopy

from contracts.tasks import Rejected
from brain.adapters.ports import select_backend, target_identity
from brain.storage.tasks import load_existing
from brain.service_support import runtime_dir, control_task
from brain.extensions import Extensions, ReconcileExtensionRequest, extension_name
from shared.diagnostic_context import diagnostic_context, task_fields, report_exception


_ADMISSION = threading.RLock()


class BrainService:
    def __init__(self, config, planning, port_factory, *, reflection=None, runtime_factory=None, reasoner=None,
                 extensions=None):
        self.config = config
        self.planning = planning
        self.port_factory = port_factory
        self.reflection = reflection
        self.reasoner = reasoner
        self.extensions = extensions if extensions is not None else Extensions()
        self.discover_extension_target = lambda extension: extension.discover_target()
        self.wrap_extension_port = lambda port: port
        self.runtime = None
        self.plan_call = lambda runtime, options: self.planning.plan(runtime, options)
        self.select_call = lambda task, options: self.reasoner.select(task, options)
        self.advice_call = lambda context: self.reasoner.advise(context)
        self._drive_lock = threading.Lock()
        if runtime_factory is None:
            from brain.app import create_runtime
            runtime_factory = create_runtime
        self.runtime_factory = runtime_factory

    def _port(self, backend):
        return self.port_factory(backend)

    def publish(self, task, task_id, *, resume=False, options=None):
        from contracts.task_control import control_action
        extension = None
        if isinstance(task, dict):
            if resume or not task_id:
                raise Rejected("业务扩展需要显式的原始 task_id，续跑请走原任务控制接口")
            extension = self.extensions.for_task(task)
            task, parameters = extension.parse(task_id, task)
            options = {"entry": (options or {}).get("entry") or "business_extension",
                       "reflect": False, "extension_request": parameters}
        if control_action(task):
            raise Rejected("任务控制指令应使用控制入口，不创建新任务")
        from contracts.teaching import is_start
        teaching = extension is None and is_start(task)
        from shared.execution_profile import admission
        with admission(), _ADMISSION:
            if resume:
                runtime = self.attach()
                if extension_name(runtime.record) and not task_id:
                    raise Rejected("继续扩展任务必须指定原任务编号")
                if task_id and task_id != runtime.record.get("task_id"):
                    raise Rejected("续跑 task_id 与当前任务不符")
                if runtime.state in {"recovery_required", "paused", "waiting_human"}:
                    runtime.continue_current()
                elif runtime.state not in {"running", "verifying"}:
                    raise Rejected("当前任务不能续跑")
                self._launch(runtime)
                return self._response(runtime)
            task_id = task_id or uuid.uuid4().hex
            existing = load_existing(runtime_dir(self.config)) or {}
            if existing.get("task_id") == task_id:
                if (extension and extension_name(existing) == extension.name
                        and (existing.get("selection") or {}).get("extension_request") == parameters
                        and existing.get("plan_ready") is True):
                    return dict(self._extension_receipt(existing, extension, parameters), replayed_receipt=True)
                if extension:
                    raise ReconcileExtensionRequest("请核对原任务编号；本次未重复派发")
                raise Rejected("task_id 已存在；续跑须使用原任务的恢复入口")
            if extension:
                from brain.storage.tasks import KernelStore
                if any(event.get("task_id") == task_id for event in KernelStore(runtime_dir(self.config)).read_events()):
                    raise ReconcileExtensionRequest("原任务已有持久化事件，请按原编号核对")
            authority = getattr(self, 'body_control', None)
            if authority is not None:
                from contracts.body_control import ControlError
                try:
                    authority.assert_new_task_allowed()
                except ControlError as exc:
                    raise Rejected(str(exc)) from None
            options = options or {}
            if options.get('worksite_confirmed') is True:
                from contracts.body_control import stamp
                options = dict(options, worksite_confirmed_at=stamp())
            # Own a cancellable task before any model or remote planning call.
            from brain.adapters.ports import UnselectedPort
            package = extension.name if extension else ("teaching" if teaching else "generic")
            runtime = self._runtime(UnselectedPort(), package, extension)
            desc = task if isinstance(task, str) else (task[0] if task else "")
            from shared.execution_profile import applied_profile
            runtime.open_task(task_id, task_desc=desc, execution_backend="unselected", planning=True,
                              execution_target={"backend": "unselected"},
                              reflection_enabled=not teaching and options.get("reflect", True) is not False,
                              origin={"entry": options.get("entry", "api"),
                                      "business_extension": extension.name if extension else None,
                                      "environment_revision": (applied_profile() or {}).get("revision")})
            self._adopt(runtime)
        if extension:
            runtime.plan(lambda: self._plan_task(runtime, options, extension))
        else:
            runtime.plan(lambda: self._plan_task(runtime, options))
        if extension:
            record = runtime.snapshot()
            if not record.get("plan_ready"):
                reason = record.get("blocked_reason") or "扩展计划未就绪"
                if record.get("state") not in {"succeeded", "cancelled", "failed"}:
                    runtime.request_cancel()
                return {"accepted": False, "requested_task_id": task_id, "error": reason}
            self._launch(runtime)
            return self._extension_receipt(record, extension, parameters)
        self._launch(runtime)
        return self._response(runtime)

    def _runtime(self, port, package, extension=None):
        if extension is None:
            return self.runtime_factory(self.config, port, package=package)
        return self.runtime_factory(self.config, port, package=package, extension=extension)

    @staticmethod
    def _extension_receipt(record, extension, parameters):
        return {**extension.receipt_fields(parameters), "accepted": True, "status": "accepted",
                "task_id": record["task_id"], "package": extension.name, "state": record["state"],
                "execution_target": {"backend": extension.backend}}

    def _plan_task(self, runtime, options, extension=None):
        with diagnostic_context(**task_fields(runtime.record)):
            if extension:
                return self._plan_extension(runtime, extension, options["extension_request"])
            return self._plan_task_with_context(runtime, options)

    def _plan_extension(self, runtime, extension, parameters):
        from contracts.planning import Plan
        from brain.reasoning import selection

        target = self.discover_extension_target(extension)
        if not isinstance(target, dict) or target.get("backend") != extension.backend:
            raise Rejected("扩展未提供与登记后端一致的冻结目标")
        port = self.wrap_extension_port(extension.build_port(target))
        chosen = dict(selection(extension.name, "extension", "已校验外部业务请求",
                                sop=extension.sop), extension_request=parameters)
        if not runtime.bind_execution(chosen, extension.backend, target, port):
            return Plan(())
        plan = self.plan_call(runtime, {"business_extension": extension})
        kinds = extension.physical_skills | extension.observation_skills
        if any(step.kind not in kinds or not step.evidence for step in plan.steps):
            raise Rejected("扩展计划包含未登记或缺少效果合同的技能")
        return plan

    def _plan_task_with_context(self, runtime, options):
        from contracts.planning import Plan
        from brain.reasoning import selection
        from brain.packages.registry import match_name
        from brain.packages.reception import FRIDGE_START_TRIGGERS, RELAY2_START_TRIGGERS
        chosen = (self.select_call(runtime.record["task_desc"], options) if self.reasoner else
                  selection(match_name(runtime.record["task_desc"]) or "generic", "rules", "业务包选择"))
        if runtime.public_status()["state"] not in {"running", "paused"}:
            return Plan(())
        package = chosen["package"]
        backend = select_backend(self.config, package, mock=options.get("mock") is True)
        if runtime.record['task_desc'].strip().rstrip('。！!，, ') in FRIDGE_START_TRIGGERS:
            from brain.adapters.source_gate import source_gate_enabled
            if (chosen.get('workflow_variant') != 'real_from_fridge' or backend != 'reception_real'
                    or not source_gate_enabled(self.config)):
                raise Rejected('冰箱点版需要真机接待流程和 source_gate 执行端')
            if options.get('worksite_confirmed') is not True:
                raise Rejected('请确认机器人已在冰箱前站稳，可以开始开门')
            chosen = dict(chosen, worksite_confirmation=dict(source='operator_confirmation',
                observed_at=options['worksite_confirmed_at'], reference='operator-worksite:'+runtime.record['task_id']))
        relay2_variant = chosen.get('workflow_variant') == 'real_from_relay2'
        relay2_requested = runtime.record['task_desc'].strip().rstrip('。！!，, ') in RELAY2_START_TRIGGERS
        if relay2_variant or relay2_requested:
            from brain.adapters.source_gate import source_gate_enabled
            if not relay2_variant or not relay2_requested or backend != 'reception_real' or not source_gate_enabled(self.config):
                raise Rejected('中转点 2 版需要真机接待流程和 source_gate 执行端')
            if options.get('worksite_confirmed') is not True:
                raise Rejected('请确认左右手各摆好一罐可乐，人员已撤手')
            verification = runtime.record['door_verification']
            if verification.get('enabled') is not True or verification.get('mode') != 'auto':
                raise Rejected('中转点 2 版需要开启原双腕自动核验')
            chosen = dict(chosen, worksite_confirmation=dict(source='operator_confirmation',
                observed_at=options['worksite_confirmed_at'], reference='operator-worksite:'+runtime.record['task_id']))
        if chosen.get('workflow_variant') == 'fridge_close_test':
            from brain.adapters.source_gate import source_gate_enabled
            if backend != 'reception_real' or not source_gate_enabled(self.config):
                raise Rejected('独立精调／关门测试仅支持真机 source_gate 执行端')
            if options.get('worksite_confirmed') is not True:
                raise Rejected('独立测试前须确认定位、站立、门和手部状态已准备好')
            chosen = dict(chosen, test_confirmation=dict(source='operator_confirmation',
                observed_at=options['worksite_confirmed_at'], reference='fridge-test:'+runtime.record['task_id']))
        if (runtime.record['task_desc'] == '开始接待（导航真机＋操控真机）'
                and backend != 'reception_real'):
            raise Rejected('该按钮需要真机接待环境，不会改发仿真')
        if package == 'reception' and not chosen.get('workflow'):
            from brain.packages.reception_skill import load_skill
            skill = load_skill(self.config)
            real_workflow = backend == 'reception_real' and bool(skill.real_steps)
            chosen = dict(chosen, workflow=skill.snapshot(), sop=skill.real_sop if real_workflow else skill.sop)
            if real_workflow:
                chosen['workflow_variant'] = 'real'
        if backend in {'body_real', 'body_simple'}:
            from brain.packages.reception_skill import load_skill
            chosen = dict(chosen, body_capabilities=load_skill(self.config).snapshot())
        if (chosen.get("sop") or {}).get("id", "").endswith(".ros_sim_manipulation"):
            if backend != "reception_simple":
                raise Rejected("导航仿真＋操控模拟仅支持真实 ROS 导航仿真环境")
            backend = "reception_ros_sim_manipulation"
        if (chosen.get("sop") or {}).get("id", "").endswith(".sim_manipulation"):
            if backend != "reception_real":
                raise Rejected("导航真机＋操控模拟仅支持真机接待环境")
            backend = "reception_real_sim_manipulation"
        if (chosen.get('sop') or {}).get('id', '').endswith('.sim_navigation'):
            from brain.adapters.source_gate import source_gate_enabled
            if backend != 'reception_real':
                raise Rejected('导航模拟＋操控真机需要真机接待环境')
            if options.get('worksite_confirmed') is not True:
                raise Rejected('请通过导航模拟＋操控真机按钮确认现场作业姿态，模拟导航不能证明实际到位')
            authority = getattr(self, 'body_control', None)
            if authority is None:
                raise Rejected('真实操控必须启用大脑网关控制')
            from brain.packages.reception_skill import from_snapshot
            areas = {step.target_area for step in from_snapshot(chosen['workflow']).phases(real=True)
                     if step.kind in {'open_fridge','grasp_cola','close_fridge'}}
            if len(areas) != 1:
                raise Rejected('导航模拟模式只接受同一现场作业点的操控流程')
            confirmation = dict(observed_at=options['worksite_confirmed_at'],
                reference='operator-worksite:'+runtime.record['task_id'], target_area=next(iter(areas)))
            if source_gate_enabled(self.config):
                confirmation.update(source='operator_confirmation', simulated_navigation=True)
            else:
                status = authority.driver.status('gateway')
                native = authority.driver.native_facts(status, vla=True)
                confirmation.update(robot_serial=authority.robot, controller_instance_id=native['controller_instance_id'],
                                    ready=True, pose_verified=True)
            chosen = dict(chosen, worksite_confirmation=confirmation)
            backend = 'reception_sim_navigation_real'
        if chosen.get("workflow"):
            from brain.packages.reception_skill import from_snapshot, validate_backend
            skill = from_snapshot(chosen["workflow"])
            validate_backend(skill, backend)
            if backend in {"reception_simple", "reception_ros_sim_manipulation"}:
                from brain.adapters.ports import protocol_endpoints
                from shared.protocol_simulation import require_simulator_pair
                require_simulator_pair(protocol_endpoints("reception_simple"), kind="simple_physics",
                                       navigation_legs=skill.navigation_points,
                                       navigation_only=backend == "reception_ros_sim_manipulation" or
                                       (chosen.get("sop") or {}).get("id", "").endswith(".nav_only"),
                                       scene="office_ros_8001" if backend == "reception_ros_sim_manipulation" else None)
        if backend == "reception_mock":
            chosen = dict(chosen, sop={"id": "reception.demo", "version": "legacy",
                                      "description": "既有会议补货演示，不经过导航／操控 HTTP。"})
            chosen.pop("workflow", None)
        port = self._port(backend)
        if (backend in {'body_real', 'reception_real', 'reception_sim_navigation_real'}
                and not (chosen.get('sop') or {}).get('id', '').endswith('.nav_only')):
            discover = getattr(port, 'capabilities', None)
            capabilities = discover() if callable(discover) else None
            chosen = dict(chosen, vla_capabilities=deepcopy(capabilities))
            if backend == 'body_real' and capabilities:
                from contracts.vla import NATIVE_OPERATIONS
                if any(((capabilities.get('operations') or {}).get(op) or {}).get('configured') is True
                       for op in NATIVE_OPERATIONS):
                    from brain.skills.native_vla import catalog
                    chosen['native_vla'] = catalog(self.config, capabilities)
        if not runtime.bind_execution(chosen, backend, target_identity(self.config, backend), port):
            return Plan(())
        result = self.plan_call(runtime, options)
        if (any(step.kind == 'close_fridge_test' for step in result.steps)
                and chosen.get('workflow_variant') != 'fridge_close_test'):
            raise Rejected('独立关门测试只接受已登记的单独测试入口')
        if backend in {'body_real', 'reception_real', 'reception_sim_navigation_real'}:
            if ((self.config.get('reception_real') or {}).get('body_control') or {}).get('enabled') is True:
                unsupported = [s.kind for s in result.steps if s.kind not in
                               {'local', 'verify', 'navigate', 'open_fridge', 'grasp_cola', 'close_fridge',
                                'close_fridge_test', 'place_cola', 'align_station'}]
                if unsupported:
                    raise Rejected('联合控制尚未接入这些动作，整份计划未派发: ' + ', '.join(unsupported))
            from brain.skills.native_vla import require_operations
            if chosen.get('workflow_variant') in {'real', 'real_from_fridge', 'real_from_relay2'} and chosen.get('vla_capabilities') is None:
                from brain.config_flags import kernel_enabled
                if kernel_enabled(self.config):
                    raise Rejected('真机冰箱接待需要 VLA 明确声明 open_fridge/grasp_cola 能力，不能回退旧抓放')
            require_operations(result.steps, chosen.get('vla_capabilities'))
        return result

    def vla_effect(self, task_id, command_id, action, *, evidence=None, authorization='', auto_advance=False):
        from shared.execution_profile import admission
        with admission(), _ADMISSION:
            existing = load_existing(runtime_dir(self.config)) or {}
            if existing.get('task_id') != task_id or self._target_changed(existing):
                raise Rejected('任务或执行地址已变化，未操作原命令')
            if existing.get('execution_backend') not in {'body_real', 'reception_real', 'reception_sim_navigation_real'}:
                raise Rejected('模拟操控不接受真实 VLA 的暂停或效果确认凭据')
            runtime = self.attach()
            try:
                return runtime.vla_effect(task_id, command_id, action,
                    evidence=evidence, authorization=authorization, auto_advance=auto_advance)
            finally:
                if runtime.pending_vla_completion():
                    self._launch(runtime)  # Includes uncertain POST: query only, never replay finish.

    def _adopt(self, runtime):
        self.runtime = runtime

    def _execution_backend(self, existing):
        backend = existing.get("execution_backend")
        if backend:
            return backend
        # Compatibility with the already-reviewed single reception / generic slice.
        return {"generic": "desk", "look": "camera", "reception": "reception_real"}.get(existing.get("package"))

    def _target_changed(self, existing) -> bool:
        target = existing.get("execution_target")
        backend = self._execution_backend(existing)
        return bool(target) and target != target_identity(self.config, backend)

    def attach(self, *, ignore_target_change=False):
        existing = load_existing(runtime_dir(self.config)) or {}
        if not existing.get("task_id"):
            raise Rejected("没有内核任务；旧账本不能作为内核断点续跑")
        runtime = self.runtime
        if runtime and runtime.record.get("task_id") == existing["task_id"]:
            runtime.public_status()
            return runtime
        backend = self._execution_backend(existing)
        extension = self.extensions.for_record(existing)
        if extension and backend != "unselected":
            if backend != extension.backend:
                raise Rejected("原任务的扩展后端与声明不一致")
            try:
                port = self.wrap_extension_port(extension.build_port(existing.get("execution_target")))
            except Rejected:
                if not ignore_target_change:
                    raise
                from brain.adapters.ports import UnselectedPort
                port = UnselectedPort()
            runtime = self._runtime(port, extension.name, extension)
            self._adopt(runtime)
            return runtime
        changed = self._target_changed(existing)
        if changed and not ignore_target_change:
            raise Rejected("执行地址或后端已变化，先恢复原配置再核对原命令")
        from brain.adapters.ports import UnselectedPort
        # A stale address must not receive a cancel for a command that was never sent.
        if changed or backend == "unselected":
            port = UnselectedPort()
        else:
            port = self._port(backend or "")
        runtime = self._runtime(port, existing.get("package") or "reception", extension)
        self._adopt(runtime)
        return runtime

    def control(self, action, *, task_id=None, step_id=None, expected_command_id=None):
        if action not in {'pause', 'continue', 'cancel', 'skip', 'finish_teaching'}:
            raise Rejected(f'未知控制动作: {action}')
        from shared.execution_profile import admission
        with admission(check_block=(action in {'continue', 'skip'})), _ADMISSION:
            existing = load_existing(runtime_dir(self.config)) or {}
            current_id = existing.get('task_id')
            extension = self.extensions.for_record(existing)
            if extension and (not task_id or action == "skip"):
                raise Rejected("业务扩展控制必须指定原任务，且当前合同不支持跳步")
            if action == 'skip' and (not task_id or not isinstance(step_id, str) or not step_id):
                raise Rejected('跳过必须指定 task_id 和 step_id')
            if task_id is not None and task_id != current_id:
                raise Rejected("控制目标任务已变化，未操作新任务")
            if action == 'finish_teaching':
                if not current_id or existing.get('package') != 'teaching':
                    raise Rejected('当前没有可结束的示教任务')
                if existing.get('state') == 'succeeded':
                    return {'accepted': True, 'completed': True, 'no_op': True,
                            'task_id': current_id, 'state': 'succeeded'}
                runtime = self.attach()
                result = runtime.accept_input('finish_teaching')
                if runtime.record.get('plan_ready') and runtime.state == 'running':
                    self._launch(runtime)
                return dict(result, accepted=True, task_id=current_id, state=runtime.state)
            if existing.get('package') == 'teaching' and action != 'cancel':
                raise Rejected('本版示教只支持结束或取消，不支持暂停、续录或跳步')
            from contracts.tasks import TERMINAL_STATES
            if not current_id or existing.get('state') in TERMINAL_STATES:
                return {'accepted': True, 'completed': True, 'no_op': True,
                        'task_id': current_id, 'state': existing.get('state'),
                        **({'scope': 'extension_and_task'} if extension else {}),
                        'message': '当前没有进行中的任务，无需操作'}
            if action == 'cancel' and not extension:
                from brain.adapters.ports import UnselectedPort
                runtime = self.runtime_factory(self.config, UnselectedPort(),
                                               package=existing.get('package') or 'reception')
                self._adopt(runtime)
            else:
                runtime = self.attach(ignore_target_change=bool(extension and action == "cancel"))
            if action in {'continue', 'skip'} and (step_id is not None or expected_command_id is not None):
                current = runtime.public_status()
                if ((step_id is not None and step_id != (current.get('control_step_id') or ''))
                        or (expected_command_id is not None
                            and expected_command_id != (current.get('control_command_id') or ''))):
                    raise Rejected('当前环节或命令已变化，未重复执行，请刷新后重试')
            if (action == 'pause' and runtime.state == 'paused') or (
                    action == 'continue' and runtime.state in {'running', 'verifying'}):
                return {'accepted': True, 'no_op': True, 'task_id': current_id,
                        'state': runtime.state, 'message': '任务已经暂停' if action == 'pause' else '任务已经在执行或核验中'}
            payload, runtime = control_task(self.config, action, runtime=runtime, step_id=step_id)
            payload['task_id'] = current_id
            if payload.get("accepted") and action in {"continue", "skip"}:
                self._launch(runtime)
            return payload

    def _launch(self, runtime):
        # Standalone library calls are synchronous; the application installs its owner queue.
        self._drive(runtime)

    def confirm_advice(self, task_id, advice_id, expected_revision):
        from contracts.tasks import Rejected, KernelError
        from shared.execution_profile import admission
        enabled = ((self.config.get("brain") or {}).get("reasoning") or {}).get("confirm_recovery_advice") is True
        if not enabled:
            raise Rejected("建议确认尚未启用")
        with admission(), _ADMISSION:
            existing = load_existing(runtime_dir(self.config)) or {}
            if existing.get("task_id") != task_id:
                raise Rejected("任务已变化，未执行旧建议")
            from shared.execution_profile import applied_profile
            environment = existing.get("environment_revision")
            if self._target_changed(existing) or environment != (applied_profile() or {}).get("revision"):
                raise Rejected("执行环境已变化，未执行原环境建议")
            runtime = self.attach()
            receipt, fresh = runtime.claim_advice(advice_id, expected_revision)
            if not fresh:
                return {"accepted": True, "no_op": True, "task_id": task_id, "confirmation": receipt}
            action = receipt["action"]
            try:
                if action == "query_original":
                    result = runtime.query_advice_original()
                elif action == 'observe_scene':
                    result = runtime.observe_recovery_scene(advice_id)
                elif action == 'revise_plan':
                    result = runtime.apply_recovery_plan(advice_id)
                elif action in {"continue", "cancel"}:
                    result, _ = control_task(self.config, action, runtime=runtime)
                else:
                    result = {"accepted": True, "state": runtime.state, "informational": True,
                              "message": "已记录本次处理意见，未派发动作"}
            except (KernelError, ValueError, RuntimeError) as exc:
                result = {"accepted": False, "error": str(exc), "state": runtime.state}
            confirmation = runtime.finish_advice(advice_id, result) or receipt
            # The persisted claim is never replayed, including after a process restart.
            if result.get("accepted") and action in {"continue", "revise_plan"}:
                self._launch(runtime)
            elif action in {"query_original", "observe_scene"}:
                self.refresh_advice(runtime)
            return {**result, "task_id": task_id, "confirmation": confirmation}

    def refresh_advice(self, runtime):
        self._advise(runtime)

    def _drive(self, runtime):
        with diagnostic_context(**task_fields(runtime.record)):
            return self._drive_with_context(runtime)

    def _drive_with_context(self, runtime):
        while not runtime.planning_done.wait(.1):
            try:
                state = runtime.public_status()
            except Rejected:
                return
            if state.get("terminal") or state.get("state") == "paused":
                return
        with self._drive_lock:
            try:
                if runtime.public_status().get("terminal"):
                    return
            except Rejected:
                return
            try:
                runtime.await_vla_completion()
                runtime.drive()
            except Exception as exc:
                # Keep the programming/transport traceback before the business
                # state records its conservative string-only failure reason.
                report_exception(exc, component='brain.runtime', **task_fields(runtime.record))
                try:
                    runtime.fail_closed(str(exc))
                except Rejected:
                    return
            self._advise(runtime)
            if runtime.state in {"succeeded", "recovery_required", "cancelled", "failed"}:
                if runtime.record.get("reflection_enabled", True):
                    self._reflect(runtime)

    def advice_context(self, runtime):
        from brain.reasoning import RECOVERY_STATES, recovery_context
        if self.reasoner is None:
            return
        snapshot = runtime.snapshot()
        if snapshot.get('state') == 'waiting_human' and snapshot.get('waiting_input'):
            return  # Waiting for the user's finish signal is not a recovery incident.
        if snapshot.get("state") not in RECOVERY_STATES:
            return
        confirmation = snapshot.get('vla_confirmation') or {}
        if (snapshot.get('state') == 'waiting_human'
                and snapshot.get('blocked_reason') == 'vla_effect_confirmation'
                and confirmation.get('state') in {'running', 'waiting_result_confirmation'}
                and not confirmation.get('observation_error')
                and not confirmation.get('finish_rejection')):
            # Normal effect confirmation is not a recovery incident. The owner
            # continues querying the original command independently of advice.
            return
        # Do not repeat a model call merely because drive is called again.
        if (snapshot.get("recovery_advice") or {}).get("record_revision") == snapshot["revision"]:
            return
        return recovery_context(snapshot)

    def compute_advice(self, context):
        from brain.reasoning import fallback_advice
        try:
            return self.advice_call(context)
        except Exception as exc:
            return dict(fallback_advice(context), source="rules", error=str(exc)[:1000])

    def _advise(self, runtime):
        context = self.advice_context(runtime)
        if context is not None:
            runtime.record_advice(context, self.compute_advice(context))

    def _reflect(self, runtime):
        if self.reflection is not None:
            self.reflection(deepcopy(runtime.record))

    def _response(self, runtime):
        return {"reasoning_explanation": runtime.record.get("reasoning_explanation", ""),
                "subtask_list": runtime.public_status()["subtask_list"], "source": "kernel",
                "task_id": runtime.record["task_id"]}

    def status(self):
        from brain.service_support import status_view
        port = getattr(self.runtime, 'port', None)
        live = getattr(getattr(port, 'vla', None), 'latest_door_receipt', None)
        result = status_view(self.config, None, live_door_receipt=live)
        result["recovery_confirmation_enabled"] = (
            ((self.config.get("brain") or {}).get("reasoning") or {}).get("confirm_recovery_advice") is True)
        return result
