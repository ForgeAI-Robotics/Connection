"""Server-to-robot link monitor: timestamped ping logs plus a status file for the panel.

Read-only. It never sends anything to robot services.

* Pings the robot every 0.2 s and the LAN router every 1 s, for comparison.
* Writes these logs:
  * ``logs/<date>/link/robot_ping.log`` and ``router_ping.log``: every ping line, with a local timestamp;
  * ``logs/<date>/link/summary.log``: one line every 10 s;
  * ``logs/<date>/link/events.log``: spikes, loss runs, outages, AP changes.
* Keeps ``logs/link_monitor/status.json`` fresh for the panel (``/api/link``).
* Every 15 s it reads the robot's Wi-Fi link (``iw``) and load over SSH, using
  the existing DREAM_SSH_PASSWORD and the pinned G1_2 host key. If SSH is
  unavailable, ping logging continues on its own.

The 200 ms and 500 ms marks are for display only. They match the SONIC token
watchdog (200 ms) and the VLA safety heartbeat (0.5 s). This process enforces
nothing.

Run as ``python -m ops.link_monitor`` (systemd user unit ``connection-link-monitor``).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

ROBOT = os.environ.get("LINK_MONITOR_ROBOT", "192.168.31.33")
ROUTER = os.environ.get("LINK_MONITOR_ROUTER", "192.168.31.1")
ROBOT_INTERVAL_S = 0.2
ROUTER_INTERVAL_S = 1.0
LATE_S = 3.0            # a probe with no reply after this long counts as lost
KEEP_S = 600            # samples kept in memory (10 min)
SERIES_S = 300          # samples sent to the panel chart (5 min)
SPIKE_MS = 200.0        # display mark: SONIC token watchdog
CUTOFF_MS = 500.0       # display mark: VLA safety heartbeat
DOWN_AFTER_S = 3.0
SUMMARY_EVERY_S = 10
WIFI_EVERY_S = 15
STATUS_NAME = "link_monitor/status.json"

ROOT = Path(__file__).resolve().parents[2]
KNOWN_HOSTS = Path(os.environ.get(
    "LINK_MONITOR_KNOWN_HOSTS",
    str(ROOT / "data/deployments/g1_2_20261123/data/private/g1_2_nx_known_hosts")))
SSH_CONTROL = os.environ.get("LINK_MONITOR_SSH_CONTROL", "/tmp/connection-link-monitor-nx.sock")
ASKPASS = Path(__file__).resolve().parent / "ssh_askpass.sh"

REPLY = re.compile(r"icmp_seq=(\d+) .*time=([\d.]+) ms")
NO_ANSWER = re.compile(r"no answer yet for icmp_seq=(\d+)")
UNREACHABLE = re.compile(r"icmp_seq=(\d+) .*(Unreachable|unreachable)")
STAMP = re.compile(r"^\[(\d+\.\d+)\] ?")


def _log_root() -> Path:
    from shared.log_setup import log_root
    return log_root()


def status_path() -> Path:
    return _log_root() / STATUS_NAME


def _fmt(ts: float, ms: bool = True) -> str:
    text = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S.%f")
    return text[:-3] if ms else text[:-7]


class DailyFile:
    """Append-only file under logs/<date>/<subdir>/, reopened when the date changes."""

    def __init__(self, name: str, subdir: str = "link"):
        self.name = name
        self.subdir = subdir
        self.day = None
        self.fh = None
        self.lock = threading.Lock()

    def path(self, day: str | None = None) -> Path:
        return _log_root() / (day or datetime.now().strftime("%Y-%m-%d")) / self.subdir / self.name

    def write(self, line: str, ts: float | None = None) -> None:
        ts = time.time() if ts is None else ts
        day = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
        with self.lock:
            if day != self.day or self.fh is None:
                if self.fh:
                    self.fh.close()
                path = self.path(day)
                path.parent.mkdir(parents=True, exist_ok=True)
                self.fh = open(path, "a", encoding="utf-8", buffering=1)
                self.day = day
            self.fh.write(f"{_fmt(ts)} {line}\n")


EVENTS = DailyFile("events.log")
SUMMARY = DailyFile("summary.log")
_RECENT_EVENTS: deque = deque(maxlen=20)
_EVENT_LOCK = threading.Lock()


def event(text: str, ts: float | None = None) -> None:
    ts = time.time() if ts is None else ts
    EVENTS.write(text, ts)
    with _EVENT_LOCK:
        _RECENT_EVENTS.append([ts, text])


class Probe:
    """One long-running ``ping`` with per-probe bookkeeping."""

    def __init__(self, name: str, label: str, host: str, interval: float, report_events: bool):
        self.name, self.label, self.host, self.interval = name, label, host, interval
        self.report_events = report_events
        self.raw = DailyFile(f"{name}_ping.log")
        self.lock = threading.Lock()
        self.samples: dict[tuple[int, int], list] = {}   # key -> [send_ts, rtt_ms | None, final]
        self.order: deque = deque()
        self.gen = 0
        self.last_reply_ts: float | None = None
        self.last_rtt: float | None = None
        self.loss_run: list = []          # keys of the current run of lost probes
        self.down_since: float | None = None
        self.started = time.time()

    def run(self) -> None:
        env = dict(os.environ, LC_ALL="C")
        while True:
            self.gen += 1
            cmd = ["ping", "-D", "-n", "-O", "-i", str(self.interval), "-W", str(int(LATE_S)),
                   "-w", "3600", self.host]
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        text=True, bufsize=1, env=env)
                for line in proc.stdout:
                    self.handle(line.rstrip("\n"))
                proc.wait()
            except Exception as exc:  # keep logging even if ping itself fails
                self.raw.write(f"ping 启动失败: {exc}")
            time.sleep(1)

    def handle(self, line: str) -> None:
        m = STAMP.match(line)
        ts = float(m.group(1)) if m else time.time()
        body = line[m.end():] if m else line
        if body:
            self.raw.write(body, ts)
        now = time.time()
        if (r := REPLY.search(body)):
            seq, rtt = int(r.group(1)), float(r.group(2))
            key = (self.gen, seq)
            with self.lock:
                sample = self.samples.get(key)
                if sample is None:
                    sample = [ts - rtt / 1000.0, None, False]
                    self.samples[key] = sample
                    self.order.append(key)
                if key in self.loss_run:      # late reply: it was not lost after all
                    self.loss_run.remove(key)
                sample[1] = rtt
                sample[2] = True
                self.last_reply_ts, self.last_rtt = ts, rtt
                ended_run, self.loss_run = self.loss_run, []
                down_since, self.down_since = self.down_since, None
            if self.report_events:
                if ended_run:
                    first = self.samples[ended_run[0]][0] if ended_run[0] in self.samples else ts
                    event(f"{self.label} 连续丢包 {len(ended_run)} 个（约 {len(ended_run) * self.interval:.1f} 秒），"
                          f"从 {_fmt(first)[11:]} 开始", first)
                if down_since is not None:
                    event(f"{self.label} 恢复连通，中断约 {ts - down_since:.1f} 秒", ts)
                if rtt >= SPIKE_MS:
                    sent = ts - rtt / 1000.0
                    mark = "超过 0.5 秒，VLA 安全心跳会判定链路丢失" if rtt >= CUTOFF_MS else "超过 200 ms"
                    event(f"{self.label} 延迟尖峰 {rtt:.0f} ms（{mark}），发出于 {_fmt(sent)[11:]}", sent)
            return
        seq_match = NO_ANSWER.search(body) or UNREACHABLE.search(body)
        if seq_match:
            key = (self.gen, int(seq_match.group(1)))
            with self.lock:
                if key not in self.samples:
                    # "no answer yet" is printed when the next probe goes out.
                    self.samples[key] = [ts - self.interval, None, False]
                    self.order.append(key)

    def sweep(self, now: float) -> None:
        """Finalize late probes and drop old samples; called once a second."""
        with self.lock:
            for key in list(self.order)[-200:]:
                s = self.samples.get(key)
                if s and not s[2] and now - s[0] >= LATE_S:
                    s[2] = True
                    self.loss_run.append(key)
            while self.order and now - self.samples[self.order[0]][0] > KEEP_S:
                self.samples.pop(self.order.popleft(), None)
            last = self.last_reply_ts or self.started
            going_down = self.down_since is None and now - last >= DOWN_AFTER_S
            if going_down:
                self.down_since = last
        if going_down and self.report_events:
            event(f"{self.label} 不通（{DOWN_AFTER_S:.0f} 秒以上无回复）", last)

    def window(self, now: float, seconds: float) -> dict:
        with self.lock:
            rows = [s for s in self.samples.values() if now - s[0] <= seconds and s[2]]
        rtts = sorted(s[1] for s in rows if s[1] is not None)
        sent = len(rows)
        lost = sent - len(rtts)

        def pct(p):
            return round(rtts[min(len(rtts) - 1, int(p * len(rtts)))], 1) if rtts else None

        return {
            "sent": sent, "lost": lost,
            "loss_pct": round(100.0 * lost / sent, 1) if sent else None,
            "avg": round(sum(rtts) / len(rtts), 1) if rtts else None,
            "p50": pct(0.5), "p95": pct(0.95),
            "max": round(rtts[-1], 1) if rtts else None,
            "over_200": sum(1 for r in rtts if r >= SPIKE_MS),
            "over_500": sum(1 for r in rtts if r >= CUTOFF_MS),
        }

    def series(self, now: float) -> list:
        with self.lock:
            rows = [(s[0], s[1]) for s in self.samples.values() if now - s[0] <= SERIES_S and s[2]]
        rows.sort()
        return [[round(t - now, 1), None if r is None else round(r, 1)] for t, r in rows]

    def state(self, now: float) -> str:
        last = self.last_reply_ts
        if last is None:
            return "starting" if now - self.started < DOWN_AFTER_S else "down"
        if now - last >= DOWN_AFTER_S:
            return "down"
        w = self.window(now, 60)
        if w["over_500"] or w["lost"]:
            return "bad"
        if w["over_200"]:
            return "spiky"
        return "ok"


def nx_ssh(control_path: str) -> tuple[list[str], list[str], dict, str]:
    """SSH options for the NX: pinned G1_2 host key, DREAM_SSH_PASSWORD via askpass, given master socket."""
    from ops.services import _load_dotenv
    _load_dotenv()
    password = os.getenv("DREAM_SSH_PASSWORD", "").strip()
    target = f'{os.getenv("LINK_MONITOR_SSH_USER", "dev")}@{ROBOT}'
    common = ["-o", "ConnectTimeout=4", "-o", "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no",
              "-o", f"UserKnownHostsFile={KNOWN_HOSTS}", "-o", "GlobalKnownHostsFile=none",
              "-o", f"ControlPath={control_path}", "-o", "ServerAliveInterval=10"]
    env = dict(os.environ, LC_ALL="C")
    if password and ASKPASS.is_file():
        auth = ["-o", "NumberOfPasswordPrompts=1", "-o", "PreferredAuthentications=password",
                "-o", "PubkeyAuthentication=no"]
        env.update(SSH_ASKPASS=str(ASKPASS), SSH_ASKPASS_REQUIRE="force",
                   DISPLAY=env.get("DISPLAY") or ":0", SSH_ASKPASS_PASSWORD=password)
    else:
        auth = ["-o", "BatchMode=yes"]
    return common, auth, env, target


def ensure_nx_master(common, auth, env, target, control_path: str) -> str | None:
    """One persistent SSH master per control path; returns an error text, or None when it is up."""
    check = subprocess.run(["ssh", "-o", f"ControlPath={control_path}", "-O", "check", target],
                           capture_output=True, text=True, timeout=5)
    if check.returncode == 0:
        return None
    # stderr goes to a file, not a pipe: the backgrounded master keeps it open.
    with tempfile.TemporaryFile(mode="w+") as err:
        try:
            r = subprocess.run(["ssh", *common, *auth, "-o", "ControlMaster=yes",
                                "-o", "ControlPersist=300", "-f", "-N", target],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err,
                               env=env, timeout=15, start_new_session=True)
        except subprocess.TimeoutExpired:
            return "SSH 连接超时"
        if r.returncode != 0:
            err.seek(0)
            lines = [x for x in err.read().splitlines() if x.strip()]
            return "SSH 连接失败：" + (lines[-1] if lines else f"退出码 {r.returncode}")
    return None


class WifiReader:
    """Reads the robot's Wi-Fi link and load through one persistent SSH master."""

    def __init__(self):
        self.info: dict = {"available": False, "reason": "尚未读取"}
        self.last_bssid: str | None = None
        self.lock = threading.Lock()

    def _ssh(self) -> tuple[list[str], list[str], dict, str]:
        return nx_ssh(SSH_CONTROL)

    def _ensure_master(self, common, auth, env, target) -> str | None:
        return ensure_nx_master(common, auth, env, target, SSH_CONTROL)

    def read_once(self) -> None:
        if not KNOWN_HOSTS.is_file():
            self._set({"available": False, "reason": "缺少 G1_2 主机密钥固定文件，未读取信号"})
            return
        common, auth, env, target = self._ssh()
        problem = self._ensure_master(common, auth, env, target)
        if problem:
            self._set({"available": False, "reason": problem})
            return
        remote = ("for i in /sys/class/net/wl*; do n=${i##*/}; echo IF $n; LC_ALL=C iw dev $n link; done; "
                  "echo LOAD $(cat /proc/loadavg); echo UP $(cut -d' ' -f1 /proc/uptime)")
        try:
            out = subprocess.run(["ssh", *common, "-o", "BatchMode=yes", "-o", "ControlMaster=no", target, remote],
                                 capture_output=True, text=True, timeout=10, env=env,
                                 stdin=subprocess.DEVNULL, start_new_session=True)
        except subprocess.TimeoutExpired:
            self._set({"available": False, "reason": "SSH 读取超时"})
            return
        if out.returncode != 0:
            err = (out.stderr or "").strip().splitlines()
            self._set({"available": False, "reason": "SSH 读取失败：" + (err[-1] if err else f"退出码 {out.returncode}")})
            return
        info: dict = {"available": True, "read_at": time.time()}
        for line in out.stdout.splitlines():
            line = line.strip()
            if line.startswith("IF "):
                info["iface"] = line[3:]
            elif line.startswith("Connected to "):
                info["bssid"] = line.split()[2]
            elif line.startswith("Not connected"):
                info["bssid"] = None
            elif line.startswith("SSID:"):
                info["ssid"] = _decode_ssid(line[5:].strip())
            elif line.startswith("freq:"):
                info["freq_mhz"] = float(line.split()[1])
            elif line.startswith("signal:"):
                info["signal_dbm"] = int(line.split()[1])
            elif line.startswith("tx bitrate:"):
                info["tx_mbps"] = float(line.split()[2])
            elif line.startswith("rx bitrate:"):
                info["rx_mbps"] = float(line.split()[2])
            elif line.startswith("LOAD "):
                parts = line.split()
                info["load"] = [float(x) for x in parts[1:4]]
            elif line.startswith("UP "):
                info["uptime_s"] = float(line.split()[1])
        bssid = info.get("bssid")
        if self.last_bssid is not None and bssid != self.last_bssid:
            event(f"机器人 Wi‑Fi 切换 AP：{self.last_bssid} → {bssid}（信号 {info.get('signal_dbm')} dBm）")
        if bssid:
            self.last_bssid = bssid
        self._set(info)

    def _set(self, info: dict) -> None:
        with self.lock:
            self.info = info

    def get(self) -> dict:
        with self.lock:
            return dict(self.info)

    def run(self) -> None:
        while True:
            try:
                self.read_once()
            except Exception as exc:
                self._set({"available": False, "reason": f"读取异常：{exc}"})
            time.sleep(WIFI_EVERY_S)


