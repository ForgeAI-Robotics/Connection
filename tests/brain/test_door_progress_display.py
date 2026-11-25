"""Only the reception display is split; both rows refer to the same Runtime attempt."""
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock

from brain.adapters.vla_client import VlaClient
from brain.kernel.runtime import status_from_record


class DoorProgressTests(unittest.TestCase):
    def record(self, op):
        return dict(task_id='t', package='reception', state='running', cursor=0,
                    phase='door', phase_specs=[dict(step_id='door', kind=op)],
                    steps={'door': {'attempts': [dict(command_id='c', attempt_id='a', submitted=True)]}})

    def receipt(self, op, stage, **fields):
        return dict(task_id='t', command_id='c', operation=op, progress=dict(execution_stage=stage), **fields)

    def test_live_display_uses_existing_poll_and_requires_matching_identity(self):
        client = VlaClient('http://offline.invalid')
        record = self.record('open_fridge')
        client.http = Mock()
        for stage, alignment in [('harness_aligning', 'aligning'), ('harness_ready_waiting_o6', 'ready')]:
            client.http.request_json.return_value = (self.receipt('open_fridge', stage), 200, {})
            client.task('c')
            view = status_from_record(record, live_door_receipt=client.latest_door_receipt)
            row, = view['subtask_list']
            self.assertEqual(view['total'], 1)
            self.assertFalse(row['done'])
            self.assertEqual(row['door_progress']['alignment'], alignment)
            self.assertFalse(row['door_progress']['door_started'])
        for foreign in [dict(task_id='old'), dict(command_id='old'), dict(operation='close_fridge')]:
            raw = dict(self.receipt('open_fridge', 'vla_running'), **foreign)
            client.http.request_json.return_value = (raw, 200, {})
            client.task(raw['command_id'])
            row, = status_from_record(record, live_door_receipt=client.latest_door_receipt)['subtask_list']
            self.assertNotIn('door_progress', row)

    def test_each_verification_row_requires_its_own_matching_attempt(self):
        for operation, label in [('open_fridge', '确认冰箱已打开且双手离开门'),
                                 ('grasp_cola', '确认已抓取可乐且双手离开门'),
                                 ('close_fridge', '确认冰箱已关闭且双手离开门')]:
            with self.subTest(operation=operation):
                record = self.record(operation)
                record['phase_specs'].append(dict(step_id='verify', kind='verify', display_name='旧名称'))
                record['steps']['door']['attempts'][-1]['verdict'] = 'PASS'
                check = record['steps']['verify'] = dict(status='done')
                for receipt, expected in [(None, False), ('old-attempt', False), ('a', True)]:
                    check['verified_attempt_id'] = receipt
                    view = status_from_record(record)
                    action, verify = view['subtask_list']
                    self.assertEqual(view['phase_labels']['verify'], label)
                    self.assertEqual(verify['display_name'], label)
                    self.assertTrue(action['done'])
                    self.assertEqual((verify['done'], verify['effect_verified']), (expected, expected))
                check['status'] = 'manual_skipped'
                verify = status_from_record(record)['subtask_list'][1]
                self.assertEqual(verify['status'], 'skipped')
                self.assertFalse(verify['effect_verified'])

    def test_terminal_close_uses_saved_receipt_after_reload(self):
        record = self.record('close_fridge')
        attempt, = record['steps']['door']['attempts']
        receipt = self.receipt('close_fridge', 'recorded_close_running', state='succeeded',
            handoff={'execution': {'alignment_result': {'phase': 'ready'}}})
        attempt.update(finished=True, verdict='PASS', progress={'evidence': {'downstream': receipt}})
        row, = status_from_record(record)['subtask_list']
        self.assertEqual(row['door_operation'], 'close_fridge')
        self.assertEqual(row['door_progress']['alignment'], 'ready')
        self.assertTrue(row['door_progress']['door_started'])
        self.assertFalse(row['door_progress']['door_running'])
        del attempt['progress']
        row, = status_from_record(record)['subtask_list']
        self.assertNotIn('door_progress', row)

    def test_browser_rows_for_each_receipt_and_missing_evidence(self):
        page = Path('src/entries/web/templates/index.html').read_text()
        code = page[page.index('        function doorProgressRows'):page.index('        function renderTaskProgress')]
        subprocess.run(['node', '-e', code + """
const assert = require('node:assert/strict');
for (const [op, label] of [['open_fridge','开冰箱'],['close_fridge','关冰箱']]) {
    const task = {door_operation:op, step_id:'door', status:'pending', done:false};
    const view = {phase:'door', state:'running', current_command:{command_id:'c'}};
    function rows(progress, status='pending') {
        return doorProgressRows({...task, status, done:status === 'success', door_progress:progress}, view);
    }
    assert.deepEqual(rows({}).map(r => r.display_name), ['精调'+label+'站位', label]);
    assert.deepEqual(doorProgressRows({...task, start_position:'operator_placed'},view).map(r => r.display_name),
        op === 'open_fridge' ? [label] : ['精调'+label+'站位', label]);
    assert.equal(rows({alignment:'aligning'})[0].stage_note, '精调中');
    assert.equal(rows({alignment:'ready',waiting_o6:true})[1].stage_note, '等待 O6 就绪');
    const running = rows({alignment:'ready', door_started:true, door_running:true});
    assert.equal(running[0].status, 'success');
    assert.equal(running[1].stage_note, '执行中');
    assert.equal(rows({alignment:'failed'}, 'failure')[0].status, 'failure');
    assert.equal(rows({alignment:'failed'}, 'failure')[1].status, 'pending');
    assert.equal(rows({alignment:'ready'}, 'skipped')[0].status, 'success');
    assert.equal(rows({}, 'success')[0].status, 'pending');
    assert.equal(rows({}, 'success')[1].status, 'success');
}
assert.equal(doorProgressRows({step_id:'grasp'}, {}).length, 1);
"""], check=True, capture_output=True, text=True)
