"""Independent pre-dispatch readiness for the S100 and VLA executors."""

class ExecutorNotReady(ValueError):
    def __init__(self, executor, blockers):
        self.code = f'{executor.upper()}_EXECUTOR_NOT_READY'
        self.executor = executor
        self.blockers = blockers
        super().__init__(self.code + ': ' + ', '.join(blockers))


class ExecutorReadiness:
    def __init__(self, port, ownership):
        self.port = port
        self.ownership = ownership

    def get(self, executor):
        if executor not in ('navigation', 'vla'):
            raise ValueError('UNKNOWN_TIANJI_EXECUTOR')
        blockers = []
        policy_label = None
        try:
            if executor == 'navigation':
                state = self.port.navigation_status()
                if state.get('motion_enabled') is not True:
                    blockers.append('MOTION_DISABLED')
                raw = state.get('motion_blockers')
                if isinstance(raw, list):
                    # This evidence exists only after a navigation task starts.
                    blockers.extend(str(x) for x in raw if x != 'LIVE_ADMISSION_NOT_CONFIRMED')
                    if state.get('motion_ready') is not True and not raw:
                        blockers.append('MOTION_READINESS_UNCONFIRMED')
                else:
                    blockers.append('MOTION_READINESS_UNCONFIRMED')
                if 'active_command_id' not in state or state['active_command_id']:
                    blockers.append('NAVIGATION_NOT_IDLE')
                online = True
            else:
                ownership = self.ownership()
                if ownership['executor_mode'] != 'agent':
                    blockers.append('VLA_MANUAL_MODE')
                if any(ownership.get(k) for k in ('home_in_progress', 'executor_release_in_progress',
                                                  'executor_connect_in_progress')):
                    blockers.append('VLA_HANDOFF_IN_PROGRESS')
                link = self.port.manipulation_status()
                online = link.get('online') is True
                state = link.get('control_status') or {}
                operations = (link.get('capabilities') or {}).get('operations') or {}
                grasp = operations.get('grasp_trash') or {}
                checkpoint = grasp.get('checkpoint')
                if grasp.get('configured') is True and isinstance(checkpoint, str):
                    policy_label = checkpoint.rsplit('/', 1)[-1]
                if not online:
                    blockers.append(str(link.get('error') or 'VLA_OFFLINE'))
                else:
                    blockers.extend(str(x) for x in (state.get('blockers') or []))
                    if state.get('ready') is not True:
                        blockers.append('VLA_CONTROL_NOT_READY')
                    if 'active_command_id' not in state or state['active_command_id']:
                        blockers.append('VLA_NOT_IDLE')
        except Exception as exc:
            online = False
            blockers.append(str(exc) or type(exc).__name__)
        status = dict(online=online, ready=online and not blockers, blockers=list(dict.fromkeys(blockers)))
        if executor == 'vla' and policy_label:
            status['policy_label'] = policy_label
        return status

    def require(self, *executors):
        failures = {}
        for executor in executors:
            status = self.get(executor)
            if not status['ready']:
                failures[executor] = status['blockers']
        if failures:
            executor = '_and_'.join(failures)
            blockers = [f'{name} {item}' for name, items in failures.items() for item in items]
            raise ExecutorNotReady(executor, blockers)