def _decode_ssid(text: str) -> str:
    """iw prints non-ASCII SSID bytes as \\xNN escapes."""
    try:
        raw = re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), text)
        return raw.encode("latin-1").decode("utf-8")
    except Exception:
        return text


def _summary_line(label: str, w: dict) -> str:
    if not w["sent"]:
        return f"{label} 无样本"
    return (f"{label} 发{w['sent']} 丢{w['lost']} 平均{w['avg']} P95 {w['p95']} 最大{w['max']} ms "
            f">200ms {w['over_200']} >500ms {w['over_500']}")


def _display_path(path: Path) -> str:
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def main() -> None:
    robot = Probe("robot", "机器人", ROBOT, ROBOT_INTERVAL_S, report_events=True)
    router = Probe("router", "路由器", ROUTER, ROUTER_INTERVAL_S, report_events=False)
    wifi = WifiReader()
    for target in (robot.run, router.run, wifi.run):
        threading.Thread(target=target, daemon=True).start()
    event(f"监测启动：机器人 {ROBOT} 每 {ROBOT_INTERVAL_S} 秒，路由器 {ROUTER} 每 {ROUTER_INTERVAL_S} 秒")
    out = status_path()
    out.parent.mkdir(parents=True, exist_ok=True)
    last_summary = 0.0
    while True:
        time.sleep(1.0)
        now = time.time()
        robot.sweep(now)
        router.sweep(now)
        if now - last_summary >= SUMMARY_EVERY_S:
            last_summary = now
            info = wifi.get()
            wtxt = (f"Wi‑Fi {info.get('signal_dbm')} dBm AP {info.get('bssid')} {info.get('freq_mhz')} MHz "
                    f"发{info.get('tx_mbps')}/收{info.get('rx_mbps')} Mbit/s NX负载 {(info.get('load') or [None])[0]}"
                    if info.get("available") else f"Wi‑Fi 未读取（{info.get('reason')}）")
            SUMMARY.write(" | ".join([_summary_line("机器人", robot.window(now, SUMMARY_EVERY_S)),
                                      _summary_line("路由器", router.window(now, SUMMARY_EVERY_S)), wtxt]), now)
        with _EVENT_LOCK:
            events = list(_RECENT_EVENTS)[-8:]
        status = {
            "updated": now,
            "spike_ms": SPIKE_MS, "cutoff_ms": CUTOFF_MS,
            "robot": {"host": ROBOT, "interval_s": ROBOT_INTERVAL_S, "state": robot.state(now),
                      "last_rtt_ms": robot.last_rtt,
                      "last_reply_age_s": None if robot.last_reply_ts is None else round(now - robot.last_reply_ts, 1),
                      "windows": {k: robot.window(now, s) for k, s in (("10s", 10), ("60s", 60), ("600s", 600))},
                      "series": robot.series(now)},
            "router": {"host": ROUTER, "state": router.state(now), "last_rtt_ms": router.last_rtt,
                       "windows": {"60s": router.window(now, 60)}},
            "wifi": wifi.get(),
            "events": [[round(t, 3), text] for t, text in events],
            "log_dir": _display_path(EVENTS.path().parent),
        }
        tmp = out.with_suffix(".tmp")
        tmp.write_text(json.dumps(status, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, out)


def read_status() -> dict:
    """Panel helper: the latest status, or why there is none."""
    path = status_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"running": False, "error": "链路监测服务未运行（connection-link-monitor）"}
    except Exception as exc:
        return {"running": False, "error": f"状态读取失败：{exc}"}
    age = time.time() - float(data.get("updated") or 0)
    data["running"] = age < 5
    data["age_s"] = round(age, 1)
    if not data["running"]:
        data["error"] = f"链路监测已 {age:.0f} 秒未更新，服务可能已停止"
    return data


if __name__ == "__main__":
    main()
