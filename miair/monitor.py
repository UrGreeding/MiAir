"""运行监控：每分钟记一次内存、CPU、声音积压和播放状态，顺手从日志里收重启、被杀、卡顿这些事件。

网页「运行监控」读 /api/monitor 画图，不用再登服务器盯。
记录存在配置目录的 monitor.json，容器重启也不丢（正好要看的就是重启前后）。
"""

import asyncio
import json
import logging
import os
import re
import threading
import time
from typing import Callable

log = logging.getLogger("miair")

SAMPLE_SEC = 60.0
KEEP_SEC = 3 * 24 * 3600          # 留 3 天
MAX_EVENTS = 600
# 换歌、开始停止这类碎事件很多（一首歌好几条），超过上限时先扔这些，免得把三天内的退出、被杀挤掉
QUIET_KINDS = ("now", "meta", "play_start", "play_stop", "silence", "catchup")   # 「启动」不算碎事件：查意外退出要看
SAVE_EVERY_SEC = 300.0            # 5 分钟写一次盘
FILE_NAME = "monitor.json"

# 一条采样的各列
F_T, F_SP, F_ME, F_CG, F_PLAY, F_PID, F_CPU, F_HOST, F_LAG = range(9)
N_FIELDS = 9

# 日志原文 → 事件种类，从上往下认第一条对上的。只认这些写死的说法，改日志措辞时要一起改这里
# （test_event_rules_match_real_log_lines 盯着）
EVENT_RULES: list[tuple[str, re.Pattern]] = [
    ("mem_restart", re.compile(r"shairport 占了 \d+M 内存")),
    ("crash", re.compile(r"shairport-sync 退出")),
    ("stutter", re.compile(r"音箱卡了一下|音箱拉流跟不上|断档补了约")),
    ("silence", re.compile(r"shairport 在出静音")),
    ("catchup", re.compile(r"加快 1% 慢慢追")),
    ("play_start", re.compile(r"AirPlay 2: 开始播放")),
    ("now", re.compile(r"AirPlay 2: 在放 ")),
    ("meta", re.compile(r"AirPlay 2: 这次收到的元数据")),   # 记下来认 App 用（容器日志重启就没了）
    ("play_stop", re.compile(r"AirPlay 2: 停止播放")),
    ("mdns", re.compile(r"局域网里搜不到|还是搜不到|广播恢复不了")),
    ("nqptp", re.compile(r"nqptp 不在了|nqptp 拉不起来")),
    ("login_fail", re.compile(r"小米账号登录失败|^登录失败")),
    ("cloud_fail", re.compile(r"^(重新登录后 )?(play_url|pause|stop|set_volume|get_volume|get_status) (仍然)?失败"
                              r"|AirPlay 获取当前音量失败|AirPlay 音频在 .+ 播放失败")),
]
EVENT_LABELS = {
    "mem_restart": "内存大，自动重启 shairport",
    "crash": "shairport 意外退出",
    "oom": "容器内存满，被系统杀进程",
    "stutter": "卡顿 / 断声",
    "silence": "手机没送声音（多半是换歌）",
    "catchup": "积压多了，加快追延迟",
    "play_start": "开始播放",
    "play_stop": "停止播放",
    "now": "在放",
    "meta": "收到的元数据",
    "mdns": "手机搜不到，重新广播",
    "nqptp": "对时程序 nqptp 重新拉起",
    "cloud_fail": "小米云出错",
    "login_fail": "小米账号登录失败",
    "error": "出错",
    "start": "miair 启动",
}


def _status_mb(path: str) -> float | None:
    """/proc/<pid>/status 里内存里 + 交换区的（MB）"""
    kb, found = 0, False
    try:
        with open(path) as f:
            for line in f:
                if line.startswith(("VmRSS:", "VmSwap:")):
                    kb += int(line.split()[1])
                    found = True
    except (OSError, ValueError, IndexError):
        return None
    return round(kb / 1024, 1) if found else None


