"""Robot (NX) load and SONIC health monitor for the panel. Read-only.

One SSH stream to the NX carries:
* the newest SONIC session log, without the per-tick token spam. Every line is stamped on the NX,
  because the SONIC log itself has no timestamps. SONIC writes its log in roughly 4 KB batches,
  so a line's time is when its batch reached the file (usually within a few seconds);
* NX load, CPU busy %, available memory, hottest thermal zone and whether SONIC runs (every 5 s);
* the top CPU processes (every 15 s);
* motor temperatures from ``safety_telemetry_observer``, the same read-only observer the temperature voice
  bridge uses, every 2 s. Its ``motor_max`` is the hottest motor, which is the number the robot speaks.
  It costs about 10 % of one NX core, because it subscribes to the 500 Hz LowState;
* once a second, read-only counters that tell where a motor-state stall comes from: packets arriving on
  the robot's internal Ethernet (``eth10``) per 100 ms (a pause of the robot's low-level publisher shows
  as a dip), receive drops (NIC, UDP buffers, kernel backlog), and how long SONIC threads waited for a CPU.
  The 10 Hz part uses bash builtins only; the loop costs about 1 % of one NX core. The same lines are also
  appended on the NX to ``~/.cache/connection-robot-monitor/netrx-<date>.log`` (3 days kept), the only file
  this monitor writes on the robot, so that a Wi-Fi outage cannot lose the record of a stall;
* once a second, the Wi-Fi air interface and the camera stream: the dongle's own channel-busy and noise
  readings, the interface byte counters, and the kernel's TCP statistics of the camera server connection
  (unsent backlog, retransmits, round-trip time, time held back by the receiver window or the send buffer).
  Two short processes a second (``ss`` and ``awk``).

Files:
* ``logs/<date>/robot/``: ``sonic_<session>.log``, the timestamped SONIC log copy (lines from before
  the attach are marked ``replay``); ``load.log``, ``top.log``, ``motor.log``, ``netrx.log``, ``wifi.log``; ``events.log``;
  ``incidents/<time>_damping/``, a snapshot saved automatically when SONIC latches damping;
  ``temperature.log``: one line a minute (hottest casing and winding, battery reading, time since power-on)
  and one line at each power-on (rest time since the last reading before it, first readings after it);
* ``logs/robot_monitor/power_cycles.jsonl``: one record per robot power-on (NX boot): rest before it, first
  readings, hottest casing/winding with motor and time, last reading. ``temperature_state.json`` holds the
  current power-on until the next boot archives it;
* ``logs/robot_monitor/sessions.jsonl``: one summary per SONIC run (long-term history);
* ``logs/robot_monitor/status.json``: feeds the panel (``/api/robot``).

The pre-stand checklist and every mark are display only. Nothing here talks to SONIC or gates anything.
Run as ``python -m ops.robot_monitor`` (systemd user unit ``connection-robot-monitor``).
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
from datetime import datetime, timedelta
from pathlib import Path

from ops.link_monitor import (KNOWN_HOSTS, DailyFile, _display_path, _fmt, _log_root,
                              ensure_nx_master, nx_ssh)

SSH_CONTROL = os.environ.get("ROBOT_MONITOR_SSH_CONTROL", "/tmp/connection-robot-monitor-nx.sock")
STATUS_NAME = "robot_monitor/status.json"
SESSIONS_NAME = "robot_monitor/sessions.jsonl"
TEMP_STATE_NAME = "robot_monitor/temperature_state.json"
POWER_NAME = "robot_monitor/power_cycles.jsonl"
TEMP_EVERY_S = 60.0   # temperature.log: one line a minute
KEEP_S = 600
FREEZE_MS = 50.0      # SONIC CommandSafety max_state_age (display mark)
BIG_MS = 500.0        # display mark
LOWSTATE_EVENT_MS = 100.0
ANKLE_LIVE_S = 15.0   # a stuck-ankle line this recent means "stuck now" (SONIC flushes every few seconds)
INCIDENT_WINDOW_S = 180.0

# Runs on the NX (bash -s). Read-only towards the robot: tail, ps, /proc and /sys reads and the read-only
# telemetry observer. The one thing it writes is its own counter log under ~/.cache/connection-robot-monitor/.
NX_SCRIPT = r"""
# Every loop prints a heartbeat; when the SSH side goes away, the write raises SIGPIPE and the whole group exits.
trap 'trap - EXIT PIPE HUP TERM; kill 0' EXIT PIPE HUP TERM
L=/home/dev/sonic/gear_sonic_deploy/logs
stamp_lines() { local line; while IFS= read -r line; do printf 'L %s %s\n' "$EPOCHREALTIME" "$line"; done; }
# Once per connection: which NX boot this is and when it booted (power-on / rest record).
printf 'B %s %s %s\n' "$EPOCHREALTIME" "$(cat /proc/sys/kernel/random/boot_id)" "$(awk '/^btime/{print $2}' /proc/stat)"
sampler() {
  local pt=0 pi=0 busy t i u n s idle iow irq sirq st rest l1 l5 l15 avail tmax z v k sr
  while true; do
    read -r _ u n s idle iow irq sirq st rest < /proc/stat
    t=$((u+n+s+idle+iow+irq+sirq+st)); i=$((idle+iow)); busy=-1
    if [ "$pt" -gt 0 ] && [ $((t-pt)) -gt 0 ]; then busy=$(( 100*((t-pt)-(i-pi))/(t-pt) )); fi
    pt=$t; pi=$i
    read -r l1 l5 l15 rest < /proc/loadavg
    avail=0; while read -r k v rest; do if [ "$k" = MemAvailable: ]; then avail=$((v/1024)); break; fi; done < /proc/meminfo
    tmax=0; for z in /sys/class/thermal/thermal_zone*/temp; do read -r v < "$z" 2>/dev/null || continue; [ "$v" -gt "$tmax" ] 2>/dev/null && tmax=$v; done
    if pgrep -x g1_deploy_onnx_ >/dev/null 2>&1; then sr=1; else sr=0; fi
    printf 'S %s %s %s %s %s %s %s %s\n' "$EPOCHREALTIME" "$l1" "$l5" "$l15" "$busy" "$avail" "$((tmax/1000))" "$sr"
    sleep 5
  done
}
topper() {
  while true; do
    printf 'T %s %s\n' "$EPOCHREALTIME" "$(ps -eo pcpu=,comm=,args= --sort=-pcpu | head -10 | awk '{a=""; for(i=3;i<=NF&&i<=5;i++) a=a" "$i; printf "%s|%s|%s;", $1, $2, substr(a,2,160)}')"
    sleep 15
  done
}
# Once a second: where does a motor-state stall come from? Packets arriving on the robot's internal Ethernet
# per 100 ms (a pause of the low-level publisher shows as a dip), receive drops (NIC, UDP buffers, kernel
# backlog) and how long SONIC threads waited for a CPU (schedstat run delay). Read-only; the 10 Hz part uses
# bash builtins only (no forks). A DDS receive thread that waited 90 ms or more of a 100 ms slot counts as
# "waited the whole slot"; recv_run is the longest run of such slots.
netwatch() {
  local D=/sys/class/net/eth10/statistics sf r m pr pm r0 m0 i dr dm rmin rmax mmin mmax now prev dt gap ed x ur ui sd sq
  local a b c d e f rest k pid=0 opid=0 n=0 tdir tid w wd wt sw rw rc run=0 nh
  local -A W
  local -a RT=()
  # A second copy stays on the NX (about 8 MB a day, 3 days kept), so a Wi-Fi outage cannot lose the record.
  local nd=/home/dev/.cache/connection-robot-monitor line day
  mkdir -p "$nd" 2>/dev/null && find "$nd" -name 'netrx-*.log' -mtime +2 -delete 2>/dev/null
  exec {sf}<> <(:) || return 0
  read -r pr 2>/dev/null < $D/rx_packets || return 0
  read -r pm < $D/multicast
  while true; do
    r0=$pr; m0=$pm; rmin=999999; rmax=0; mmin=999999; mmax=0; gap=0; rw=0; rc=0; prev=${EPOCHREALTIME/./}
    for i in 1 2 3 4 5 6 7 8 9 10; do
      read -r -t 0.1 -u "$sf" _
      read -r r < $D/rx_packets; read -r m < $D/multicast
      now=${EPOCHREALTIME/./}; dt=$(( (now-prev)/1000 )); prev=$now
      [ "$dt" -gt "$gap" ] && gap=$dt
      dr=$((r-pr)); dm=$((m-pm)); pr=$r; pm=$m
      [ "$dr" -lt "$rmin" ] && rmin=$dr; [ "$dr" -gt "$rmax" ] && rmax=$dr
      [ "$dm" -lt "$mmin" ] && mmin=$dm; [ "$dm" -gt "$mmax" ] && mmax=$dm
      sw=0
      for tid in "${RT[@]}"; do
        read -r a b c 2>/dev/null < "/proc/$pid/task/$tid/schedstat" || continue
        w=$(( (b-${W[r$tid]:-$b})/1000000 )); W[r$tid]=$b
        [ "$w" -gt "$sw" ] && sw=$w
      done
      [ "$sw" -gt "$rw" ] && rw=$sw
      if [ "$sw" -ge 90 ]; then run=$((run+1)); [ "$run" -gt "$rc" ] && rc=$run; else run=0; fi
    done
    # rx_dropped also counts frames of protocols the NX has no handler for (harmless), so it is reported
    # separately; ed is what the NIC itself failed to take in.
    read -r nh < $D/rx_dropped; read -r ed < $D/rx_missed_errors; read -r x < $D/rx_fifo_errors; ed=$((ed+x))
    ur=0; ui=0; k=0
    while read -r a b c d e f rest; do
      [ "$a" = Udp: ] || continue
      k=$((k+1)); if [ "$k" = 2 ]; then ui=$d; ur=$f; fi
    done < /proc/net/snmp
    sd=0; sq=0
    while read -r a b c rest; do sd=$((sd+16#$b)); sq=$((sq+16#$c)); done < /proc/net/softnet_stat
    if [ $((n%5)) = 0 ]; then
      pid=$(pgrep -o -x g1_deploy_onnx_ 2>/dev/null); pid=${pid:-0}
      if [ "$pid" != "$opid" ]; then W=(); opid=$pid; fi
      RT=()
      if [ "$pid" != 0 ]; then
        for tdir in /proc/$pid/task/*; do
          read -r c 2>/dev/null < "$tdir/comm" || continue
          case "$c" in recv*) RT+=("${tdir##*/}");; esac
        done
      fi
    fi
    n=$((n+1)); wd=0; wt=-
    if [ "$pid" != 0 ] && [ -d "/proc/$pid/task" ]; then
      for tdir in /proc/$pid/task/*; do
        read -r a b c 2>/dev/null < "$tdir/schedstat" || continue
        tid=${tdir##*/}; w=$(( (b-${W[$tid]:-$b})/1000000 )); W[$tid]=$b
        if [ "$w" -gt "$wd" ]; then wd=$w; wt=$tid; fi
      done
      if [ "$wt" != - ]; then read -r wt 2>/dev/null < "/proc/$pid/task/$wt/comm" || wt=?; wt=${wt// /_}; fi
    fi
    printf -v line 'N %s %s %s %s %s %s %s %s %s %s %s %s %s %s %s %s %s %s %s' "$EPOCHREALTIME" "$((pr-r0))" "$((pm-m0))" \
      "$rmin" "$rmax" "$mmin" "$mmax" "$gap" "$ed" "$ur" "$ui" "$sd" "$sq" "$pid" "$wd" "$wt" "$rw" "$rc" "$nh"
    printf '%s\n' "$line"
    printf -v day '%(%Y%m%d)T' -1
    printf '%s\n' "$line" 2>/dev/null >> "$nd/netrx-$day.log"
  done
}
# Once a second: the robot's Wi-Fi air interface and the camera stream's TCP connection. Read-only.
# Channel busy % and noise % are the dongle's own readings (rtl8852bu clm_ratio / nhm_ratio); byte counters come
# from the interface; the camera numbers come from the kernel's TCP statistics for the camera server ports
# (5555 full size, 5565 wireless): unsent backlog, bytes sent and retransmitted, round-trip time as TCP measures
# it, and for how long the sender was held back by the receiver's window or by its own send buffer.
airwatch() {
  local W=/sys/class/net P=/proc/net/rtl8852bu ifc="" k v rest clm nhm rssi tx rx cam
  while true; do
    if [ -z "$ifc" ] || [ ! -d "$W/$ifc" ]; then ifc=""; for k in "$W"/wl*; do [ -d "$k" ] && ifc=${k##*/}; done; fi
    clm=-; nhm=-; rssi=-; tx=-; rx=-
    if [ -n "$ifc" ]; then
      { while IFS=': ' read -r k v rest; do case "$k" in clm_ratio) clm=$v;; nhm_ratio) nhm=$v;; esac; done < "$P/$ifc/env_info"; } 2>/dev/null
      { while IFS=': ' read -r k v rest; do [ "$k" = rssi ] && rssi=$v; done < "$P/$ifc/rx_signal"; } 2>/dev/null
      read -r tx 2>/dev/null < "$W/$ifc/statistics/tx_bytes" || tx=-
      read -r rx 2>/dev/null < "$W/$ifc/statistics/rx_bytes" || rx=-
    fi
    cam=$(ss -tin '( sport = :5555 or sport = :5565 )' 2>/dev/null | awk '
      /^ESTAB/ {c++; q+=$3}
      {for (i=1; i<=NF; i++) {
         if ($i ~ /^bytes_sent:/) {split($i, a, ":"); s+=a[2]}
         else if ($i ~ /^bytes_retrans:/) {split($i, a, ":"); r+=a[2]}
         else if ($i ~ /^rtt:/) {split($i, a, "[:/]"); if (a[2]+0 > t) t=a[2]+0}
         else if ($i ~ /^busy:/) {b+=substr($i, 6)+0}
         else if ($i ~ /^rwnd_limited:/) {w+=substr($i, 14)+0}
         else if ($i ~ /^sndbuf_limited:/) {u+=substr($i, 16)+0}
      }}
      END {printf "%d %d %.0f %.0f %.1f %.0f %.0f %.0f", c, q, s, r, t, b, w, u}')
    printf 'A %s %s %s %s %s %s %s %s\n' "$EPOCHREALTIME" "${ifc:--}" "$clm" "$nhm" "$rssi" "$tx" "$rx" "${cam:-0 0 0 0 0 0 0 0}"
    sleep 1
  done
}
sampler & topper & netwatch & airwatch &
# Motor temperatures: the same read-only observer the temperature voice bridge uses (bridge.py OBSERVER),
# printing every 2 s like the voice. Restarted if it exits; killed with the group when SSH drops.
OBS=/home/dev/sonic/current/gear_sonic_deploy/target/release/safety_telemetry_observer
( while true; do "$OBS" eth10 2 15 0 2>/dev/null | grep --line-buffered '^SAFETY_TELEMETRY ' | while IFS= read -r line; do printf 'M %s %s\n' "$EPOCHREALTIME" "$line"; done; sleep 5; done ) &
cur=""; first=1; tpid=""
while true; do
  d=$(ls -td "$L"/sonic_v1_1_* 2>/dev/null | head -1)
  if [ -n "$d" ] && [ "$d" != "$cur" ]; then
    if [ -n "$tpid" ]; then pkill -P "$tpid" 2>/dev/null; kill "$tpid" 2>/dev/null; fi
    f="$d/sonic_navigation_real.log"; w=0
    while [ ! -f "$f" ] && [ $w -lt 30 ]; do sleep 1; w=$((w+1)); done
    [ -f "$f" ] || f=$(ls -t "$d"/*.log 2>/dev/null | head -1)
    if [ -n "$f" ] && [ -f "$f" ]; then
      if [ "$first" = 1 ]; then kind=ATTACH; n=$(wc -l < "$f"); else kind=NEW; n=0; fi
      printf 'X %s %s %s %s %s %s\n' "$EPOCHREALTIME" "$kind" "$d" "$n" "$(readlink -f /home/dev/sonic/gear_sonic_deploy)" "$(stat -c %Y "$f")"
      if [ "$n" -gt 0 ]; then
        # Attaching mid-session: replay only the lines the monitor uses, with C tools (no per-line bash).
        grep -n -E 'AdaptiveTrackingError\]|ThermalRelief\]|Using planner backend|WriterScheduling|STALE_MEASURED_STATE|DAMPING_LATCHED|TrackingEffortTelemetry|OUT_OF_RANGE|LowState age|UnifiedSafety\] source=|Stall latch auto-recovery|BMS Monitor\] state=STALE|PersistentControl\] Remote STOP|CommandSafety\]' "$f" | head -n "$n" \
          | awk -v ts="$EPOCHREALTIME" -v n="$n" '{i=index($0, ":"); nr=substr($0, 1, i-1); if (nr+0 <= n) print "L " ts " " nr "\t" substr($0, i+1)}'
      fi
      ( tail -n +$((n+1)) -F "$f" 2>/dev/null | awk -v base="$n" '{print base+NR "\t" $0; fflush()}' | grep --line-buffered -v 'Received 64D token' | stamp_lines ) &
      tpid=$!
      cur=$d
    fi
  fi
  first=0
  printf 'H %s alive\n' "$EPOCHREALTIME" || exit 0
  sleep 2
done
"""

# Read-only, run once per incident through the same SSH master.
NX_INCIDENT = r"""
cd /home/dev/sonic/gear_sonic_deploy 2>/dev/null || exit 0
for f in $(ls -t run/navigation/safety_supervisor_*.log run/navigation/safety_supervisor_*.audit 2>/dev/null | head -4); do
  echo "== $f"; tail -n 30 "$f"; done
D=$(ls -td logs/sonic_v1_1_* 2>/dev/null | head -1)
[ -n "$D" ] && { echo "== $D/state/planner_events.jsonl"; tail -n 20 "$D/state/planner_events.jsonl" 2>/dev/null; }
echo "== uptime"; uptime
"""

RE_STALE = re.compile(r"REJECT_AND_HOLD reason=STALE_MEASURED_STATE .*?value=([\d.]+)")
RE_LOWSTATE = re.compile(r"LowState age: ([\d.]+)ms")
RE_DAMP = re.compile(r"DAMPING_LATCHED reason=(\S+)(?: motor=(\d+))?(?: value=(\S+))?(?: limit=(\S+))?")
RE_ATE = re.compile(r"^\[AdaptiveTrackingError\] .*?mode=(\S+) trigger_profile=(\S+)")
RE_ATE_STAND = re.compile(r"standing_adjustment=(\d+)")
RE_ATE_RUN = re.compile(r"motor=(\d+) applied=(\d) reason=(\S+) raw_q=(\S+) candidate_q=(\S+) measured_q=(\S+)"
                        r".*? effort=(\S+) winding_c=(\S+) left_pair_winding_c=(\S+).*? correction_rad=(\S+)")
RE_THERMAL_LIMITS = re.compile(r"casing=(\d+) winding=(\d+)")
RE_PLANNER = re.compile(r"Using planner backend: (\S+)")
RE_WRITER = re.compile(r"\[WriterScheduling\] thread=command_writer (\S+) policy=(\d+) priority=(\d+)")
RE_EFFORT = re.compile(r"\[TrackingEffortTelemetry\] (\w+) action=\S+ motor=(\d+) target_q=(\S+) measured_q=(\S+) "
                       r"position_error=(\S+).*?measured_effort=(\S+)")
RE_OOR = re.compile(r"OUT_OF_RANGE .*?motor=(\d+) .*?raw_q=(\S+) .*?total_events=(\d+)")
RE_THERMAL_PHASE = re.compile(r"^\[ThermalRelief\] phase=(\S+) episode=\S+ reason=(\S*)")
RE_SAFETY = re.compile(r"\[CommandSafety\] (\S+) reason=(\S+)")
RE_NR = re.compile(r" #(\d+) ")
RE_KV = re.compile(r"(\w+)=(\S+)")
RE_DEG = re.compile(r"^(-?\d+)C$")

MOTOR_CN = ["左髋前后", "左髋侧摆", "左髋旋转", "左膝", "左踝俯仰", "左踝侧摆",
            "右髋前后", "右髋侧摆", "右髋旋转", "右膝", "右踝俯仰", "右踝侧摆",
            "腰旋转", "腰侧摆", "腰前后", "左肩前后", "左肩侧摆", "左肩旋转", "左肘", "左腕滚转", "左腕俯仰", "左腕旋转",
            "右肩前后", "右肩侧摆", "右肩旋转", "右肘", "右腕滚转", "右腕俯仰", "右腕旋转"]


def motor_name(i: int) -> str:
    return f"{i} 号{MOTOR_CN[i]}" if 0 <= i < len(MOTOR_CN) else f"{i} 号电机"


EVENTS = DailyFile("events.log", "robot")
LOAD = DailyFile("load.log", "robot")
TOP = DailyFile("top.log", "robot")
MOTOR = DailyFile("motor.log", "robot")
TEMPERATURE = DailyFile("temperature.log", "robot")
NETRX = DailyFile("netrx.log", "robot")
AIR = DailyFile("wifi.log", "robot")
AIR_KEYS = ("ifc", "clm", "nhm", "rssi", "tx", "rx", "conns", "sendq", "sent", "retrans", "rtt", "busy", "rwnd",
            "sndbuf")
NET_KEEP_S = 600.0
NET_LOOKBACK_S = 15.0  # SONIC writes its log in batches, so a stall line can arrive several seconds late
NET_DIP = 0.85         # event/display mark only: a 100 ms slot with under 85 % of the usual packets is a gap
NET_KEYS = ("rx", "mc", "rmin", "rmax", "mmin", "mmax", "gap", "eth_drop", "udp_rcvbuf", "udp_err",
            "softnet_drop", "softnet_squeeze", "pid", "wait", "wait_thread", "recv_wait", "recv_run", "eth_unhandled")
NET_DROP_KEYS = (("eth_drop", "网口"), ("udp_rcvbuf", "UDP 缓冲区满"), ("udp_err", "UDP 错误"),
                 ("softnet_drop", "内核队列"))


def status_path() -> Path:
    return _log_root() / STATUS_NAME


RE_MOTOR_LINE = re.compile(r"^(\S+ \S+) 电机最高 .*?外壳最高 (-?\d+)C（([^）]*)）\| 线圈最高 (-?\d+)C（([^）]*)）\| 电量 (\S+)")


def _clock(ts) -> str:
    return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M") if ts else "?"


def _span(seconds) -> str:
    if seconds is None:
        return "?"
    hours, minutes = divmod(int(seconds) // 60, 60)
    return f"{hours} 小时 {minutes} 分" if hours else f"{minutes} 分"


def _logged_readings(start: float, end: float) -> list:
    """Readings from motor.log between start and end (the monitor may start after the robot did)."""
    rows, day = [], datetime.fromtimestamp(start).date()
    while day <= datetime.fromtimestamp(end).date():
        try:
            lines = MOTOR.path(day.strftime("%Y-%m-%d")).read_text(encoding="utf-8", errors="replace").splitlines()
        except FileNotFoundError:
            lines = []
        for line in lines:
            m = RE_MOTOR_LINE.match(line)
            if not m:
                continue
            try:
                at = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S.%f").timestamp()
            except ValueError:
                continue
            if start <= at < end:
                rows.append({"at": at, "casing": int(m.group(2)), "casing_motor": m.group(3),
                             "winding": int(m.group(4)), "winding_motor": m.group(5), "battery_raw": None,
                             "soc": m.group(6), "sonic": None})
        day += timedelta(days=1)
    return rows


def sessions_path() -> Path:
    return _log_root() / SESSIONS_NAME


def _num(text, default=None):
    try:
        return float(text)
    except (TypeError, ValueError):
        return default


def _deg(text):
    m = RE_DEG.match(text or "")
    return int(m.group(1)) if m else None


def _proc_name(comm: str, args: str) -> str:
    if comm.startswith("g1_deploy_onnx"):
        return "SONIC"
    if comm.startswith("python"):
        for token in args.split():
            if token.endswith(".py") or "/lib/" in token:
                return os.path.basename(token)
    return comm


class Session:
    def __init__(self, sid: str, directory: str, release: str, kind: str, attach_lines: int):
        self.sid, self.dir, self.kind = sid, directory, kind
        self.release = os.path.basename(os.path.dirname(release)) if release.endswith("gear_sonic_deploy") else release
        self.attach_lines = attach_lines
        try:
            self.started = datetime.strptime(sid, "%Y%m%d_%H%M%S").timestamp()
            day = datetime.strptime(sid[:8], "%Y%m%d").strftime("%Y-%m-%d")
        except ValueError:
            self.started, day = None, datetime.now().strftime("%Y-%m-%d")
        self.path = _log_root() / day / "robot" / f"sonic_{sid}.log"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.saved_nr = self._last_saved_nr()
        self.fh = open(self.path, "a", encoding="utf-8", buffering=1)
        self.info = {"ate_mode": None, "ate_profile": None, "standing_adjustment": None, "thermal": None,
                     "stall_auto_recovery": None,
                     "thermal_limits": None, "planner_backend": None, "writer": None}
        self.totals = {"stale": 0, "stale_max": 0.0, "lowstate_max": 0.0, "damping": 0, "damping_reasons": [],
                       "ankle_alarm": 0, "ankle_lines": 0, "ate_applied": 0, "oor_total": 0, "bms_stale": 0}
        self.last_ankle = None
        self.max_load = None          # since attach
        self.max_motor = None         # (deg, motor) since attach
        self.closed = False
        self.processed_nr = 0         # in-memory: lines already counted by this object (re-attach dedupe)
        self.file_mtime = None        # NX log mtime when attached (end-time fallback)

    def _last_saved_nr(self) -> int:
        try:
            with open(self.path, "rb") as fh:
                fh.seek(0, 2)
                fh.seek(max(0, fh.tell() - 8192))
                tail = fh.read().decode("utf-8", "replace").splitlines()
        except FileNotFoundError:
            return 0
        for line in reversed(tail):
            m = RE_NR.search(line)
            if m:
                return int(m.group(1))
        return 0


class RobotMonitor:
    def __init__(self):
        self.lock = threading.Lock()
        self.session: Session | None = None
        self.connected = False
        self.error = "尚未连接"
        self.last_line_at = 0.0
        self.load = deque()          # (t, l1, l5, l15, busy, avail_mb, tmax_c, sonic_running)
        self.top: list = []
        self.top_at = None
        self.stale = deque()         # (t, value_ms)
        self.lowstate = deque()      # (t, value_ms)
        self.damping = deque()       # (t, text)
        self.ankle = deque()         # (t, kind) SUSPECTED_STALL on motor 4
        self.ankle_any = deque()     # (t, kind) any stuck signal on motor 4 (telemetry or constrained load)
        self.ate = deque()           # (t, reason) left-ankle compensation applied
        self.motor_hist = deque()    # (t, motor_max_c, motor)
        self.net = deque()           # (t, row) once a second: internal-Ethernet packets, drops, SONIC thread waits
        self.net_prev = None
        self.net_dip_at = 0.0
        self.air = deque()           # (t, row) once a second: Wi-Fi air interface and camera stream
        self.air_prev = None
        self.events = deque(maxlen=30)
        self.sonic_running = None
        self.motor = None            # latest SAFETY_TELEMETRY
        self.last_ankle_live = None  # time of the latest live stuck signal on motor 4
        self.last_sonic_seen = None  # time of the latest sample with SONIC running
        self.last_stall = None       # (time, motor, error, effort) latest live stuck signal, any motor but 4
        self.protection = None       # dict while SONIC reports HOLD/EXISTING_PROTECTION (latched until SONIC restarts)
        self.hw_safe_return_at = None
        self.sessions = deque(maxlen=12)
        self.incidents = deque(maxlen=10)
        self._load_history()
        self.power = self._load_power()   # current power-on (NX boot) temperature record
        self.temp_written = 0.0
        self.temp_saved = 0.0

    def _load_history(self) -> None:
        try:
            lines = sessions_path().read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return
        rows = []
        for line in lines:
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
        rows.sort(key=lambda r: r.get("id", ""))
        for row in rows[-12:]:
            self.sessions.append(row)

    # ---------- events ----------
    def event(self, text: str, ts: float | None) -> None:
        if ts is None:
            return  # replayed lines: their time is unknown; the session file keeps them
        EVENTS.write(text, ts)
        with self.lock:
            self.events.append([ts, text])

    # ---------- stream ----------
    def run(self) -> None:
        while True:
            try:
                self._stream_once()
            except Exception as exc:  # keep monitoring; never crash the service
                self.error = f"监测异常：{exc}"
            self.connected = False
            time.sleep(10)

    def _stream_once(self) -> None:
        if not KNOWN_HOSTS.is_file():
            self.error = "缺少 G1_2 主机密钥固定文件"
            return
        common, auth, env, target = nx_ssh(SSH_CONTROL)
        problem = ensure_nx_master(common, auth, env, target, SSH_CONTROL)
        if problem:
            self.error = problem
            return
        with tempfile.TemporaryFile(mode="w+") as err:
            proc = subprocess.Popen(["ssh", *common, "-o", "BatchMode=yes", "-o", "ControlMaster=no", target,
                                     "timeout 86400 bash -s"],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err, text=True,
                                    bufsize=1, env=env, start_new_session=True, errors="replace")
            proc.stdin.write(NX_SCRIPT)
            proc.stdin.close()
            self.connected, self.error = True, None
            while True:
                line = proc.stdout.readline()
                if not line:
                    break
                self.last_line_at = time.time()
                try:
                    self._handle(line.rstrip("\n"))
                except Exception as exc:
                    self.error = f"解析异常：{exc}"
            proc.wait()
            err.seek(0)
            tail = [x for x in err.read().splitlines() if x.strip()]
            self.error = "连接断开：" + (tail[-1] if tail else f"退出码 {proc.returncode}")

    def _handle(self, line: str) -> None:
        parts = line.split(" ", 2)
        if len(parts) < 3:
            return
        kind, ts_text, rest = parts
        ts = _num(ts_text, time.time())
        if kind == "L":
            nr_text, _, text = rest.partition("\t")
            if nr_text.isdigit() and self.session:
                self._sonic_line(ts, int(nr_text), text)
        elif kind == "S":
            self._sample(ts, rest.split())
        elif kind == "T":
            self._top(ts, rest)
        elif kind == "X":
            self._attach(ts, rest.split())
        elif kind == "M":
            self._motor(ts, rest)
        elif kind == "N":
            self._netrx(ts, rest.split())
        elif kind == "A":
            self._air(ts, rest.split())
        elif kind == "B":
            self._boot(ts, rest.split())

    def _attach(self, ts: float, fields: list) -> None:
        if len(fields) < 3:
            return
        kind, directory, lines = fields[0], fields[1], int(fields[2]) if fields[2].isdigit() else 0
        release = fields[3] if len(fields) > 3 else ""
        file_mtime = _num(fields[4]) if len(fields) > 4 else None
        sid = os.path.basename(directory).replace("sonic_v1_1_", "")
        if self.session and self.session.sid == sid:
            # Same session after a reconnect: keep its totals; lines missed while disconnected replay once.
            self.session.attach_lines = max(lines, self.session.processed_nr)
            self.event(f"监测重新接入 SONIC 会话 {sid}（断线期间的 {max(0, lines - self.session.processed_nr)} 行按回放补记）", ts)
            return
        if self.session and self.session.sid != sid:
            self._close_session("新会话开始", self.last_sonic_seen or self.session.file_mtime or ts)
        with self.lock:
            if self.session:
                self.session.fh.close()
            self.session = Session(sid, directory, release, kind, lines)
            self.session.file_mtime = file_mtime
            for dq in (self.stale, self.lowstate, self.damping, self.ankle, self.ankle_any, self.ate):
                dq.clear()
            self.last_ankle_live = None
            self.last_stall = None
            self.protection = None
            self.hw_safe_return_at = None
        if kind == "NEW":
            self.event(f"SONIC 新会话 {sid} 开始（当前版本 {self.session.release}）", ts)
        else:
            self.event(f"监测接入 SONIC 会话 {sid}（已有 {lines} 行按回放保存，时间未知）", ts)

    def _sonic_line(self, ts: float, nr: int, text: str) -> None:
        s = self.session
        if nr <= s.processed_nr:
            return  # already counted by this session object (re-attach after a reconnect)
        s.processed_nr = nr
        replay = nr <= s.attach_lines
        t = None if replay else ts
        if nr > s.saved_nr:
            s.fh.write(f"{'replay' if replay else _fmt(ts)} #{nr} {text}\n")
            s.saved_nr = nr
        if "STALE_MEASURED_STATE" in text and "REJECT_AND_HOLD" in text:
            m = RE_STALE.search(text)
            v = _num(m.group(1), 0.0) if m else 0.0
            s.totals["stale"] += 1
            s.totals["stale_max"] = max(s.totals["stale_max"], v)
            if t is not None:
                with self.lock:
                    self.stale.append((t, v))
            self.event(f"电机状态过期 {v:.1f} ms，SONIC 冻结指令（超过 {FREEZE_MS:.0f} ms 线）", t)
            return
        m = RE_LOWSTATE.search(text)
        if m:
            v = _num(m.group(1), 0.0)
            s.totals["lowstate_max"] = max(s.totals["lowstate_max"], v)
            if t is not None:
                with self.lock:
                    self.lowstate.append((t, v))
            if v >= LOWSTATE_EVENT_MS:
                self.event(f"控制循环所用电机状态已 {v:.0f} ms 未更新", t)
                self._net_scene(t)
            return
        if "DAMPING_LATCHED" in text:
            m = RE_DAMP.search(text)
            desc = (f"{m.group(1)} 值 {m.group(3)}（上限 {m.group(4)}）" if m else text[:120])
            s.totals["damping"] += 1
            s.totals["damping_reasons"].append(m.group(1) if m else "?")
            if t is not None:
                with self.lock:
                    self.damping.append((t, desc))
            self.event(f"SONIC 锁阻尼：{desc}", t)
            self._net_scene(t)
            if t is not None:
                self._incident(t, desc)
            return
        if text.startswith("[AdaptiveTrackingError]"):
            if "capability=" in text:  # startup configuration line
                m, st = RE_ATE.search(text), RE_ATE_STAND.search(text)
                if m:
                    s.info.update(ate_mode=m.group(1), ate_profile=m.group(2),
                                  standing_adjustment=st.group(1) if st else None)
                    note = "注意：" if m.group(1) == "off" else ""
                    self.event(f"{note}左踝补偿 mode={m.group(1)} profile={m.group(2)} "
                               f"站立修正={s.info['standing_adjustment']}", t)
                return
            m = RE_ATE_RUN.search(text)
            if m and m.group(1) == "4":
                applied, reason = m.group(2) == "1", m.group(3)
                raw_q, cand_q, meas_q, eff, corr = (_num(m.group(i), 0.0) for i in (4, 5, 6, 7, 10))
                s.last_ankle = {"state": "补偿介入" if applied else f"补偿未介入（{reason}）", "target_q": raw_q,
                                "measured_q": meas_q, "error": raw_q - meas_q, "effort": eff,
                                "winding": f"{m.group(8)}/{m.group(9)}", "at": t}
                if reason == "SUSPECTED_CONSTRAINED_LOAD":
                    s.totals["ankle_lines"] += 1
                    if t is not None:
                        self.last_ankle_live = t
                        with self.lock:
                            self.ankle_any.append((t, reason))
                if applied:
                    s.totals["ate_applied"] += 1
                    if t is not None:
                        with self.lock:
                            self.ate.append((t, reason))
                    self.event(f"左踝补偿介入（{reason}）：目标 {raw_q:.3f} → {cand_q:.3f}，实测 {meas_q:.3f}，"
                               f"差 {raw_q - meas_q:.2f} rad，修正 {corr:.3f} rad，"
                               f"俯仰/踝对温度 {m.group(8)}/{m.group(9)}°C", t)
            return
        if text.startswith("[ThermalRelief] ENABLED"):
            s.info["thermal"] = "已启用"
            m = RE_THERMAL_LIMITS.search(text)
            if m:
                s.info["thermal_limits"] = {"casing": int(m.group(1)), "winding": int(m.group(2))}
            self.event("热保护已启用（5592 握手）", t)
            return
        m = RE_THERMAL_PHASE.search(text)
        if m:
            phase, reason = m.group(1), m.group(2)
            if phase == "HOLD" and reason == "EXISTING_PROTECTION" and self.protection and self.protection.get("desc"):
                self.event("热保护通道显示 HOLD / EXISTING_PROTECTION：因为上面的安全保持已锁定（不是温度触发）", t)
            elif phase == "HOLD" and reason == "EXISTING_PROTECTION":
                hot = re.search(r" winding=(\d+) .*?winding_motor=(\d+)", text)
                self.protection = {"at": t, "winding": int(hot.group(1)) if hot else None,
                                   "motor": int(hot.group(2)) if hot else None,
                                   "hardware": self.hw_safe_return_at is not None}
                cause = (f"，当时最热 {motor_name(self.protection['motor'])} 线圈 {self.protection['winding']}°C"
                         if hot else "")
                self.event(f"SONIC 保护锁定（HOLD / EXISTING_PROTECTION）{cause}：VLA 会拒绝执行，需支撑好机器人后重启 SONIC 才能解锁", t)
            else:
                if phase == "IDLE":
                    self.protection = None
                self.event(f"热保护 phase={phase} reason={reason or '-'}", t)
            return
        m = RE_PLANNER.search(text)
        if m:
            s.info["planner_backend"] = m.group(1)
            return
        m = RE_WRITER.search(text)
        if m:
            s.info["writer"] = f"FIFO {m.group(3)}" if m.group(2) == "1" else f"policy {m.group(2)} prio {m.group(3)}"
            return
        m = RE_EFFORT.search(text)
        if m:
            state, motor = m.group(1), int(m.group(2))
            tq, mq, perr, eff = (_num(m.group(i), 0.0) for i in (3, 4, 5, 6))
            if motor == 4:
                s.totals["ankle_lines"] += 1
                s.last_ankle = {"state": state, "target_q": tq, "measured_q": mq, "error": perr, "effort": eff,
                                "at": t}
                if t is not None:
                    self.last_ankle_live = t
                    with self.lock:
                        self.ankle_any.append((t, state))
            if motor != 4 and t is not None:
                self.last_stall = (t, motor, perr, eff)
            if state == "SUSPECTED_STALL":
                if motor == 4:
                    s.totals["ankle_alarm"] += 1
                    if t is not None:
                        with self.lock:
                            self.ankle.append((t, state))
                name = motor_name(motor)
                self.event(f"{name}疑似卡死：目标 {tq:.2f} 实测 {mq:.2f} 误差 {perr:.2f} rad 力矩 {eff:.1f} Nm", t)
            return
        m = RE_OOR.search(text)
        if m:
            s.totals["oor_total"] = max(s.totals["oor_total"], int(m.group(3)))
            return
        if "BMS Monitor] state=STALE" in text:
            s.totals["bms_stale"] += 1
            return
        if "[PersistentControl] Remote STOP converted" in text:
            self.event("SONIC 收到远端停止，进入本地安全保持", t)
            return
        if "Stall latch auto-recovery enabled" in text:
            s.info["stall_auto_recovery"] = "已启用"
            self.event("SONIC 卡死保护自动解锁：本版本已启用", t)
            return
        if "[UnifiedSafety] source=" in text and "action=AUTO_RECOVERED" in text:
            f = dict(RE_KV.findall(text))
            motor = int(_num(f.get("motor"), -1))
            self.protection = None
            self.event(f"SONIC 卡死保护已自动解锁：{motor_name(motor)} 线圈 {f.get('winding_c')}°C / 外壳 {f.get('casing_c')}°C，"
                       f"全身最高线圈 {f.get('max_winding_c')}°C；机器人保持安全站姿，下一个任务的 START 会接着执行", t)
            return
        if "[UnifiedSafety] source=" in text and "promoted=1" in text:
            f = dict(RE_KV.findall(text))
            src, motor = f.get("source", "?"), int(_num(f.get("motor"), -1))
            names = {"PERSISTENT_TRACKING_STALL": "电机持续卡死保护（卡死 ≥2 秒且线圈 ≥80°C 或外壳 ≥65°C）"}
            desc = (f"{names.get(src, src)}：{motor_name(motor)}，误差 {_num(f.get('position_error'), 0):.2f} rad，"
                    f"力矩 {_num(f.get('measured_effort'), 0):.0f} Nm，线圈 {f.get('winding_c')}°C，外壳 {f.get('casing_c')}°C")
            self.protection = {"at": t, "desc": desc, "motor": motor, "winding": f.get("winding_c")}
            self.event(f"SONIC 安全保持并锁定：{desc}；需支撑好机器人后重启 SONIC 才能解锁", t)
            return
        if "TRANSITION_CHECKS_ARMED source=HARDWARE_SAFE_RETURN" in text:
            self.hw_safe_return_at = t if t is not None else 0.0
            self.event("SONIC 硬件安全回位（电机温度 / 硬件保护触发，机器人回到安全站姿）", t)
            return
        m = RE_SAFETY.search(text)
        if m and m.group(1) not in ("GUARD_RECOVERED", "TRANSITION_CHECKS_ARMED", "TRANSITION_CHECKS_DISARMED",
                                    "SAFE_TOKEN_REACHED"):
            self.event(f"CommandSafety {m.group(1)} reason={m.group(2)}", t)

    def _sample(self, ts: float, f: list) -> None:
        if len(f) < 7:
            return
        l1, l5, l15 = (_num(x, 0.0) for x in f[:3])
        busy, avail, tmax, sr = int(_num(f[3], -1)), int(_num(f[4], 0)), int(_num(f[5], 0)), f[6] == "1"
        with self.lock:
            self.load.append((ts, l1, l5, l15, busy, avail, tmax, sr))
            while self.load and ts - self.load[0][0] > KEEP_S:
                self.load.popleft()
        LOAD.write(f"负载 {l1:.2f} {l5:.2f} {l15:.2f} | CPU 忙 {busy}% | 可用内存 {avail} MB | "
                   f"NX 芯片温度 {tmax}°C | SONIC {'运行中' if sr else '未运行'}", ts)
        s = self.session
        if s and sr and not s.closed:
            s.max_load = l1 if s.max_load is None else max(s.max_load, l1)
        if sr:
            self.last_sonic_seen = ts
        if self.sonic_running is None and not sr and s and not s.closed and s.kind == "ATTACH":
            # Monitor (re)started while SONIC was already gone: the session ended before we attached.
            self._close_session("SONIC 已退出（监测接入前）", s.file_mtime or ts)
        if self.sonic_running is not None and sr != self.sonic_running:
            self.event("SONIC 进程在运行" if sr else "SONIC 进程已退出", ts)
            if not sr:
                # After a disconnect (e.g. NX reboot) the exit itself was not seen; end at the last running sample.
                self._close_session("SONIC 进程退出", self.last_sonic_seen or ts)
        self.sonic_running = sr

    def _top(self, ts: float, rest: str) -> None:
        procs = []
        for item in rest.split(";"):
            bits = item.split("|", 2)
            if len(bits) == 3 and _num(bits[0]) is not None:
                procs.append([_num(bits[0]), _proc_name(bits[1], bits[2])])
        with self.lock:
            self.top, self.top_at = procs[:10], ts
        TOP.write(" | ".join(f"{name} {pcpu:.0f}%" for pcpu, name in procs[:10]), ts)

    def _motor(self, ts: float, rest: str) -> None:
        f = dict(RE_KV.findall(rest))
        keys = ("status", "motor_max", "motor", "field", "casing_max", "casing_motor", "winding_max",
                "winding_motor", "soc", "motor_faults")
        info = {k: f.get(k) for k in keys}
        info["at"] = ts
        deg = _deg(info["motor_max"])
        with self.lock:
            self.motor = info
            if deg is not None:
                self.motor_hist.append((ts, deg, info["motor"]))
            while self.motor_hist and ts - self.motor_hist[0][0] > KEEP_S:
                self.motor_hist.popleft()
        s = self.session
        if s and self.sonic_running and not s.closed and deg is not None:
            if s.max_motor is None or deg > s.max_motor[0]:
                s.max_motor = (deg, info["motor"])
        MOTOR.write(f"电机最高 {info['motor_max']}（{info['motor']}，{info['field']}）| "
                    f"外壳最高 {info['casing_max']}（{info['casing_motor']}）| "
                    f"线圈最高 {info['winding_max']}（{info['winding_motor']}）| 电量 {info['soc']} | "
                    f"电机故障 {info['motor_faults']} | status={info['status']}", ts)
        self._temperature(ts, f)

    # ---------- long-term temperature record: one per power-on, one line a minute ----------
    def _load_power(self) -> dict | None:
        try:
            return json.loads((_log_root() / TEMP_STATE_NAME).read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return None

    def _save_power(self) -> None:
        path = _log_root() / TEMP_STATE_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.power, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)

    def _boot(self, ts: float, f: list) -> None:
        if len(f) < 2:
            return
        boot_id, boot = f[0], _num(f[1])
        old = self.power
        if old and old.get("boot_id") == boot_id:
            return  # same power-on; the monitor only reconnected
        if old and old.get("first"):
            with (_log_root() / POWER_NAME).open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(old, ensure_ascii=False) + "\n")
            last, pc, pw = old.get("last") or {}, old.get("peak_casing") or {}, old.get("peak_winding") or {}
            self.event(f"上次开机（{_clock(old.get('boot'))}）的温度记录已归档：最后读数 {_clock(last.get('at'))}，"
                       f"外壳最高 {pc.get('c')}°C（{pc.get('motor')}，{_clock(pc.get('at'))}），"
                       f"线圈最高 {pw.get('c')}°C（{pw.get('motor')}，{_clock(pw.get('at'))}）", ts)
        start = boot or ts
        rows = _logged_readings(start - 3 * 86400, ts)
        before = [r for r in rows if r["at"] < start]
        prev_last = (old or {}).get("last") if old and old.get("first") else (before[-1] if before else None)
        self.power = {"boot_id": boot_id, "boot": boot, "prev_last": prev_last, "rest_s": None,
                      "first": None, "last": None, "peak_casing": None, "peak_winding": None}
        for r in rows:
            if r["at"] >= start:
                self._track(r)
        self._save_power()

    def _track(self, r: dict) -> None:
        p = self.power
        p["last"] = r
        if p["first"] is None:
            p["first"] = r
            prev = p.get("prev_last")
            if prev and p.get("boot"):
                p["rest_s"] = max(0.0, p["boot"] - prev["at"])
            rest = (f"距上次最后读到温度（{_clock(prev['at'])}，当时外壳最高 {prev['casing']}°C、线圈最高 "
                    f"{prev['winding']}°C）静置约 {_span(p['rest_s'])}" if p["rest_s"] is not None else "上次关机时间未知")
            battery = f"，电池温度读数 {r['battery_raw']:.0f}" if r.get("battery_raw") is not None else ""
            line = (f"开机（NX {_clock(p.get('boot'))} 启动）：{rest}；开机后第一次读数 外壳最高 {r['casing']}°C"
                    f"（{r['casing_motor']}），线圈最高 {r['winding']}°C（{r['winding_motor']}）{battery}，电量 {r['soc']}")
            TEMPERATURE.write(line, r["at"])
            self.event(line, r["at"])
        for key, field, motor in (("peak_casing", "casing", "casing_motor"), ("peak_winding", "winding", "winding_motor")):
            if p[key] is None or r[field] > p[key]["c"]:
                p[key] = {"c": r[field], "motor": r[motor], "at": r["at"]}

    def _temperature(self, ts: float, f: dict) -> None:
        casing, winding = _deg(f.get("casing_max")), _deg(f.get("winding_max"))
        if self.power is None or casing is None or winding is None:
            return
        r = {"at": ts, "casing": casing, "casing_motor": f.get("casing_motor"), "winding": winding,
             "winding_motor": f.get("winding_motor"), "battery_raw": _num(f.get("bms_temp_max_raw")),
             "soc": f.get("soc"), "sonic": bool(self.sonic_running)}
        self._track(r)
        p = self.power
        if ts - self.temp_written >= TEMP_EVERY_S:
            self.temp_written = ts
            up = _span(ts - p["boot"]) if p.get("boot") else "?"
            battery = f"{r['battery_raw']:.0f}" if r["battery_raw"] is not None else "?"
            pc, pw = p["peak_casing"], p["peak_winding"]
            TEMPERATURE.write(f"外壳最高 {casing}°C（{r['casing_motor']}）| 线圈最高 {winding}°C（{r['winding_motor']}）| "
                              f"电池温度读数 {battery} | 电量 {r['soc']} | 开机 {up} | SONIC {'运行' if r['sonic'] else '未运行'} | "
                              f"本次开机最高 外壳 {pc['c']}°C（{pc['motor']}，{_clock(pc['at'])}）"
                              f"线圈 {pw['c']}°C（{pw['motor']}，{_clock(pw['at'])}）", ts)
        if ts - self.temp_saved >= TEMP_EVERY_S:
            self.temp_saved = ts
            self._save_power()

    # ---------- internal network and scheduling counters ----------
    def _netrx(self, ts: float, f: list) -> None:
        if len(f) < len(NET_KEYS):
            return
        row = {k: (f[i] if k == "wait_thread" else int(_num(f[i], 0))) for i, k in enumerate(NET_KEYS)}
        prev, self.net_prev = self.net_prev, row
        grown = [(name, row[k] - prev[k]) for k, name in NET_DROP_KEYS if row[k] > prev[k]] if prev else []
        row["drop_inc"] = int(bool(grown))
        hist = [r for t, r in self.net if 0 < ts - t <= 60]
        usual_r = usual_m = None
        if len(hist) >= 30:
            usual_r = sorted(r["rmin"] for r in hist)[len(hist) // 2]
            usual_m = sorted(r["mmin"] for r in hist)[len(hist) // 2]
        row["dip"] = int(usual_r is not None and (row["rmin"] < NET_DIP * usual_r or row["mmin"] < NET_DIP * usual_m))
        with self.lock:
            self.net.append((ts, row))
            while self.net and ts - self.net[0][0] > NET_KEEP_S:
                self.net.popleft()
        NETRX.write(f"收包 {row['rx']}/秒（广播类 {row['mc']}）| 每 0.1 秒收包 {row['rmin']}~{row['rmax']}，"
                    f"广播类 {row['mmin']}~{row['mmax']} | 采样间隔最长 {row['gap']} ms | 丢弃累计：网口 {row['eth_drop']}，"
                    f"UDP 缓冲区满 {row['udp_rcvbuf']}，UDP 错误 {row['udp_err']}，内核队列 {row['softnet_drop']}（另有无处理程序的帧 {row['eth_unhandled']}，无害）| "
                    f"SONIC 线程等 CPU：全部线程最长 {row['wait']} ms/秒（{row['wait_thread']}），"
                    f"收包线程单格最长 {row['recv_wait']} ms，连续整格 {row['recv_run']}", ts)
        if grown:
            self.event("NX 收包有丢弃：" + "，".join(f"{name} +{n}" for name, n in grown), ts)
        if row["dip"] and ts - self.net_dip_at >= 10:
            self.net_dip_at = ts
            self.event(f"内部网收包出现缺口：某 0.1 秒只收到 {row['rmin']} 包（平时最少约 {usual_r}），"
                       f"其中广播类 {row['mmin']}（平时约 {usual_m}）", ts)

    def _net_scene(self, ts: float | None) -> None:
        """Write what the counters showed just before a motor-state stall or a damping latch."""
        if ts is None:
            return
        with self.lock:
            rows = [r for t, r in self.net if ts - NET_LOOKBACK_S <= t <= ts + 1]
            usual = sorted(r["mc"] for t, r in self.net if t < ts - NET_LOOKBACK_S)
        if not rows:
            return
        drops = sum(max(0, rows[-1][k] - rows[0][k]) for k, _ in NET_DROP_KEYS)
        worst = max(rows, key=lambda r: r["wait"])
        normal = f"平时约 {usual[len(usual) // 2] // 10}" if usual else "平时值未知"
        self.event(f"断流现场（此前 {NET_LOOKBACK_S:.0f} 秒）：内部网每 0.1 秒广播类收包最少 {min(r['mmin'] for r in rows)}（{normal}），"
                   f"全部收包最少 {min(r['rmin'] for r in rows)}；NX 丢弃 +{drops}；"
                   f"SONIC 线程等 CPU 最长 {worst['wait']} ms/秒（{worst['wait_thread']}），"
                   f"收包线程单格最长 {max(r['recv_wait'] for r in rows)} ms、连续整格 {max(r['recv_run'] for r in rows)}；"
                   f"监测采样间隔最长 {max(r['gap'] for r in rows)} ms", ts)

    def _net_window(self, now: float) -> dict | None:
        """Last 10 minutes of the counters for the panel. Called with the lock held."""
        rows = [r for t, r in self.net if now - t <= NET_KEEP_S]
        if not rows:
            return None
        worst = max(rows, key=lambda r: r["wait"])
        return {"rmin": min(r["rmin"] for r in rows), "mmin": min(r["mmin"] for r in rows),
                "drops": sum(max(0, rows[-1][k] - rows[0][k]) for k, _ in NET_DROP_KEYS),
                "dips": sum(r.get("dip", 0) for r in rows), "gap": max(r["gap"] for r in rows),
                "wait": worst["wait"], "wait_thread": worst["wait_thread"],
                "recv_wait": max(r["recv_wait"] for r in rows), "recv_run": max(r["recv_run"] for r in rows)}

    def _net_chip(self, now: float) -> list | None:
        """Checklist line. Called with the lock held."""
        rows = [r for t, r in self.net if now - t <= 60]
        if not rows or now - self.net[-1][0] > 10:
            return None
        last = rows[-1]
        drops = sum(max(0, last[k] - rows[0][k]) for k, _ in NET_DROP_KEYS)
        text = (f"每秒收 {last['rx']} 包；最近 1 分钟每 0.1 秒最少 {min(r['rmin'] for r in rows)} 包，NX 丢弃 {drops}，"
                f"监测采样间隔最长 {max(r['gap'] for r in rows)} ms")
        if last["pid"]:
            text += f"，SONIC 线程等 CPU 最长 {max(r['wait'] for r in rows)} ms/秒"
        return ["warn" if drops else "info", "内部网", text]

    # ---------- Wi-Fi air interface and camera stream ----------
    def _air(self, ts: float, f: list) -> None:
        if len(f) < len(AIR_KEYS):
            return
        raw = {k: (f[i] if k == "ifc" else _num(f[i])) for i, k in enumerate(AIR_KEYS)}
        prev, self.air_prev = self.air_prev, (ts, raw)
        conns = int(raw["conns"] or 0)
        row = {"ifc": raw["ifc"], "clm": raw["clm"], "nhm": raw["nhm"], "rssi": raw["rssi"], "conns": conns,
               "backlog_kb": round((raw["sendq"] or 0) / 1024, 1), "rtt_ms": raw["rtt"] if conns else None,
               "up_mbps": None, "down_mbps": None, "cam_mbps": None, "retrans_kb": None, "rwnd_ms": None,
               "sndbuf_ms": None}
        if prev and 0 < ts - prev[0] <= 5:
            dt, old = ts - prev[0], prev[1]

            def grown(key):  # counters start again from zero after a reconnect or a reboot
                a, b = old[key], raw[key]
                return None if a is None or b is None or b < a else b - a

            def rate(key):
                d = grown(key)
                return None if d is None else round(d * 8 / dt / 1e6, 2)

            row["up_mbps"], row["down_mbps"] = rate("tx"), rate("rx")
            if conns and old["conns"] == raw["conns"]:
                row["cam_mbps"] = rate("sent")
                d = grown("retrans")
                row["retrans_kb"] = None if d is None else round(d / 1024, 1)
                row["rwnd_ms"], row["sndbuf_ms"] = grown("rwnd"), grown("sndbuf")
        with self.lock:
            self.air.append((ts, row))
            while self.air and ts - self.air[0][0] > KEEP_S:
                self.air.popleft()

        def txt(v, digits=1):
            return "—" if v is None else f"{v:.{digits}f}"

        AIR.write(f"信道占用 {txt(row['clm'], 0)}% | 噪声 {txt(row['nhm'], 0)}% | 信号 {txt(row['rssi'], 0)} dBm | "
                  f"上行 {txt(row['up_mbps'])} 下行 {txt(row['down_mbps'])} Mbit/s | 相机连接 {conns} 个，"
                  f"发送 {txt(row['cam_mbps'])} Mbit/s，积压 {txt(row['backlog_kb'], 0)} KB，重传 {txt(row['retrans_kb'])} KB，"
                  f"TCP 往返 {txt(row['rtt_ms'])} ms，这一秒被接收窗口限制 {txt(row['rwnd_ms'], 0)} ms、"
                  f"被发送缓冲限制 {txt(row['sndbuf_ms'], 0)} ms", ts)

    def _air_window(self, now: float) -> dict | None:
        """Last 10 minutes of the Wi-Fi and camera stream samples for the panel. Called with the lock held."""
        rows = [r for t, r in self.air if now - t <= KEEP_S]
        if not rows:
            return None

        def vals(key):
            return [r[key] for r in rows if r[key] is not None]

        def avg(key):
            v = vals(key)
            return round(sum(v) / len(v), 1) if v else None

        def top(key):
            v = vals(key)
            return round(max(v), 1) if v else None

        def total(key):
            v = vals(key)
            return round(sum(v), 1) if v else None

        return {"seconds": len(rows), "clm_avg": avg("clm"), "clm_max": top("clm"), "nhm_avg": avg("nhm"),
                "up_avg": avg("up_mbps"), "cam_avg": avg("cam_mbps"), "backlog_avg": avg("backlog_kb"),
                "backlog_max": top("backlog_kb"), "retrans_kb": total("retrans_kb"), "rtt_max": top("rtt_ms"),
                "rwnd_ms": total("rwnd_ms"), "sndbuf_ms": total("sndbuf_ms")}

    # ---------- session summaries ----------
    def _close_session(self, reason: str, ts: float) -> None:
        s = self.session
        if not s or s.closed:
            return
        s.closed = True
        if any(r.get("id") == s.sid for r in self.sessions):
            return  # already summarized (e.g. before this monitor process restarted)
        tot = s.totals
        summary = {
            "id": s.sid, "release": s.release, "started": s.started, "ended": ts,
            "duration_min": round((ts - s.started) / 60, 1) if s.started else None, "end_reason": reason,
            "partial": s.kind == "ATTACH", "source": "live",
            "ate_mode": s.info["ate_mode"], "thermal": s.info["thermal"], "planner": s.info["planner_backend"],
            "stale": tot["stale"], "stale_max": round(tot["stale_max"], 1), "lowstate_max": round(tot["lowstate_max"], 1),
            "damping": tot["damping"], "damping_reasons": tot["damping_reasons"],
            "ankle_alarm": tot["ankle_alarm"], "ankle_lines": tot["ankle_lines"], "ate_applied": tot["ate_applied"],
            "oor_total": tot["oor_total"], "bms_stale": tot["bms_stale"],
            "motor_max": s.max_motor[0] if s.max_motor else None, "motor_max_name": s.max_motor[1] if s.max_motor else None,
            "load_max": round(s.max_load, 2) if s.max_load is not None else None,
        }
        path = sessions_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(summary, ensure_ascii=False) + "\n")
        with self.lock:
            self.sessions.append(summary)
        motor = (f"{summary['motor_max']}°C（{summary['motor_max_name']}）" if summary["motor_max"] is not None
                 else "—（监测接入后未见 SONIC 运行）")
        load = summary["load_max"] if summary["load_max"] is not None else "—"
        self.event(f"SONIC 会话 {s.sid} 结束（{reason}）：{summary['duration_min']} 分钟，冻结 {tot['stale']} 次"
                   f"（最大 {summary['stale_max']} ms），循环最大延迟 {summary['lowstate_max']} ms，"
                   f"锁阻尼次数 {tot['damping']}，左踝卡住 {tot['ankle_lines']} 行，补偿介入 {tot['ate_applied']} 次，"
                   f"电机最高 {motor}，NX 负载最高 {load}", ts)

    # ---------- incidents ----------
    def _incident(self, ts: float, desc: str) -> None:
        stamp = datetime.fromtimestamp(ts)
        folder = _log_root() / stamp.strftime("%Y-%m-%d") / "robot" / "incidents" / (stamp.strftime("%H%M%S") + "_damping")
        try:
            folder.mkdir(parents=True, exist_ok=True)
            snapshot = self.status(window=INCIDENT_WINDOW_S)
            snapshot["incident"] = {"at": ts, "at_text": _fmt(ts), "desc": desc,
                                    "note": "SONIC 日志按批写入，事件时间可能比实际晚几秒"}
            try:
                from ops.link_monitor import status_path as link_status_path
                snapshot["link"] = json.loads(link_status_path().read_text(encoding="utf-8"))
            except Exception as exc:
                snapshot["link"] = {"error": str(exc)}
            (folder / "summary.json").write_text(json.dumps(snapshot, ensure_ascii=False, indent=1), encoding="utf-8")
            s = self.session
            if s:
                with open(s.path, encoding="utf-8", errors="replace") as fh:
                    tail = deque(fh, maxlen=600)
                (folder / "sonic_tail.log").write_text("".join(tail), encoding="utf-8")
            with self.lock:
                net_rows = list(self.net)
            if net_rows:
                (folder / "netrx_before.jsonl").write_text(
                    "".join(json.dumps({"at": _fmt(t), **r}, ensure_ascii=False) + "\n" for t, r in net_rows),
                    encoding="utf-8")
        except Exception as exc:
            self.event(f"事故现场保存失败：{exc}", ts)
            return
        with self.lock:
            self.incidents.append({"at": ts, "desc": desc, "dir": _display_path(folder)})
        self.event(f"已保存事故现场：{_display_path(folder)}", ts)
        threading.Thread(target=self._incident_fetch, args=(folder,), daemon=True).start()

    def _incident_fetch(self, folder: Path) -> None:
        time.sleep(5)  # let the NX safety supervisor write its records
        try:
            common, auth, env, target = nx_ssh(SSH_CONTROL)
            out = subprocess.run(["ssh", *common, "-o", "BatchMode=yes", "-o", "ControlMaster=no", target, "bash -s"],
                                 input=NX_INCIDENT, capture_output=True, text=True, timeout=20, env=env,
                                 start_new_session=True)
            (folder / "nx_safety_records.txt").write_text(out.stdout + out.stderr, encoding="utf-8")
        except Exception as exc:
            (folder / "nx_safety_records.txt").write_text(f"读取失败：{exc}\n", encoding="utf-8")

    # ---------- status ----------
    def _window(self, now: float, seconds: float | None) -> dict:
        s = self.session
        if seconds is None:
            tot = s.totals if s else {}
            return {"stale": tot.get("stale", 0), "stale_max": round(tot.get("stale_max", 0.0), 1),
                    "lowstate_max": round(tot.get("lowstate_max", 0.0), 1), "damping": tot.get("damping", 0),
                    "ankle_alarm": tot.get("ankle_alarm", 0), "ankle_lines": tot.get("ankle_lines", 0),
                    "ate_applied": tot.get("ate_applied", 0)}
        stale = [v for t, v in self.stale if now - t <= seconds]
        low = [v for t, v in self.lowstate if now - t <= seconds]
        return {"stale": len(stale), "stale_max": round(max(stale), 1) if stale else 0.0,
                "lowstate_max": round(max(low), 1) if low else 0.0,
                "damping": sum(1 for t, _ in self.damping if now - t <= seconds),
                "ankle_alarm": sum(1 for t, _ in self.ankle if now - t <= seconds),
                "ankle_lines": sum(1 for t, _ in self.ankle_any if now - t <= seconds),
                "ate_applied": sum(1 for t, _ in self.ate if now - t <= seconds)}

    def _checklist(self, now: float, latest, s: Session | None, w60: dict) -> list:
        """Pre-stand hints. Display only; nothing reads these to decide anything."""
        items = []
        net = self._net_chip(now)
        if latest and not latest[7]:
            return [["info", "SONIC", "未运行"]] + ([net] if net else [])
        pr = self.protection
        if pr:
            when = _fmt(pr["at"])[11:19] if pr.get("at") else "接入监测前"
            cause = pr.get("desc") or (f"当时最热 {motor_name(pr['motor'])} 线圈 {pr['winding']}°C" if pr.get("motor") is not None else "原因未记录")
            items.append(["bad", "保护锁", f"SONIC 已锁定（{when}，{cause}）：VLA 动作会被拒绝；支撑好机器人后重启 SONIC 才能解锁"])
        live = self.last_ankle_live
        if live is not None and now - live <= ANKLE_LIVE_S:
            items.append(["bad", "左踝", f"卡住中（{now - live:.0f} 秒前仍有卡住告警），建议先不要放下站立"])
        elif s and (s.totals["ankle_lines"] or live):
            if live is None:
                ago = "接入监测前"
            elif now - live < 120:
                ago = f"{now - live:.0f} 秒前"
            else:
                ago = f"{(now - live) / 60:.0f} 分钟前"
            items.append(["warn", "左踝", f"现在没有卡住告警（上次 {ago}）"])
        else:
            items.append(["ok", "左踝", "本次没有卡住告警"])
        st = self.last_stall
        if st and now - st[0] <= ANKLE_LIVE_S:
            items.append(["bad", "其他电机", f"{motor_name(st[1])}卡住中（{now - st[0]:.0f} 秒前，误差 {st[2]:.2f} rad，"
                                         f"力矩 {st[3]:.0f} Nm，温度会快速上升）"])
        elif st:
            items.append(["warn", "其他电机", f"现在没有卡住（上次 {motor_name(st[1])}，{now - st[0]:.0f} 秒前）"])
        else:
            items.append(["ok", "其他电机", "本次没有卡住告警"])
        if latest:
            l1, l5 = latest[1], latest[2]
            rising = l1 - l5 >= 1.5
            items.append(["warn" if rising else "ok", "NX 负载",
                          f"{l1:.1f}，{'还在上升（导航可能仍在启动），建议稳定后再站' if rising else '已平稳'}"])
        if s:
            ate = s.info["ate_mode"]
            items.append(["ok" if ate == "active" else "warn", "左踝补偿", ate or "未见启动行"])
            items.append(["ok" if s.info["thermal"] else "warn", "热保护", s.info["thermal"] or "未见启用"])
        if self.motor:
            limits = s.info["thermal_limits"] if s else None
            ref = f"（SONIC 热保护线：外壳 {limits['casing']}°C / 线圈 {limits['winding']}°C）" if limits else ""
            items.append(["info", "电机最高", f"{self.motor.get('motor_max')}，{self.motor.get('motor')}{ref}"])
        items.append(["warn" if w60["stale"] else "ok", "冻结", f"最近 1 分钟 {w60['stale']} 次"])
        if net:
            items.append(net)
        return items

    def status(self, window: float | None = None) -> dict:
        now = time.time()
        span = window or KEEP_S
        with self.lock:
            for dq in (self.stale, self.lowstate, self.damping, self.ankle, self.ankle_any, self.ate):
                while dq and now - dq[0][0] > KEEP_S:
                    dq.popleft()
            s = self.session
            latest = self.load[-1] if self.load else None
            connected = self.connected and now - self.last_line_at < 20
            w60, w600, wses = self._window(now, 60), self._window(now, 600), self._window(now, None)
            if not connected:
                state = "disconnected"
            elif latest and not latest[7]:
                state = "sonic_down"
            elif self.protection:
                state = "latched"
            elif w600["damping"]:
                state = "damping"
            elif w60["stale_max"] >= 200 or w60["lowstate_max"] >= 200:
                state = "bad"
            elif w60["stale"]:
                state = "freezing"
            else:
                state = "ok"
            return {
                "updated": now, "connected": connected, "error": self.error, "state": state,
                "freeze_ms": FREEZE_MS, "big_ms": BIG_MS,
                "session": None if not s else {
                    "id": s.sid, "release": s.release, "started": s.started, "kind": s.kind,
                    "file": _display_path(s.path), **s.info, "oor_total": s.totals["oor_total"],
                    "bms_stale": s.totals["bms_stale"], "last_ankle": s.last_ankle},
                "load": None if not latest else {
                    "at": latest[0], "l1": latest[1], "l5": latest[2], "l15": latest[3], "busy": latest[4],
                    "avail_mb": latest[5], "tmax_c": latest[6], "sonic_running": latest[7]},
                "checklist": self._checklist(now, latest, s, w60),
                "load_series": [[round(t - now, 1), l1] for t, l1, *_ in self.load if now - t <= span],
                "lowstate_series": [[round(t - now, 1), round(v, 1)] for t, v in self.lowstate if now - t <= span],
                "stale_series": [[round(t - now, 1), round(v, 1)] for t, v in self.stale if now - t <= span],
                "motor_series": [[round(t - now, 1), d] for t, d, _ in self.motor_hist if now - t <= span],
                "windows": {"60s": w60, "600s": w600, "session": wses},
                "top": self.top, "top_at": self.top_at, "motor": self.motor,
                "net": None if not self.net else {"at": self.net[-1][0], **self.net[-1][1]},
                "net_window": self._net_window(now),
                "net_series": [[round(t - now, 1), r["rmin"], r["mmin"], r.get("drop_inc", 0)]
                               for t, r in self.net if now - t <= span],
                "air": None if not self.air else {"at": self.air[-1][0], **self.air[-1][1]},
                "air_window": self._air_window(now),
                "air_series": [[round(t - now, 1), r["up_mbps"], r["backlog_kb"], r["clm"]]
                               for t, r in self.air if now - t <= span],
                "sessions": list(self.sessions)[-8:][::-1],
                "incidents": list(self.incidents)[-5:][::-1],
                "events": [[round(t, 3), text] for t, text in list(self.events)[-10:]],
                "log_dir": _display_path(EVENTS.path().parent),
            }


def main() -> None:
    monitor = RobotMonitor()
    threading.Thread(target=monitor.run, daemon=True).start()
    out = status_path()
    out.parent.mkdir(parents=True, exist_ok=True)
    while True:
        time.sleep(1.0)
        status = monitor.status()
        tmp = out.with_suffix(".tmp")
        tmp.write_text(json.dumps(status, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, out)


def read_status() -> dict:
    """Panel helper: the latest status, or why there is none."""
    path = status_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"running": False, "error": "真机监测服务未运行（connection-robot-monitor）"}
    except Exception as exc:
        return {"running": False, "error": f"状态读取失败：{exc}"}
    age = time.time() - float(data.get("updated") or 0)
    data["running"] = age < 5
    data["age_s"] = round(age, 1)
    if not data["running"]:
        data["error"] = f"真机监测已 {age:.0f} 秒未更新，服务可能已停止"
    return data


if __name__ == "__main__":
    main()
