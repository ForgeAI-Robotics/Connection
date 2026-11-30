"""Bind a Brain execution attempt to the original office simulation command."""

import http.client
import json
import re
import threading
import time
from urllib.parse import urlsplit

from contracts.tasks import CONTRACT_VERSION, Rejected


BACKEND = "g1_isaac_office"
PROTOCOL = "g1/isaac-office/v1"
OPERATIONS = {"office_navigate": ("goto", "office_arrived"), "office_gesture": ("gesture", "office_gesture_completed"),
              "office_observe": ("observe", "office_visual_description")}
TERMINALS = {"arrived": "succeeded", "completed": "succeeded", "failed": "failed", "unverified": "failed",
             "rejected": "failed", "stopped": "cancelled", "cancelled": "cancelled"}


def call(url, path, body=None, *, timeout=3.):
    origin = urlsplit(url)
    link = http.client.HTTPConnection(origin.hostname, origin.port, timeout=timeout)
    try:
        link.request("GET" if body is None else "POST", path, body=None if body is None else json.dumps(body),
                     headers={"Content-Type": "application/json"})
        response = link.getresponse()
        result = json.loads(response.read(524289))
        if response.status not in (200, 202):
            raise ValueError(str(result.get("error", "Isaac 未返回原命令回执"))[:500])
        if not isinstance(result, dict):
            raise ValueError("无效的 Isaac 执行回执")
        return result
    except http.client.HTTPException as exc:
        raise OSError("Isaac HTTP 连接失效") from exc
    finally:
        link.close()


def discover_target(url):
    try:
        value = call(url, "/api/office/contract")
        binding = value["binding"]
        if (binding["backend"] != BACKEND or binding["protocol"] != PROTOCOL
                or not re.fullmatch(r"[0-9a-f]{32}", binding["instance_id"])
                or not re.fullmatch(r"[0-9a-f]{64}", binding["map_sha256"])
                or not isinstance(value["points"], dict) or not isinstance(value["gestures"], dict)):
            raise ValueError("Isaac 接口、版本或场景不匹配")
        return {**value, "backend": BACKEND, "adapter_url": url}
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise Rejected("Isaac 办公室执行端未就绪，拒绝改发其他后端") from exc


class OfficePort:
    contract_version = CONTRACT_VERSION
    gate_open = True

    def __init__(self, url, target):
        if target.get("adapter_url") != url or target.get("backend") != BACKEND:
            raise Rejected("原任务的 Isaac 执行端发生变化")
        self.url = url
        self.binding = target["binding"]
        self.wakeup = threading.Event()

    def _body(self, command_id, request):
        action, _ = OPERATIONS[request["skill"]]
        return {"binding": self.binding, "task_id": request["task_id"], "command_id": command_id,
                "action": action, "target": request["parameters"]["target"]}

    def _call(self, endpoint, body, *, timeout=3.):
        result = call(self.url, "/api/office/" + endpoint, body, timeout=timeout)
        if any(result.get(key) != value for key, value in body.items()):
            raise ValueError("Isaac 响应未绑定原命令或执行实例")
        return result

    @staticmethod
    def _unknown(command_id, error="", *, timed_out=False):
        return {"command_id": command_id, "terminal": "", "stopped": False, "evidence": {},
                "error": str(error), "timed_out": timed_out}

    def abandon_waits(self):
        self.wakeup.set()

    def submit(self, command_id, request):
        body = self._body(command_id, request)
        if body["action"] == "observe":
            return {"accepted": not command_id, "command_id": command_id}
        try:
            response = self._call("submit", body)
            return {"accepted": response.get("accepted") is True, "command_id": command_id}
        except (OSError, ValueError) as exc:
            return {"accepted": False, "unclear": True, "error": str(exc)}

    def query(self, command_id, request):
        if not command_id:
            return self._unknown(command_id, "原观测没有可读的动作回执")
        body = self._body(command_id, request)
        try:
            record = self._call("query", body)
        except (OSError, ValueError) as exc:
            return self._unknown(command_id, exc)
        state = record["state"]
        terminal = TERMINALS.get(state, "")
        stopped = bool(terminal and record.get("stopped") is True)
        succeeded = terminal == "succeeded"
        return {"command_id": command_id, "terminal": terminal, "started": True if succeeded else None,
                "stopped": stopped, "resources_released": stopped, "raw": record,
                "evidence": {"identity_ok": True, "time_ok": True, "supports": succeeded,
                             "effect": OPERATIONS[request["skill"]][1], "simulated": True, "physical_execution": False,
                             "grade": "isaac_" + body["action"]}}

    def wait(self, command_id, request, *, interruptible=True):
        if not command_id:
            body = self._body(command_id, request)
            try:
                result = self._call("observe", body, timeout=65.)
            except (OSError, ValueError) as exc:
                return self._unknown(command_id, exc)
            return {"command_id": command_id, "terminal": "succeeded", "started": False,
                    "evidence": {"identity_ok": True, "time_ok": True, "supports": True,
                                 "effect": "office_visual_description", "frame": result["frame"],
                                 "text": result["text"], "model": result["model"], "simulated": True,
                                 "physical_execution": False, "grade": "isaac_front_rgb"}}
        deadline = time.monotonic() + float(request["deadline_sec"])
        while time.monotonic() < deadline:
            observed = self.query(command_id, request)
            if observed.get("stopped"):
                return observed
            if interruptible:
                if self.wakeup.wait(.25):
                    return self._unknown(command_id, "等待原动作已取消")
            else:
                time.sleep(.25)
        return self._unknown(command_id, "原动作的终态或停稳未核实", timed_out=True)

    def wait_completion(self, command_id, request):
        return self.wait(command_id, {**request, "deadline_sec": min(float(request["deadline_sec"]), 3.)},
                         interruptible=False)

    def cancel(self, command_id, request):
        if not command_id:
            return self._unknown(command_id)
        current = self.query(command_id, request)
        if current.get("stopped") is True:
            return current
        try:
            self._call("cancel", self._body(command_id, request))
        except (OSError, ValueError) as exc:
            return self._unknown(command_id, exc)
        # Arm cancellation returns home under the body lock before it can release.
        remaining = min(float(request["deadline_sec"]), 8.)
        return self.wait(command_id, {**request, "deadline_sec": remaining}, interruptible=False)

    def handoff_with_context(self, context):
        command_id = context.get("source_command_id")
        request = context.get("source_request")
        if not command_id or not request or request.get("task_id") != context["task_id"] or context.get("manual_skips"):
            return {"available": False, "confirmed": False}
        observed = self.query(command_id, request)
        return {"kind": context["kind"], "task_id": context["task_id"], "step_id": context["step_id"],
                "source_command_id": command_id, "available": True, "confirmed": observed.get("stopped") is True}
