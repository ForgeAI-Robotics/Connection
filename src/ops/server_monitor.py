"""Brain-server resource monitor: CPU threads, load, memory, GPU and the heaviest processes.

Read-only. It measures this server (the one that runs the brain and the VLA
models) so that other people's jobs on the shared machine are visible before
and during a real-robot run. It never changes any process.

* Every second: per-thread CPU busy share, load, memory.
* Every 2 s: CPU per process group and the threads each group may use.
* Every 3 s: GPU utilisation, memory, temperature, and GPU memory per process.
* Writes ``logs/<date>/server/summary.log`` (one line every 10 s) and
  ``logs/<date>/server/events.log`` (heavy jobs appearing or ending, reserved
  threads becoming busy).
* Keeps ``logs/server_monitor/status.json`` fresh for the panel (``/api/server``).

``SERVER_MONITOR_RESERVED`` (default ``0-7``) names the CPU threads kept for the
VLA models. The busy marks below only colour the panel; this process enforces
nothing.

Run as ``python -m ops.server_monitor`` (systemd user unit ``connection-server-monitor``).
"""
from __future__ import annotations

import json
import os
import pwd
import re
import subprocess
import threading
import time
from collections import deque

from ops.link_monitor import DailyFile, _display_path, _log_root

STATUS_NAME = "server_monitor/status.json"
KEEP_S = 600
PROC_EVERY_S = 2.0
GPU_EVERY_S = 3.0
SUMMARY_EVERY_S = 10
HEAVY_CORES = 2.0        # a group of other people's processes above this is reported as an event
LISTED_CORES = 0.3       # groups below this are folded into "其余进程合计"
BUSY_MARK = 50.0         # display marks for the reserved threads (10 s average)
FULL_MARK = 80.0
CLK = os.sysconf("SC_CLK_TCK")

EVENTS = DailyFile("events.log", "server")
SUMMARY = DailyFile("summary.log", "server")
_RECENT_EVENTS: deque = deque(maxlen=30)
_EVENT_LOCK = threading.Lock()


def event(text: str, ts: float | None = None) -> None:
    ts = time.time() if ts is None else ts
    EVENTS.write(text, ts)
    with _EVENT_LOCK:
        _RECENT_EVENTS.append([ts, text])


def parse_cpus(text: str) -> list[int]:
    """``0-3,8`` -> [0, 1, 2, 3, 8]."""
    out: list[int] = []
    for part in (text or "").strip().split(","):
        part = part.strip()
        if not part:
            continue
        low, _, high = part.partition("-")
        out.extend(range(int(low), int(high or low) + 1))
    return sorted(set(out))


