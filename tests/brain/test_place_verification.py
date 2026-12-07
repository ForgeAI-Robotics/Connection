"""place_cola automatic verification (2026-12-04): one head image + original measured arm return, like close."""
from datetime import timedelta
import json
import tempfile
import unittest

from brain.adapters.door_verification import (
    DoorObserver, PLACE_SCHEMA, PLACE_CONTRACT, settings, semantic_pass,
)
from contracts.vla import validate_evidence
from tests.brain.test_door_verification import Camera


def answer(**overrides):
    value = dict(schema=PLACE_SCHEMA, operation='place_cola', cans_on_table=2,
                 cans_upright=True, hands_clear=True, confidence=.96, reason='两罐直立')
    value.update(overrides)
    return value


class PlaceVisionTests(unittest.TestCase):
    def make(self, arm_valid=True, **overrides):
        camera = Camera(); camera.arm['valid'] = arm_valid
        original = camera.latest

        def latest(*args, **kwargs):
            meta, raw = original(*args, **kwargs)
            meta['task_binding']['operation'] = 'place_cola'
            return meta, raw
        camera.latest = latest
        calls = []

        def chat(endpoint, messages, **kwargs):
            calls.append(messages)
            return json.dumps(answer(**overrides))
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        observer = DoorObserver({'reception_real': {}}, tmp.name, camera=camera, chat=chat)
        context = dict(task_id='t', command_id='place', attempt_id='a', operation='place_cola', object_id='cola_can_1',
                       execution_ready_at=(camera.after - timedelta(seconds=1)).isoformat())
        return observer.sample(context), camera, calls

    def test_head_image_upright_cans_and_arm_return_pass(self):
        result, camera, calls = self.make()
        self.assertEqual(result['status'], 'pass', result)
        self.assertEqual(camera.calls, ['ego_view', 'ego_view'])
        evidence = result['evidence']
        self.assertEqual(evidence['visual_contract'], PLACE_CONTRACT)
        self.assertTrue(all(evidence[k] is True for k in
                            ('object_at_target', 'released', 'hands_clear_of_object', 'arms_returned')))
        self.assertIn('数出桌面上的可乐罐有几罐', calls[0][0]['content'][0]['text'])
        validate_evidence('place_cola', 'cola_can_1', evidence, camera.after.isoformat())

    def test_missing_arm_receipt_never_calls_vlm(self):
        result, _, calls = self.make(arm_valid=False)
        self.assertEqual(result['status'], 'unknown'); self.assertEqual(calls, [])

    def test_any_number_of_cans_on_the_table_passes(self):
        for count in (1, 2, 3):
            result, _, _ = self.make(cans_on_table=count)
            self.assertEqual(result['status'], 'pass', count)

    def test_no_can_fallen_can_hands_or_unknown_never_pass(self):
        for overrides in (dict(cans_on_table=0), dict(cans_on_table=None),
                          dict(cans_on_table='2'), dict(cans_upright=False), dict(cans_upright=None),
                          dict(hands_clear=False), dict(hands_clear=None), dict(confidence=.5)):
            result, _, _ = self.make(**overrides)
            self.assertEqual(result['status'], 'unknown', overrides)
            self.assertNotIn('evidence', result)
            self.assertFalse(semantic_pass(answer(**overrides), .9, 'place_cola'), overrides)

    def test_settings_advertise_place_contract(self):
        self.assertEqual(settings({'reception_real': {}})['place_evidence_contract'], PLACE_CONTRACT)


if __name__ == '__main__':
    unittest.main()
