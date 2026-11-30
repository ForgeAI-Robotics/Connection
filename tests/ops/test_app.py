import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from ops.app import create_app
app = create_app()
from ops import services, vla_remote
from tests.ops.vla_fixture import action_result


class PanelAppTests(unittest.TestCase):
    def setUp(self):
        self.logdir = tempfile.TemporaryDirectory()
        os.environ["FQPLANNER_LOG_ROOT"] = self.logdir.name
        self.addCleanup(self.logdir.cleanup)
        self.addCleanup(os.environ.pop, "FQPLANNER_LOG_ROOT", None)
        services.PROBE_HISTORY.clear()
        services._LAST_MONITOR.clear()
        # Catalog/status tests must not inspect live processes or create an SSH
        # tunnel while checking the navigation card.
        for target, value in (
                ('ops.control.port_open', False),
                ('ops.tmuxctl.session_alive', False),
                ('ops.tmuxctl.unmanaged_pids', []),
                ('ops.services._tcp_open', False),
                ('ops.vla_remote.runtime_status', vla_remote.unknown_status('offline test')),
                ('ops.dream_remote.ensure_log_follower', None),
                ('ops.dream_remote.review_ready', False),
                ('ops.dream_remote.review_url_for_panel', 'http://127.0.0.1:9882')):
            mocked = patch(target, return_value=value)
            mocked.start()
            self.addCleanup(mocked.stop)
        self.client = app.test_client()

    def test_status_lists_layers(self):
        response = self.client.get("/api/status")
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["tmux"] in (True, False))
        self.assertEqual(
            [item["id"] for item in payload["brain"]],
            ["master", "deploy", "feishu", "voice"],
        )
        self.assertEqual([item["id"] for item in payload["environment"]], ["reception_nav", "reception_vla", "desk", "mujoco", "gs", "simple_o7"])
        self.assertEqual([item["id"] for item in payload["support"]], ["redis", "slaver"])
        ids = [item["id"] for group in ("brain", "environment", "support", "robot") for item in payload[group]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(set(ids), {item.id for item in services.catalog()})
        self.assertEqual([item["id"] for item in payload["robot"]], ["dream", "vla_camera", "vla", "gateway"])
        self.assertTrue(all(item["controllable"] for item in payload["brain"]))
        self.assertTrue(all(not item["controllable"] for item in payload["robot"] if item['id'] != 'gateway'))
        robot = {item["id"]: item for item in payload["robot"]}
        self.assertEqual(robot["vla"]["remote_actions"], ["start", "stop", "stop-all"])
        self.assertIn("stop-all", robot["vla"]["action_confirms"])
        self.assertEqual(
            robot["dream"]["remote_actions"],
            [],
        )
        self.assertFalse(robot["dream"]["action_confirms"])
        self.assertIn(":9882", robot["dream"]["review_url"])
        self.assertIn(robot["dream"]["review_ok"], (True, False))
        self.assertNotIn("review_url", robot["vla"])
        self.assertFalse(robot["dream"]["disabled_action"])

    def test_unknown_service_and_action(self):
        self.assertEqual(
            self.client.post("/api/services/nope/start").status_code, 404
        )
        self.assertEqual(
            self.client.post("/api/services/redis/explode").status_code, 400
        )

    def test_dream_controls_wait_for_navigation_sync(self):
        from unittest.mock import patch

        with patch("ops.dream_remote.run") as remote, patch("ops.tmuxctl.stop_session") as stop:
            for action in ("start", "restart", "stop", "stand-enter", "resume", "preflight"):
                with self.subTest(action=action):
                    response = self.client.post(f"/api/services/dream/{action}")
                    self.assertEqual(response.status_code, 400)
                    self.assertFalse(response.get_json()["ok"])
                    self.assertIn("导航入口待同步", response.get_json()["error"])
            remote.assert_not_called()
            stop.assert_not_called()

    def test_vla_start_uses_ssh_and_does_not_touch_tmux(self):
        from unittest.mock import patch

        with patch("ops.vla_remote.run", return_value=action_result()) as mocked:
            response = self.client.post("/api/services/vla/start")
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertTrue(response.get_json()["ok"])
        mocked.assert_called_once_with("start")

    def test_simple_remote_controls_and_logs_do_not_use_local_tmux(self):
        from unittest.mock import patch, call
        with patch('ops.simple_remote.run') as run, patch('ops.simple_remote.health', return_value={'ok': True}), \
             patch('ops.tmuxctl.stop_session') as local_stop, patch('ops.tmuxctl.start_session') as local_start:
            response = self.client.post('/api/services/simple_o7/restart')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(run.call_args_list, [call('stop'), call('start')])
            local_stop.assert_not_called()
            local_start.assert_not_called()
        with patch('ops.simple_remote.run', side_effect=RuntimeError('original command unresolved')) as run:
            self.assertEqual(self.client.post('/api/services/simple_o7/restart').status_code, 400)
            run.assert_called_once_with('stop')
        with patch('ops.simple_remote.logs', return_value=('remote command log', '/remote/episode/log', None)):
            result = self.client.get('/api/services/simple_o7/logs').get_json()
            self.assertEqual(result['text'], 'remote command log')

    def test_status_health_is_not_task_json(self):
        payload = self.client.get("/api/status").get_json()
        by_id = {item["id"]: item for item in payload["brain"]}
        for service_id in ("master", "deploy"):
            detail = (by_id[service_id].get("health") or {}).get("detail") or ""
            self.assertNotIn("subtask_list", detail)
            self.assertNotIn("\\u", detail)

    def test_source_does_not_publish_tasks(self):
        from pathlib import Path

        text = Path(__file__).resolve().parents[2].joinpath("src/ops/app.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("publish_task", text)

    def test_unit_file_kills_only_the_panel_process(self):
        text = Path(__file__).resolve().parents[2].joinpath(
            "infra/systemd/fqplanner-panel.service"
        ).read_text(encoding="utf-8")
        self.assertIn("KillMode=process", text)

    def test_logs_are_file_only_and_return_path(self):
        day = Path(self.logdir.name) / datetime.now().strftime("%Y-%m-%d") / "master"
        day.mkdir(parents=True)
        (day / "12-00-00.log").write_text("hello from file\n", encoding="utf-8")
        response = self.client.get("/api/services/master/logs")
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["id"], "master")
        self.assertEqual(payload["text"], "hello from file")
        self.assertTrue(payload["path"].endswith("master/12-00-00.log"))
        self.assertNotIn("tmux attach", payload["text"])
        self.assertNotIn("HTTP 探测", payload["text"])

    def test_master_logs_default_to_full_process_output(self):
        day = Path(self.logdir.name) / datetime.now().strftime("%Y-%m-%d") / "master"
        day.mkdir(parents=True)
        (day / "12-00-00.log").write_text("INFO startup ready\nordinary print\nTraceback\nRuntimeError: failed\n", encoding="utf-8")
        (day / "brain.log").write_text("INBOUND publish text=开始接待\n", encoding="utf-8")
        response = self.client.get("/api/services/master/logs")
        payload = response.get_json()
        self.assertIn("ordinary print", payload["text"])
        self.assertIn("Traceback\nRuntimeError: failed", payload["text"])
        self.assertTrue(payload["path"].endswith("master/12-00-00.log"))

    def test_master_http_kind_reads_access_log(self):
        day = Path(self.logdir.name) / datetime.now().strftime("%Y-%m-%d") / "master"
        day.mkdir(parents=True)
        (day / "http-access.log").write_text("GET /api/task_status 200\n", encoding="utf-8")
        response = self.client.get("/api/services/master/logs?kind=http")
        payload = response.get_json()
        self.assertIn("task_status", payload["text"])
        self.assertTrue(payload["path"].endswith("master/http-access.log"))

    def test_master_history_never_returns_a_live_failure_pin(self):
        day = Path(self.logdir.name) / datetime.now().strftime("%Y-%m-%d") / "master"
        day.mkdir(parents=True)
        (day / "brain.log").write_text("TASK fail error=timeout\n", encoding="utf-8")
        (day / "brain.pin").write_text("TASK fail error=timeout\n", encoding="utf-8")
        payload = self.client.get("/api/services/master/logs?kind=brain").get_json()
        self.assertIsNone(payload["pin"])
        self.assertIn('timeout', payload['text'])  # Historical evidence remains available.