def shairport_mem(proc_root: str = "/proc") -> tuple[float | None, int | None]:
    """所有 shairport-sync 进程合计内存（MB）和最大那个的进程号；没有返回 (None, None)"""
    total, pid_max, mb_max = 0.0, None, -1.0
    try:
        pids = [d for d in os.listdir(proc_root) if d.isdigit()]
    except OSError:
        return None, None
    for pid in pids:
        try:
            with open(os.path.join(proc_root, pid, "comm")) as f:
                if f.read().strip() != "shairport-sync":
                    continue
        except OSError:
            continue
        mb = _status_mb(os.path.join(proc_root, pid, "status"))
        if mb is None:
            continue
        total += mb
        if mb > mb_max:
            mb_max, pid_max = mb, int(pid)
    if pid_max is None:
        return None, None
    return round(total, 1), pid_max


def _read(path: str) -> str | None:
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def cgroup_mem(cg_root: str = "/sys/fs/cgroup") -> tuple[float | None, float | None, int | None]:
    """容器（cgroup v2）现在用的内存、上限（MB），以及累计被系统杀进程的次数；读不了是 None"""
    cur = _read(os.path.join(cg_root, "memory.current"))
    mx = _read(os.path.join(cg_root, "memory.max"))
    ev = _read(os.path.join(cg_root, "memory.events"))
    used = round(int(cur) / 1048576, 1) if cur and cur.strip().isdigit() else None
    limit = round(int(mx) / 1048576, 1) if mx and mx.strip().isdigit() else None
    kills = None
    if ev:
        for line in ev.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] == "oom_kill" and parts[1].isdigit():
                kills = int(parts[1])
    return used, limit, kills


def cgroup_cpu_usec(cg_root: str = "/sys/fs/cgroup") -> int | None:
    """容器累计用了多少 CPU 时间（微秒）"""
    st = _read(os.path.join(cg_root, "cpu.stat"))
    if not st:
        return None
    for line in st.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "usage_usec" and parts[1].isdigit():
            return int(parts[1])
    return None


def host_cpu_ticks(proc_root: str = "/proc") -> tuple[int, int] | None:
    """整台机器的 CPU（/proc/stat 第一行，容器里看到的也是整台的）：(忙的, 总的) 累计时钟数"""
    st = _read(os.path.join(proc_root, "stat"))
    if not st or not st.startswith("cpu "):
        return None
    try:
        v = [int(x) for x in st.splitlines()[0].split()[1:]]
    except ValueError:
        return None
    idle = v[3] + (v[4] if len(v) > 4 else 0)       # idle + iowait
    total = sum(v[:8])                              # 不算 guest（已含在 user 里）
    return total - idle, total


# 会一刷一大片的出错（小米云坏了每 3 秒一条）：碎事件扔完了先扔这些，别把重启、崩溃挤掉
NOISY_KINDS = ("cloud_fail", "error", "stutter", "login_fail")


def _cap_events(events: list) -> list:
    """留最多 MAX_EVENTS 条：先扔最老的碎事件，再扔最老的刷屏出错，最后才扔老的重要事件"""
    extra = len(events) - MAX_EVENTS
    if extra <= 0:
        return events
    drop = set()
    for kinds in (QUIET_KINDS, NOISY_KINDS):
        for i, e in enumerate(events):
            if len(drop) >= extra:
                break
            if e[1] in kinds:
                drop.add(i)
    kept = [e for i, e in enumerate(events) if i not in drop]
    return kept[-MAX_EVENTS:]


class _EventHandler(logging.Handler):
    def __init__(self, mon: "Monitor"):
        super().__init__(level=logging.INFO)
        self.mon = mon

    def emit(self, record: logging.LogRecord):
        try:
            msg = record.getMessage()
        except Exception:
            return
        try:
            self.mon.on_log(record.levelno, msg, record.created)
        except Exception:
            pass   # 监控出问题不能影响记日志


