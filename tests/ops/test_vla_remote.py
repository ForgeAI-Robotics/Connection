import os
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from ops import vla_remote
from tests.ops.vla_fixture import action_result


class VlaRemoteTests(unittest.TestCase):
    def setUp(self):
        self.logdir = tempfile.TemporaryDirectory()
        os.environ["FQPLANNER_LOG_ROOT"] = self.logdir.name
        self.addCleanup(self.logdir.cleanup)
        self.addCleanup(os.environ.pop, "FQPLANNER_LOG_ROOT", None)
        vla_remote._HISTORY.clear()

    def test_start_command_follows_documented_runtime_sequence(self):
        argv, timeout, env = vla_remote.ssh_argv("start")
        self.assertGreaterEqual(timeout, 90)
        self.assertIn("ssh", argv)
        from shared.networks import lan
        self.assertEqual(argv[-2], lan().ssh_target("control"))
        remote = argv[-1]
        self.assertNotIn("run_phase_aware_action_stack.sh", remote)
        self.assertNotIn("navigation relay", remote)
        self.assertIn("g1_recovery_memory.training_capture_v1 preflight", remote)
        self.assertIn('(cd "$workspace" && "$capture_python" -m g1_recovery_memory.training_capture_v1', remote)
        self.assertIn("training_capture_runs_20261111/launcher/enable.env", remote)
        self.assertIn("source \"$enable_env\"", remote)
        self.assertIn("./run_agent_vla_runtime.sh start", remote)
        self.assertLess(remote.index("preflight"), remote.index("./run_agent_vla_runtime.sh start"))
        self.assertNotIn("./run_agent_vla_runtime.sh status", remote)
        self.assertIn("BRAIN_VLA_REAL_ACTION_ACK=PHYSICAL_ESTOP_READY", remote)
        self.assertNotIn("run_real_inference_stack.sh", remote)
        self.assertNotIn("run_phase_aware_action_stack.sh start", remote)
        self.assertNotIn("123", " ".join(argv))

    def test_stop_does_not_send_the_physical_ack(self):
        argv, _timeout, _env = vla_remote.ssh_argv("stop")
        remote = argv[-1]
        self.assertIn("./run_agent_vla_runtime.sh stop", remote)
        self.assertNotIn("BRAIN_VLA_REAL_ACTION_ACK", remote)

    def test_stop_all_keeps_the_o6_ack_and_never_targets_the_camera(self):
        argv, timeout, _env = vla_remote.ssh_argv("stop-all")
        remote = argv[-1]
        self.assertTrue(remote.endswith("./run_agent_vla_runtime.sh stop-all"))
        self.assertIn("BRAIN_VLA_REAL_ACTION_ACK=PHYSICAL_ESTOP_READY", remote)
        self.assertNotIn("camera", remote.lower())
        self.assertNotIn("preflight", remote)
        self.assertGreaterEqual(timeout, 60)

    def test_permission_denied_is_translated(self):
        def runner(_argv, _timeout, env=None):
            return subprocess.CompletedProcess(
                _argv, 255, stdout="", stderr="Permission denied (publickey)."
            )

        with self.assertRaises(RuntimeError) as raised:
            vla_remote.run("start", runner=runner)
        self.assertIn("操控机 SSH 登录失败", str(raised.exception))

    def test_successful_start_records_output(self):
        def runner(_argv, _timeout, env=None):
            return subprocess.CompletedProcess(
                _argv, 0, stdout="AGENT_VLA_RUNTIME_STARTED\nVLA_RUNTIME_RESULT " + json.dumps(action_result()) + "\n", stderr=""
            )

        text = vla_remote.run("start", runner=runner)
        self.assertTrue(text["confirmed"])
        self.assertIn("AGENT_VLA_RUNTIME_STARTED", vla_remote.history())
        self.assertIn("NX 网关独立管理", vla_remote.history())
        files = list(Path(self.logdir.name).glob("*/vla/monitor.log"))
        self.assertEqual(1, len(files))
        self.assertIn("AGENT_VLA_RUNTIME_STARTED", files[0].read_text(encoding="utf-8"))

    def test_live_runner_writes_each_line_as_it_arrives(self):
        completed = vla_remote._default_runner(
            ["python3", "-c", "print('VLA_STAGE 相机', flush=True); print('VLA_STAGE O6', flush=True)"],
            5,
        )
        self.assertEqual(completed.returncode, 0)
        text = next(Path(self.logdir.name).glob("*/vla/monitor.log")).read_text(encoding="utf-8")
        self.assertLess(text.index("VLA_STAGE 相机"), text.index("VLA_STAGE O6"))
        self.assertEqual(text.count("VLA_STAGE 相机"), 1)


if __name__ == "__main__":
    unittest.main()
