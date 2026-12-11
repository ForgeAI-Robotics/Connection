"""Project a Runtime attempt and its known executor facts for the phone UI."""


def text(value, limit=480):
    return " ".join(str(value).split())[:limit] if value is not None else ""


def mapping(value):
    return value if isinstance(value, dict) else {}


def executor_observation(view, attempt, task_id):
    row = mapping(view.get('raw'))
    evidence = mapping(view.get('evidence'))
    if view.get('command_id') != attempt.get('command_id'):
        return {}
    progress = mapping(row.get('progress'))
    payload = mapping(row.get('result'))
    error = mapping(row.get('error'))
    matched = (row.get('command_id') == attempt['command_id'] and row.get('task_id') == task_id
               and evidence.get('identity_ok') is not False)
    if not matched:
        return dict(query_error=text(view.get('error') or evidence.get('verification_reason')
                                     or ('原命令查询超时' if view.get('timed_out') else None)))
    fault = row.get('error') if isinstance(row.get('error'), str) else None
    message = text(error.get('message') or fault or payload.get('reason') or payload.get('message')
                   or progress.get('message') or progress.get('reason'))
    return dict(command_id=attempt['command_id'], step_id=attempt.get('step_id'),
                executor_state=text(row.get('state'),80), executor_phase=text(progress.get('phase') or row.get('phase'),100),
                code=text(error.get('code') or payload.get('code') or progress.get('reason'),100),
                message=message, summary='VLA 推理后端拒绝连接' if
                'remote inference error' in message and 'Connection refused' in message else '',
                accepted_at=row.get('accepted_at'), started_at=row.get('started_at'),
                completed_at=row.get('completed_at'), verification=text(evidence.get('verification_reason'),100),
                original_stop_confirmed=matched and evidence.get('identity_ok') is True
                and evidence.get('time_ok') is True and view.get('stopped') is True
                and view.get('resources_released') is True,
                query_error=text(view.get('error')) if view.get('timed_out') else '')


def task_details(snapshot, attempt):
    target = snapshot.get('execution_target') or {}
    phase = snapshot.get('phase')
    buckets = snapshot.get('steps') or {}
    timeline = []
    for step in (snapshot.get('phase_order') or buckets):
        attempts = (buckets.get(step) or {}).get('attempts') or []
        last = attempts[-1] if attempts else {}
        timeline.append(dict(step=step, outcome=last.get('outcome') or None, finished=bool(last.get('finished')),
                             verdict=last.get('verdict') or None, current=step==phase))
    attempt = attempt or {}
    req = attempt.get('request') or {}
    body = req.get('body') or {}
    progress = attempt.get('progress') or {}
    gateway_error = progress.get('error') or mapping(snapshot.get('pending_progress')).get('error')
    return dict(phase=phase, initial_waypoint=target.get('initial_waypoint'), goal=target.get('goal'),
                command_id=attempt.get('command_id'), attempt_id=attempt.get('attempt_id'),
                skill=req.get('skill'), arm=body.get('arm'), target=body.get('target_id') or body.get('object_id'),
                deadline_sec=req.get('deadline_sec'), outcome=attempt.get('outcome'),
                last_error=text(gateway_error), awaiting_receipt=snapshot.get('command_unknown') is True,
                holding=snapshot.get('holding'), timeline=timeline)