class Monitor:
    def __init__(self, conf_dir: str, playing: Callable[[], bool] | None = None,
                 backlog: Callable[[], float | None] | None = None,
                 notify: Callable[[str, str, float], None] | None = None,
                 proc_root: str = "/proc", cg_root: str = "/sys/fs/cgroup",
                 ncpu: int | None = None, source: Callable[[], str] | None = None):
        self.path = os.path.join(conf_dir, FILE_NAME)
        self.playing = playing or (lambda: False)
        self.backlog = backlog or (lambda: None)
        self.notify = notify          # 重要的事推到手机（Bark），见 miair/notify.py
        self.source = source          # 正在放的是什么（「听歌 · 歌名」「看视频」），记在事件上
        self.proc_root = proc_root
        self.cg_root = cg_root
        self.ncpu = ncpu or os.cpu_count() or 1
        # 一条（见 F_*）：[时间, shairport MB, miair MB, 容器 MB, 在不在放 0 没 / 1 只有 DLNA / 2 AirPlay, shairport 进程号,
        #                  容器 CPU %, 整台 CPU %, 这一分钟积压最多几秒]；CPU 都按整台机器算（满是 100）
        self.samples: list[list] = []
        self.events: list[list] = []          # [时间, 种类, 原文]
        self.limit_mb: float | None = None
        self.started_at = time.time()
        self._played_since_sample = False
        self._last_kills: int | None = None
        self._last_cpu: tuple[float, int] | None = None      # (时间, 容器 usage_usec)
        self._last_host: tuple[int, int] | None = None       # (忙, 总)
        self._last_save = 0.0
        self._task: asyncio.Task | None = None
        self._handler: _EventHandler | None = None
        # 事件是日志处理在任意线程里加的，修剪 / 存盘 / 给网页时整个换列表：同一把锁，免得加的那条丢了
        self._lock = threading.RLock()
        self._save_lock = threading.Lock()     # 关机时和定时存盘不能同时写同一个临时文件
        self._load()

    # ---- 存取 ----

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            self.samples = [s for s in d.get("samples", []) if isinstance(s, list) and len(s) == N_FIELDS]
            self.events = [e for e in d.get("events", []) if isinstance(e, list) and len(e) in (3, 4)]
        except (OSError, ValueError):
            pass
        self._trim(time.time())

    def save(self):
        tmp = self.path + ".tmp"
        with self._lock:
            snap = {"samples": list(self.samples), "events": list(self.events)}
        with self._save_lock:
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(snap, f, ensure_ascii=False, separators=(",", ":"))
                os.replace(tmp, self.path)
                self._last_save = time.time()
            except OSError as e:
                log.debug(f"监控记录写不了: {e}")

    def _trim(self, now: float):
        cut = now - KEEP_SEC
        with self._lock:
            if self.samples and self.samples[0][0] < cut:
                self.samples = [s for s in self.samples if s[0] >= cut]
            if self.events and (self.events[0][0] < cut or len(self.events) > MAX_EVENTS):
                self.events = _cap_events([e for e in self.events if e[0] >= cut])

    # ---- 收集 ----

    def add_event(self, kind: str, text: str, t: float | None = None):
        t = t or time.time()
        src = ""
        if self.source:
            try:
                src = self.source() or ""
            except Exception:
                src = ""
        with self._lock:
            self.events.append([round(t, 1), kind, text[:200]] + ([src[:80]] if src else []))
            if len(self.events) > MAX_EVENTS:
                self.events = _cap_events(self.events)
        if self.notify:
            try:
                self.notify(kind, text, t)
            except Exception as e:
                log.debug(f"通知出错: {e!r}")

    def on_log(self, level: int, msg: str, t: float):
        for kind, pat in EVENT_RULES:
            if pat.search(msg):
                if kind == "play_start":
                    with self._lock:
                        self._played_since_sample = True
                self.add_event(kind, msg, t)
                return
        if level >= logging.ERROR:
            self.add_event("error", msg, t)

    def _cpu(self, now: float) -> tuple[float | None, float | None]:
        """距上次采样容器、整台机器的 CPU 占用（%，整台满是 100）；第一次没有可比的返回 None"""
        cpu = host = None
        u = cgroup_cpu_usec(self.cg_root)
        if u is not None:
            if self._last_cpu and now > self._last_cpu[0] and u >= self._last_cpu[1]:
                cpu = round((u - self._last_cpu[1]) / 1e6 / (now - self._last_cpu[0]) / self.ncpu * 100, 1)
            self._last_cpu = (now, u)
        h = host_cpu_ticks(self.proc_root)
        if h is not None:
            if self._last_host and h[1] > self._last_host[1]:
                host = round((h[0] - self._last_host[0]) / (h[1] - self._last_host[1]) * 100, 1)
            self._last_host = h
        return cpu, host

    def sample(self, now: float | None = None):
        now = now or time.time()
        sp_mb, sp_pid = shairport_mem(self.proc_root)
        me = _status_mb(os.path.join(self.proc_root, "self", "status"))
        cg, limit, kills = cgroup_mem(self.cg_root)
        if limit is not None:
            self.limit_mb = limit
        if kills is not None:
            if self._last_kills is not None and kills > self._last_kills:
                self.add_event("oom", f"容器内存满，被系统杀了 {kills - self._last_kills} 个进程", now)
            self._last_kills = kills
        # 在放：2＝AirPlay 2 在放，1＝只有 DLNA 在放，0＝没在放（shairport 涨速只算 2 的时段）
        try:
            p = self.playing()
            playing = p if p in (0, 1, 2) and not isinstance(p, bool) else (1 if p else 0)
        except Exception:
            playing = 0
        with self._lock:      # 读和清一起做：中间别的线程刚记的那次不能丢
            played, self._played_since_sample = self._played_since_sample, False
        if played:
            playing = 2
        cpu, host = self._cpu(now)
        try:
            lag = self.backlog()
        except Exception:
            lag = None
        with self._lock:
            self.samples.append([round(now, 1), sp_mb, me, cg, playing, sp_pid, cpu, host, lag])
        self._trim(now)

    # ---- 运行 ----

    async def start(self):
        if self._handler is None:
            self._handler = _EventHandler(self)
            logging.getLogger("miair").addHandler(self._handler)
        self.add_event("start", "miair 启动")
        # 开机时读一次当起点：被杀次数不把以前的算成这次的，CPU 第一分钟就有数
        _, _, self._last_kills = cgroup_mem(self.cg_root)
        self._cpu(time.time())
        self._task = asyncio.create_task(self._loop())

    async def _loop(self):
        while True:
            try:
                await asyncio.sleep(SAMPLE_SEC)
                self.sample()
                if time.time() - self._last_save >= SAVE_EVERY_SEC:
                    await asyncio.to_thread(self.save)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.debug(f"监控采样出错: {e!r}")

    async def stop(self):
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        if self._handler:
            logging.getLogger("miair").removeHandler(self._handler)
            self._handler = None
        self.save()

    # ---- 给网页 ----

    def report(self, hours: float, threshold_mb: float, brief: bool = False) -> dict:
        """brief：网页监控收着时只要摘要（计数、现在的值、统计），不带几千个点和事件列表"""
        now = time.time()
        since = now - hours * 3600
        with self._lock:
            samples = [s for s in self.samples if s[0] >= since]
            events = [e for e in self.events if e[0] >= since]
            last = self.samples[-1] if self.samples else None
        counts: dict[str, int] = {}
        for e in events:
            kind = e[1]
            counts[kind] = counts.get(kind, 0) + 1
        # shairport 播放时每小时涨多少：同一个进程、前后两点都在用 AirPlay 2 放的才算（DLNA 放时 shairport 不干活）
        grow, play_sec = 0.0, 0.0
        for a, b in zip(samples, samples[1:]):
            if (a[F_PLAY] == 2 and b[F_PLAY] == 2 and a[F_PID] and a[F_PID] == b[F_PID]
                    and a[F_SP] is not None and b[F_SP] is not None and b[0] - a[0] <= SAMPLE_SEC * 3):
                grow += b[F_SP] - a[F_SP]
                play_sec += b[0] - a[0]

        def stat(idx, only_playing=False):
            vals = [s[idx] for s in samples if s[idx] is not None and (s[F_PLAY] or not only_playing)]
            if not vals:
                return None
            return {"avg": round(sum(vals) / len(vals), 1), "max": round(max(vals), 2)}
        return {
            "brief": brief,
            "now": now,
            "hours": hours,
            "sample_sec": SAMPLE_SEC,
            "threshold_mb": threshold_mb,
            "limit_mb": self.limit_mb,
            "ncpu": self.ncpu,
            "started_at": self.started_at,
            "current": {"shairport_mb": last[F_SP], "miair_mb": last[F_ME], "container_mb": last[F_CG],
                        "cpu": last[F_CPU], "host_cpu": last[F_HOST], "backlog_s": last[F_LAG]} if last else None,
            "grow_mb_per_hour": round(grow / play_sec * 3600, 1) if play_sec >= 600 else None,
            "play_minutes": round(play_sec / 60),
            "cpu": stat(F_CPU),
            "host_cpu": stat(F_HOST),
            "backlog": stat(F_LAG, only_playing=True),
            "counts": counts,
            "labels": EVENT_LABELS,
            "samples": [] if brief else samples,
            "events": [] if brief else events,
        }
