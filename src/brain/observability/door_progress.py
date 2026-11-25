"""Display-only projection of one door command's downstream receipt."""


def _mapping(value):
    return value if isinstance(value, dict) else {}


def door_receipt(raw):
    raw = _mapping(raw)
    op = raw.get('operation')
    if op not in ('open_fridge', 'close_fridge') or not raw.get('task_id') or not raw.get('command_id'):
        return None
    handoff = _mapping(raw.get('handoff'))
    execution = _mapping(handoff.get('execution'))
    stage = _mapping(raw.get('progress')).get('execution_stage') or execution.get('execution_stage')
    alignment = _mapping(execution.get('alignment_result'))
    boundary = _mapping(_mapping(handoff.get('original_execution_failure')).get('execution_boundary'))
    error_boundary = _mapping(_mapping(_mapping(raw.get('error')).get('details')).get('execution_boundary'))
    align_requested = _mapping(execution.get('worker_command')).get('action') == 'align'
    aligned = (alignment.get('phase') == 'ready' or stage in ('harness_ready', 'harness_ready_waiting_o6', 'vla_preparing'))
    running = stage == ('vla_running' if op == 'open_fridge' else 'recorded_close_running')
    # The running stage is shared with configurations that do not use the alignment Harness.
    if running and execution.get('alignment'):
        aligned = True
    alignment_status = 'pending'
    if 'fridge_alignment' in (boundary.get('stage'), error_boundary.get('stage')):
        alignment_status = 'failed'
    elif aligned:
        alignment_status = 'ready'
    elif stage == 'harness_aligning':
        alignment_status = 'aligning'
    elif align_requested:
        alignment_status = 'requested'
    return (raw['task_id'], raw['command_id'], op), {
        'alignment': alignment_status, 'door_started': running or bool(raw.get('execution_ready_at')),
        'waiting_o6': stage == 'harness_ready_waiting_o6',
        'door_running': running and raw.get('state') == 'running',
    }