def format_cpus(cpus) -> str:
    """[0, 1, 2, 3, 8] -> ``0-3,8``."""
    cpus = sorted(set(cpus))
    parts, start = [], None
    for index, cpu in enumerate(cpus):
        if start is None:
            start = cpu
        if index + 1 == len(cpus) or cpus[index + 1] != cpu + 1:
            parts.append(str(start) if start == cpu else f"{start}-{cpu}")
            start = None
    return ",".join(parts)


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def cpu_layout() -> dict:
    """Thread ids by kind. Hybrid Intel CPUs expose performance and efficiency cores separately."""
    count = os.cpu_count() or 1
    fast = parse_cpus(_read("/sys/devices/cpu_core/cpus"))
    slow = parse_cpus(_read("/sys/devices/cpu_atom/cpus"))
    if not fast and not slow:
        fast = list(range(count))
    siblings = {_read(f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list").strip()
                for cpu in range(count)}
    siblings.discard("")
    return {"threads": count, "cores": len(siblings) or count, "fast": fast, "slow": slow}


LAYOUT = cpu_layout()
RESERVED = [cpu for cpu in parse_cpus(os.environ.get("SERVER_MONITOR_RESERVED", "0-7"))
            if cpu < LAYOUT["threads"]]


class CpuSampler:
    """Per-thread busy share from /proc/stat deltas."""

    def __init__(self):
        self.prev = self._snap()
        self.per_cpu = [0.0] * LAYOUT["threads"]
        self.recent: deque = deque(maxlen=3)      # last few per-thread samples, for a steadier bar chart
        self.series: deque = deque()              # [ts, total, reserved, fast_other, slow]

    @staticmethod
    def _snap() -> dict:
        out = {}
        for line in _read("/proc/stat").splitlines():
            if line.startswith("cpu") and line[3:4].isdigit():
                parts = line.split()
                values = [int(x) for x in parts[1:9]]
                out[int(parts[0][3:])] = (sum(values), values[3] + values[4])
        return out

    @staticmethod
    def _mean(values, cpus) -> float | None:
        picked = [values[cpu] for cpu in cpus if cpu < len(values)]
        return round(sum(picked) / len(picked), 1) if picked else None

    def sample(self, now: float) -> None:
        snap = self._snap()
        busy = []
        for cpu in range(LAYOUT["threads"]):
            total, idle = snap.get(cpu, (0, 0))
            ptotal, pidle = self.prev.get(cpu, (total, idle))
            span = total - ptotal
            busy.append(round(100.0 * (1 - (idle - pidle) / span), 1) if span > 0 else 0.0)
        self.prev = snap
        self.recent.append(busy)
        self.per_cpu = [round(sum(col) / len(col), 1) for col in zip(*self.recent)]
        others_fast = [cpu for cpu in LAYOUT["fast"] if cpu not in RESERVED]
        self.series.append([now, self._mean(busy, range(LAYOUT["threads"])), self._mean(busy, RESERVED),
                            self._mean(busy, others_fast), self._mean(busy, LAYOUT["slow"])])
        while self.series and now - self.series[0][0] > KEEP_S:
            self.series.popleft()

    def average(self, now: float, seconds: float, column: int) -> float | None:
        values = [row[column] for row in self.series if now - row[0] <= seconds and row[column] is not None]
        return round(sum(values) / len(values), 1) if values else None

    def peak(self, now: float, seconds: float, column: int) -> float | None:
        values = [row[column] for row in self.series if now - row[0] <= seconds and row[column] is not None]
        return max(values) if values else None


OURS = (("prepared_compute", "VLA 模型进程"), ("bridge_service.py", "VLA 接口"),
        ("run_vla_inference", "VLA 推理"), ("phase_aware_inference", "VLA 推理"),
        ("-m brain", "大脑 brain"))
DOCKER = re.compile(r"docker[-/]([0-9a-f]{12})[0-9a-f]*")


class ProcessSampler:
    """CPU per process group from /proc/<pid>/stat deltas, with the threads each group may use."""

    def __init__(self):
        self.prev: dict[int, int] = {}
        self.prev_ts = time.time()
        self.groups: list[dict] = []
        self.meta: dict[int, tuple] = {}          # pid -> (start_ticks, key, label, owner)
        self.containers: dict[str, str] = {}
        self.containers_at = 0.0
        self.heavy: dict[str, int] = {}           # other people's heavy groups: key -> consecutive samples
        self.reported: dict[str, str] = {}
        self.first = True
        self.lock = threading.Lock()

    def _container_names(self, now: float) -> None:
        if now - self.containers_at < 60:
            return
        self.containers_at = now
        try:
            out = subprocess.run(["docker", "ps", "--format", "{{.ID}} {{.Names}}"], capture_output=True,
                                 text=True, timeout=5).stdout
            self.containers = dict(line.split(None, 1) for line in out.splitlines() if " " in line)
        except Exception:
            pass

    def _describe(self, pid: int, comm: str) -> tuple[str, str, str]:
        """(group key, label, owner) where owner is ours / other / system."""
        cmd = _read(f"/proc/{pid}/cmdline").replace("\0", " ").strip()
        for needle, label in OURS:
            if needle in cmd:
                return "ours:" + label, label, "ours"
        if "/workspace/Connection/" in cmd:
            return "ours:connection", "面板、监测与入口", "ours"
        match = DOCKER.search(_read(f"/proc/{pid}/cgroup"))
        if match:
            name = self.containers.get(match.group(1), match.group(1))
            return "docker:" + match.group(1), f"容器 {name}", "other"
        try:
            uid = os.stat(f"/proc/{pid}").st_uid
            user = pwd.getpwuid(uid).pw_name
        except (OSError, KeyError):
            uid, user = -1, "?"
        if not cmd or uid < 1000:
            return "system:" + comm, comm, "system"
        name = comm
        parts = cmd.split()
        if comm == "MainThread":            # a renamed main thread says nothing; use the program name
            name = os.path.basename(parts[0])
        if "python" in os.path.basename(parts[0]):
            for index, part in enumerate(parts[1:], 1):
                if part == "-m" and index + 1 < len(parts):
                    name = parts[index + 1]
                    break
                if part.endswith(".py"):
                    name = os.path.basename(part)
                    break
        return f"{user}:{name}", name, "other"

    def sample(self, now: float, gpu_by_pid: dict[int, int]) -> None:
        self._container_names(now)
        span = max(now - self.prev_ts, 0.1)
        current: dict[int, int] = {}
        groups: dict[str, dict] = {}
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pid = int(entry)
            stat = _read(f"/proc/{pid}/stat")
            close = stat.rfind(")")
            if close < 0:
                continue
            fields = stat[close + 2:].split()
            if len(fields) < 20:
                continue
            ticks = int(fields[11]) + int(fields[12])
            current[pid] = ticks
            cores = (ticks - self.prev.get(pid, ticks)) / CLK / span
            gpu = gpu_by_pid.get(pid, 0)
            if cores < 0.02 and not gpu:
                continue
            start = fields[19]
            meta = self.meta.get(pid)
            if meta is None or meta[0] != start:
                comm = stat[stat.find("(") + 1:close]
                meta = (start, *self._describe(pid, comm))
                self.meta[pid] = meta
            _, key, label, owner = meta
            group = groups.setdefault(key, {"key": key, "label": label, "owner": owner, "cores": 0.0,
                                            "procs": 0, "gpu_mb": 0, "allowed": set()})
            group["cores"] += cores
            group["procs"] += 1
            group["gpu_mb"] += gpu
            if cores >= 0.1 or gpu:
                for line in _read(f"/proc/{pid}/status").splitlines():
                    if line.startswith("Cpus_allowed_list:"):
                        group["allowed"].add(line.split(":", 1)[1].strip())
                        break
        self.prev, self.prev_ts = current, now
        self.meta = {pid: meta for pid, meta in self.meta.items() if pid in current}
        if self.first:                      # the first pass has no deltas yet
            self.first = False
            return
        reserved = set(RESERVED)
        rows = []
        rest = {"key": "rest", "label": "其余进程合计", "owner": "rest", "cores": 0.0, "procs": 0,
                "gpu_mb": 0, "allowed": "", "on_reserved": False}
        for group in groups.values():
            allowed = sorted(group["allowed"])
            cpus: set[int] = set()
            for text in allowed:
                cpus.update(parse_cpus(text))
            row = {"key": group["key"], "label": group["label"], "owner": group["owner"],
                   "cores": round(group["cores"], 2), "procs": group["procs"], "gpu_mb": group["gpu_mb"],
                   "allowed": " / ".join(allowed), "on_reserved": bool(cpus & reserved)}
            if row["cores"] >= LISTED_CORES or row["gpu_mb"] or row["owner"] == "ours":
                rows.append(row)
            else:
                rest["cores"] += row["cores"]
                rest["procs"] += row["procs"]
        rest["cores"] = round(rest["cores"], 2)
        rows.sort(key=lambda r: (-r["cores"], -r["gpu_mb"]))
        rows.append(rest)
        self._heavy_events(rows)
        with self.lock:
            self.groups = rows

    def _heavy_events(self, rows: list[dict]) -> None:
        seen = set()
        for row in rows:
            if row["owner"] != "other" or row["cores"] < HEAVY_CORES:
                continue
            key = row["key"]
            seen.add(key)
            self.heavy[key] = self.heavy.get(key, 0) + 1
            if self.heavy[key] == 2 and key not in self.reported:
                self.reported[key] = row["label"]
                where = "可以使用预留线程" if row["on_reserved"] else "不在预留线程上"
                event(f"别人的任务占用较多 CPU：{row['label']} 约 {row['cores']:.1f} 核，"
                      f"可用线程 {row['allowed'] or '未知'}（{where}）")
        for key in list(self.heavy):
            if key not in seen:
                self.heavy.pop(key)
        for key in list(self.reported):
            if key not in seen:
                event(f"别人的任务已结束或降到 {HEAVY_CORES:.0f} 核以下：{self.reported.pop(key)}")

    def get(self) -> list[dict]:
        with self.lock:
            return [dict(row) for row in self.groups]


class GpuReader:
    """GPU totals and per-process memory through nvidia-smi."""

    ROW = re.compile(r"^\|\s+\d+\s+\S+\s+\S+\s+(\d+)\s+\S+\s+.*?(\d+)MiB\s+\|\s*$")

    def __init__(self):
        self.info: dict = {"available": False, "reason": "尚未读取"}
        self.by_pid: dict[int, int] = {}
        self.series: deque = deque()               # [ts, util, mem_pct]
        self.lock = threading.Lock()

    def read_once(self) -> None:
        now = time.time()
        try:
            totals = subprocess.run(
                ["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw",
                 "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=8)
            table = subprocess.run(["nvidia-smi"], capture_output=True, text=True, timeout=8)
        except (OSError, subprocess.TimeoutExpired) as exc:
            with self.lock:
                self.info = {"available": False, "reason": f"nvidia-smi 读取失败：{exc}"}
            return
        line = (totals.stdout.strip().splitlines() or [""])[0]
        parts = [p.strip() for p in line.split(",")]
        if totals.returncode != 0 or len(parts) < 6:
            with self.lock:
                self.info = {"available": False, "reason": "nvidia-smi 没有返回 GPU 数据"}
            return

        def num(text):
            try:
                return float(text)
            except ValueError:
                return None

        info = {"available": True, "read_at": now, "name": parts[0], "util": num(parts[1]),
                "mem_used_mb": num(parts[2]), "mem_total_mb": num(parts[3]),
                "temp_c": num(parts[4]), "power_w": num(parts[5])}
        by_pid: dict[int, int] = {}
        for row in table.stdout.splitlines():
            match = self.ROW.match(row)
            if match:
                by_pid[int(match.group(1))] = by_pid.get(int(match.group(1)), 0) + int(match.group(2))
        mem_pct = (round(100.0 * info["mem_used_mb"] / info["mem_total_mb"], 1)
                   if info["mem_used_mb"] is not None and info["mem_total_mb"] else None)
        with self.lock:
            self.info, self.by_pid = info, by_pid
            self.series.append([now, info["util"], mem_pct])
            while self.series and now - self.series[0][0] > KEEP_S:
                self.series.popleft()

    def run(self) -> None:
        while True:
            try:
                self.read_once()
            except Exception as exc:
                with self.lock:
                    self.info = {"available": False, "reason": f"读取异常：{exc}"}
            time.sleep(GPU_EVERY_S)

    def get(self) -> tuple[dict, dict, list]:
        with self.lock:
            return dict(self.info), dict(self.by_pid), list(self.series)


def memory() -> dict:
    values = {}
    for line in _read("/proc/meminfo").splitlines():
        name, _, rest = line.partition(":")
        if name in ("MemTotal", "MemAvailable"):
            values[name] = int(rest.split()[0]) / 1048576.0
    total, avail = values.get("MemTotal"), values.get("MemAvailable")
    if total is None or avail is None:
        return {}
    return {"total_gb": round(total, 1), "avail_gb": round(avail, 1), "used_gb": round(total - avail, 1)}


def state_of(reserved_10s: float | None, total_10s: float | None) -> str:
    value = reserved_10s if reserved_10s is not None else total_10s
    if value is None:
        return "starting"
    if value >= FULL_MARK:
        return "full"
    if value >= BUSY_MARK:
        return "busy"
    return "ok"


def shown_groups(groups: list[dict], limit: int = 12) -> list[dict]:
    """Our own services always; then the heaviest others up to the limit; the remainder line last."""
    rest = [g for g in groups if g["owner"] == "rest"]
    ours = [g for g in groups if g["owner"] == "ours"]
    others = [g for g in groups if g["owner"] not in ("ours", "rest")]
    keep = others[:max(0, limit - len(ours) - len(rest))]
    picked = sorted(ours + keep, key=lambda g: (-g["cores"], -g["gpu_mb"]))
    return picked + rest


def _gpu_text(info: dict) -> str:
    if not info.get("available") or info.get("util") is None:
        return f"GPU 未读取（{info.get('reason')}）"
    used, total = (info.get("mem_used_mb") or 0) / 1024, (info.get("mem_total_mb") or 0) / 1024
    return f"GPU {info['util']:.0f}% 显存 {used:.1f}/{total:.1f} GB {info.get('temp_c') or 0:.0f}°C"


def main() -> None:
    cpu, procs, gpu = CpuSampler(), ProcessSampler(), GpuReader()
    threading.Thread(target=gpu.run, daemon=True).start()
    reserved_text = format_cpus(RESERVED)
    event(f"监测启动：{LAYOUT['cores']} 个物理核 / {LAYOUT['threads']} 个线程，"
          f"快线程 {format_cpus(LAYOUT['fast']) or '—'}，慢线程 {format_cpus(LAYOUT['slow']) or '—'}，"
          f"预留给 VLA 的线程 {reserved_text or '未设置'}")
    out = _log_root() / STATUS_NAME
    out.parent.mkdir(parents=True, exist_ok=True)
    last_proc = last_summary = 0.0
    reserved_busy = False
    while True:
        time.sleep(1.0)
        now = time.time()
        cpu.sample(now)
        gpu_info, gpu_by_pid, gpu_series = gpu.get()
        if now - last_proc >= PROC_EVERY_S:
            last_proc = now
            try:
                procs.sample(now, gpu_by_pid)
            except Exception as exc:
                event(f"进程采样异常：{exc}")
        groups = procs.get()
        try:
            load = [float(x) for x in _read("/proc/loadavg").split()[:3]]
        except ValueError:
            load = []
        mem = memory()
        total_10, reserved_10 = cpu.average(now, 10, 1), cpu.average(now, 10, 2)
        state = state_of(reserved_10 if RESERVED else None, total_10)
        others_on_reserved = [g for g in groups if g["owner"] == "other" and g["on_reserved"] and g["cores"] >= 1.0]
        if RESERVED and reserved_10 is not None:
            if reserved_10 >= BUSY_MARK and not reserved_busy:
                reserved_busy = True
                names = ("、".join(f"{g['label']} {g['cores']:.1f} 核" for g in others_on_reserved[:3])
                         or "未见别人的重任务")
                event(f"预留线程 {reserved_text} 变忙：10 秒平均 {reserved_10:.0f}%；可以使用这些线程的别人任务：{names}")
            elif reserved_10 < BUSY_MARK - 10 and reserved_busy:
                reserved_busy = False
                event(f"预留线程 {reserved_text} 恢复空闲：10 秒平均 {reserved_10:.0f}%")
        if now - last_summary >= SUMMARY_EVERY_S:
            last_summary = now
            top = "、".join(f"{g['label']} {g['cores']:.1f} 核" for g in groups[:4] if g["owner"] != "rest")
            SUMMARY.write(f"CPU 忙 {total_10}%（预留线程 {reserved_text}：{reserved_10}%，"
                          f"其余快线程 {cpu.average(now, 10, 3)}%，慢线程 {cpu.average(now, 10, 4)}%）| "
                          f"负载 {load[0] if load else '—'} | 内存 {mem.get('used_gb')}/{mem.get('total_gb')} GB | "
                          f"{_gpu_text(gpu_info)} | 占用最高：{top or '—'}", now)
        with _EVENT_LOCK:
            events = list(_RECENT_EVENTS)[-8:]
        gpu_values = [row[1] for row in gpu_series if row[1] is not None]
        status = {
            "updated": now, "state": state,
            "busy_mark": BUSY_MARK, "full_mark": FULL_MARK,
            "layout": {"threads": LAYOUT["threads"], "cores": LAYOUT["cores"],
                       "fast": format_cpus(LAYOUT["fast"]), "slow": format_cpus(LAYOUT["slow"]),
                       "fast_list": LAYOUT["fast"], "slow_list": LAYOUT["slow"],
                       "reserved": reserved_text, "reserved_list": RESERVED},
            "cpu": {"total": total_10, "reserved": reserved_10, "fast_other": cpu.average(now, 10, 3),
                    "slow": cpu.average(now, 10, 4), "per_cpu": cpu.per_cpu, "load": load},
            "window": {"cpu_avg": cpu.average(now, KEEP_S, 1), "cpu_max": cpu.peak(now, KEEP_S, 1),
                       "reserved_avg": cpu.average(now, KEEP_S, 2), "reserved_max": cpu.peak(now, KEEP_S, 2),
                       "gpu_avg": round(sum(gpu_values) / len(gpu_values), 1) if gpu_values else None,
                       "gpu_max": max(gpu_values) if gpu_values else None},
            "mem": mem, "gpu": gpu_info,
            "groups": shown_groups(groups),
            "others_on_reserved": [{"label": g["label"], "cores": g["cores"]} for g in others_on_reserved],
            "series": [[round(row[0] - now, 1), row[1], row[2], row[4]] for row in cpu.series],
            "gpu_series": [[round(row[0] - now, 1), row[1], row[2]] for row in gpu_series],
            "events": [[round(t, 3), text] for t, text in events],
            "log_dir": _display_path(EVENTS.path().parent),
        }
        tmp = out.with_suffix(".tmp")
        tmp.write_text(json.dumps(status, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, out)


def read_status() -> dict:
    """Panel helper: the latest status, or why there is none."""
    path = _log_root() / STATUS_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"running": False, "error": "服务器资源监测服务未运行（connection-server-monitor）"}
    except Exception as exc:
        return {"running": False, "error": f"状态读取失败：{exc}"}
    age = time.time() - float(data.get("updated") or 0)
    data["running"] = age < 6
    data["age_s"] = round(age, 1)
    if not data["running"]:
        data["error"] = f"服务器资源监测已 {age:.0f} 秒未更新，服务可能已停止"
    return data


if __name__ == "__main__":
    main()
