"""AirPlay 2 接收：交给 shairport-sync（--with-airplay-2）

内置的 AirPlayServer 只会 AirPlay 1（实时模式）。iPhone 上看视频（B 站等）把声音投给音箱时，
要 AirPlay 2 的「缓冲模式」：手机提前把声音发过来，自己把画面往后推，声画才对得上。
自己实现 AirPlay 2 要做苹果的配对、加密、PTP 对时，这里直接用成熟的 shairport-sync：

    iPhone ──AirPlay 2──> shairport-sync ──PCM(stdout)──> AudioStreamServer ──WAV 直播流──> 小爱音箱
                               │
                               └──元数据(命名管道)──> 开始 / 结束 / 音量
（shairport-sync 5.x 的元数据只走管道，配置里的 UDP socket_address 不生效，实测过）

· 对时靠 nqptp（容器入口里启动，独占 UDP 319/320）。
· mDNS 广播走 avahi（容器入口里启动 dbus + avahi-daemon）。
· 音量：shairport 不动 PCM（ignore_volume_control），手机音量换算成音箱音量，
  避免软件音量把声音压小再由音箱放大带出底噪。
· 提前量（latency_offset，秒，负数 = 提前）：小爱音箱拉流自己会缓冲几秒，
  让 shairport 提前这么多出声，抵掉这段缓冲，口型才对得上；网页里可调。

对外接口和 AirPlayServer 一样（on_play_start / on_play_stop / on_volume_change / is_playing /
rtsp_port / start / stop），SpeakerAirPlay 不用关心底下是哪一种。
"""

from __future__ import annotations

import array
import asyncio
import io
import base64
import hashlib
import logging
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from typing import Callable

from miair.airplay.audio_stream import AudioStreamServer

log = logging.getLogger("miair")

SHAIRPORT_BIN = os.getenv("MIAIR_SHAIRPORT_BIN", "shairport-sync")

# 44100Hz / 2 声道 / 16 位；每次读 352 帧（AirPlay 一包的量，约 8ms）
SAMPLE_RATE = 44100
CHANNELS = 2
FRAME_BYTES = 4
# 一次从 shairport 读 32ms：原来 8ms 一读，读 / 判静音 / 进队列 / 唤醒发送一秒要 125 回，
# .10 上光这条路就占单核一成多；多 24ms 延迟相对整条 2 秒的链路可以忽略
READ_BYTES = 4 * 352 * FRAME_BYTES

# 这么久没有新 PCM 就当这一段放完了（手机暂停时 shairport 不再出数据）
IDLE_STOP_SEC = 30.0
# 收到 pend 先等一会儿再停：切歌时 shairport 同一毫秒发 pend + pbeg，
# 停了再开会让「停止」指令落在新的「播放」之后，把音箱停掉（.10 2026-12-23 19:00 的日志）
END_GRACE_SEC = 2.0
# 切走时先经小米云叫音箱停（约 1 秒），过这么久再关音频流；先关流的话音箱发现流断了，小爱会报“播放失败”
STREAM_CLOSE_AFTER_STOP = 1.0   # 音箱确认停了之后，再等这么久关音频流
STREAM_CLOSE_MAX = 20.0         # 一直没等到“音箱已停”（小米云超时等），最多等这么久也关

# 提前量能调多少：shairport 要求 提前量 + 自己的输出缓冲 < 发送端的流延迟。
# 实测 QQ 音乐走 AirPlay 2 的流延迟只有 2 秒；输出缓冲设 0.2 秒，再留点余量 → 最多提前 1.6 秒。
# 超了 shairport 会直接把提前量当 0（.10 上 -3 秒就是这样被忽略的）。
BACKEND_BUFFER_SEC = 0.2
# B 站这类视频 App 走缓冲模式，只比播放时间提前约 0.7 秒把声音发过来；提前量再往前，
# 每块到的时候都已经“过时”，被 shairport 整块扔掉，一点声音都没有（2026-12-23 实测 -1.6 全扔、-0.5 能放）。
# 正数是往后推，只会让声音更晚，也不让设。
MIN_OFFSET, MAX_OFFSET = -0.5, 0.0

# shairport 自己播放时内存只涨不落：.10 2026-12-27 实测约每分钟 1.5M，18:38 涨到 77M，
# 加上主程序把容器上限撑满，被系统杀掉，正在放的歌断了。
# 每 MEM_CHECK_SEC 秒看一次（内存里 + 交换区）：没在放、手机也没连着时超过 MEM_RESTART_MB 就重启它（几秒，不打断播放）
MEM_RESTART_MB = 80
MEM_CHECK_SEC = 30.0

# 有声 / 静音判断：每秒看一次峰值
SILENT_PEAK = 64
# 手机能不能搜到：启动后 MDNS_FIRST_CHECK_SEC 秒查一次局域网广播，之后每 MDNS_CHECK_EVERY_SEC 秒查一次。
# 2026-12-23 20:35 网页保存设置后自动重启，avahi 的广播一直停在「正在注册」，手机怎么都搜不到；
# 查不到就先重启 shairport，再不行连 avahi-daemon 一起重启
RESTART_BACKOFF_SEC = 2.0       # shairport 意外退出后等多久重启，连续出事按次数加倍（最多 30 秒）
RESTART_RESET_SEC = 60.0        # 重启后正常跑满这么久，次数清零
MDNS_FIRST_CHECK_SEC = 10.0
NQPTP_CONTROL_PORT = 9000      # nqptp 最后才绑本机的这个控制端口，绑好了才算准备好
NQPTP_READY_WAIT_SEC = 5.0      # 启动 shairport 前最多等 nqptp 这么久
NQPTP_CHECK_SEC = 60.0          # 多久看一次 nqptp 还在不在（没了就拉起来）
MDNS_RETRY_SEC = 10.0
MDNS_CHECK_EVERY_SEC = 300.0
MDNS_QUERY_TIMEOUT_MS = 3000

# shairport 详细日志（log_verbosity >= 2）一分钟两万多行；走 Python 日志 + docker 日志
# 会把 .10 的 CPU 吃满，shairport 写 stderr 被堵住，播放跟着卡（2026-12-23 22:43 实测）。
# 详细时原样写进单独的文件，超过上限清空重写。
DEBUG_LOG_PATH = os.getenv("MIAIR_SHAIRPORT_DEBUG_LOG", "/tmp/shairport-debug.log")
DEBUG_LOG_MAX_BYTES = 16 * 1024 * 1024   # 容器内存上限 128M，日志文件也占页缓存

# shairport 的「统计」：播放时每 8 秒一行（对时误差、丢包、来晚、补发请求……），量很小。
# 每行带时间存进单独的小文件（数据目录里，重启不丢），对着卡顿的时间看是网络还是对时的问题；
# 主日志只记不正常的那几行。12-29 19:37 那次断了 22 次音，详细日志关着，什么也判断不了。
STATS_LOG_PATH = os.getenv("MIAIR_SHAIRPORT_STATS_LOG", "/app/conf/shairport-stats.log")
STATS_LOG_MAX_BYTES = 2 * 1024 * 1024    # 满了改名成 .1 留一份旧的，再从头写
STATS_SYNC_WARN_MS = 20.0                # 对时误差超过这么多（毫秒）记进主日志
# 计数类的列（这次播放累计）：比上一行多了就记；名字 → 日志里的说法
_STATS_COUNTERS = {"Missing": "丢包", "Late": "来晚", "Too Late": "太晚被扔", "Resend Reqs": "补发请求"}
_STATS_HEADINGS = {
    "Av Sync Error (ms)", "Net Sync PPM", "All Sync PPM", "Av Sync Window (ms)", "Packets",
    "Missing", "Late", "Too Late", "Resend Reqs", "Min DAC Queue", "Min Buffers", "Max Buffers",
    "Min Buffer Size", "Nominal FPS", "Received FPS", "Output FPS (r)", "Output FPS (c)",
}
_STATS_VALUE_RE = re.compile(r"-?\d+(?:\.\d+)?k?|N/A")
_STATS_NO_FRAMES = "No frames received in the last sampling interval."
# 我们用 stdout 输出，shairport 拿不到声卡延迟，缓冲模式（QQ 音乐、B 站都是）按“无延迟”那套列：
# 日志级别 0 时一列都不打（每 8 秒一个空行，12-30 实测统计文件一行没有），级别 1 才有一列
# Min Buffer Size = 这 8 秒里手机送来、还没解码的音频最少剩多少字节，见底说明手机没及时送。
# 所以开统计时日志级别至少给 1；级别 1 时每行前面带 "文件:行号"（时间前缀关掉；启动时读到配置前的几十行还带时间），
# 调试内容（debug 1）一起写进统计文件、限量，主日志只收原来级别 0 就有的那几类。
STATS_MIN_BUFFER_WARN_BYTES = 16 * 1024  # 手机那边存的音频少于这么多（约半秒）记进主日志
_SPS_PREFIX_RE = re.compile(r'^\s*(?:-?\d+\.\d+\s+){0,2}"([^"\s]+):(\d+)" (.*)$')
_SPS_MAIN_LOG_RE = re.compile(
    r"^\*?(warning|fatal error): "
    r"|^Connection \d+: (AirPlay 2 (Buffered|Realtime) playback|Classic AirPlay|Playback stopped)"
    r"|^Can not set realtime")
STATS_EXTRA_PER_MIN = 200                # 调试内容每分钟最多写这么多行，防止哪天刷屏


def stats_enabled() -> bool:
    """默认打开；MIAIR_SHAIRPORT_STATS=0 / no / off / false 关掉"""
    v = os.environ.get("MIAIR_SHAIRPORT_STATS", "1").strip().lower()
    return v not in ("0", "no", "off", "false", "")


class StatsLog:
    """认 shairport 统计的输出。表头一行（各列用 | 隔开，每次开始播放重新打一次），
    之后每 8 秒一行数字（空格对齐，和表头列数一样）。
    feed() 认出是统计就返回 True（不再进主日志），不正常时另外记一条说人话的"""

    def __init__(self, path: str | None = None, max_bytes: int | None = None):
        self.path = path or STATS_LOG_PATH
        self.max_bytes = max_bytes or STATS_LOG_MAX_BYTES
        self.cols: list[str] | None = None
        self.prev: dict[str, float] = {}
        self._broken = False
        self._extra_min = 0.0
        self._extra_n = 0

    def _write(self, line: str):
        if self._broken:
            return
        row = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n".encode("utf-8")
        try:
            try:
                size = os.path.getsize(self.path)
            except OSError:
                size = 0
            if size + len(row) > self.max_bytes:
                os.replace(self.path, self.path + ".1")
            with open(self.path, "ab") as f:
                f.write(row[-self.max_bytes:])
        except OSError as e:
            self._broken = True       # 写不了只提示一次，不影响读 shairport 的输出
            log.warning(f"shairport 统计写不了 {self.path}: {e}")

    def extra(self, line: str):
        """不是统计的调试内容：写进同一个文件，方便对着统计看；每分钟限量"""
        now = time.monotonic()
        if now - self._extra_min >= 60:
            self._extra_min, self._extra_n = now, 0
        self._extra_n += 1
        if self._extra_n <= STATS_EXTRA_PER_MIN:
            self._write(line)
        elif self._extra_n == STATS_EXTRA_PER_MIN + 1:
            self._write(f"（这一分钟调试内容超过 {STATS_EXTRA_PER_MIN} 行，后面的不记了）")

    def feed(self, line: str) -> bool:
        text = line.strip()
        if text == _STATS_NO_FRAMES:
            self._write(text)
            log.info("shairport 统计: 这 8 秒一帧也没收到（手机那边没发过来）")
            return True
        parts = [p.strip() for p in text.split(" | ")]
        if parts and all(p in _STATS_HEADINGS for p in parts):
            self.cols, self.prev = parts, {}
            self._write(text)
            return True
        if not self.cols:
            return False
        vals = text.split()
        if len(vals) != len(self.cols) or not all(_STATS_VALUE_RE.fullmatch(v) for v in vals):
            return False
        self._write(text)
        row = {}
        for c, v in zip(self.cols, vals):
            try:
                row[c] = float(v[:-1]) * 1024 if v.endswith("k") else float(v)
            except ValueError:
                pass
        notes = []
        left = row.get("Min Buffer Size")
        if left is not None and 0 <= left < STATS_MIN_BUFFER_WARN_BYTES:
            notes.append(f"手机那边存的音频快见底（最少剩 {left / 1024:.1f}KB）")
        err = row.get("Av Sync Error (ms)")
        if err is not None and abs(err) >= STATS_SYNC_WARN_MS:
            notes.append(f"对时误差 {err:g}ms")
        for c, word in _STATS_COUNTERS.items():
            if c in row:
                d = row[c] - self.prev.get(c, 0)
                if d > 0:
                    notes.append(f"{word} +{d:g}")
        self.prev = row
        if notes:
            log.info(f"shairport 统计: {'，'.join(notes)}（这 8 秒）")
        return True


def shairport_available() -> bool:
    """镜像里带了 AirPlay 2 版 shairport-sync 才能用"""
    return shutil.which(SHAIRPORT_BIN) is not None


def proc_mem_mb(pid: int, proc_root: str = "/proc") -> float | None:
    """进程实际占的内存（MB）：内存里的 + 被挪到交换区的。
    只算内存里的不够：shairport 涨上去的那部分它自己不再用，系统会挪去交换区，
    .10 2026-12-27 21:42 内存里 36M + 交换区 35M，只看前者一直到不了重启线。
    进程没了或读不了返回 None"""
    kb, found = 0, False
    try:
        with open(os.path.join(proc_root, str(pid), "status")) as f:
            for line in f:
                if line.startswith(("VmRSS:", "VmSwap:")):
                    kb += int(line.split()[1])
                    found = True
    except (OSError, ValueError, IndexError):
        return None
    return kb / 1024 if found else None


def tcp_established_on(port: int, proc_root: str = "/proc") -> bool:
    """本机这个端口上有没有建立好的 TCP 连接（手机连着 shairport 的 RTSP）"""
    want = f"{port:04X}"
    for name in ("tcp", "tcp6"):
        try:
            with open(os.path.join(proc_root, "net", name)) as f:
                next(f, None)
                for line in f:
                    parts = line.split()
                    if len(parts) > 3 and parts[3] == "01" and parts[1].rsplit(":", 1)[-1] == want:
                        return True
        except OSError:
            continue
    return False


def nqptp_ready(proc_net: str = "/proc/net") -> bool:
    """nqptp 绑好本机控制端口（9000）才算准备好。容器刚起来时它还在初始化，这时候起 shairport
    会报 “NQPTP service ... does not seem to be initialised” 直接退出（.10 2026-12-28 16:14），
    被当成一次意外退出记进监控、发通知。"""
    want = f":{NQPTP_CONTROL_PORT:04X}"
    for name in ("udp", "udp6"):
        try:
            with open(os.path.join(proc_net, name)) as f:
                next(f, None)
                for line in f:
                    parts = line.split()
                    if len(parts) > 1 and parts[1].endswith(want):
                        return True
        except OSError:
            continue
    return False


def wait_nqptp_ready(timeout: float = NQPTP_READY_WAIT_SEC, proc_root: str = "/proc",
                     proc_net: str = "/proc/net", sleep=time.sleep) -> bool:
    """nqptp 在跑就等它准备好（最多 timeout 秒）；没在跑直接返回 False（只剩 AirPlay 1，不用等）。"""
    if not nqptp_running(proc_root):
        return False
    end = time.monotonic() + timeout
    while not nqptp_ready(proc_net):
        if time.monotonic() >= end:
            return False
        sleep(0.1)
    return True


def nqptp_running(proc_root: str = "/proc") -> bool:
    """看有没有 nqptp 进程。（nqptp 1.2.x 的共享内存按 shairport 实例命名，
    /dev/shm/nqptp-<名字>，要等 shairport 连上才有，不能拿它判断）"""
    try:
        pids = [d for d in os.listdir(proc_root) if d.isdigit()]
    except OSError:
        return False
    for pid in pids:
        try:
            with open(os.path.join(proc_root, pid, "comm")) as f:
                if f.read().strip() != "nqptp":
                    continue
        except OSError:
            continue
        # 崩了没被收走的僵尸（状态 Z）名字还在，不算在跑
        try:
            with open(os.path.join(proc_root, pid, "stat")) as f:
                if f.read().rsplit(")", 1)[-1].split()[:1] == ["Z"]:
                    continue
        except OSError:
            pass
        return True
    return False


def device_id_for(name: str) -> str:
    """和内置 AirPlayServer 一样按名字算一个固定的「MAC」，换实现时手机上看到的还是同一台"""
    h = hashlib.md5(name.encode()).hexdigest()[:12]
    return ":".join(h[i:i + 2].upper() for i in range(0, 12, 2))


def _conf_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def build_config(*, name: str, device_id: str, port: int, udp_port_base: int,
                 metadata_pipe: str, latency_offset: float, verbosity=0,
                 statistics: bool = False) -> str:
    """生成 shairport-sync 的配置文件内容（libconfig 格式）"""
    dev_hex = device_id.replace(":", "")
    lines = [
        "general = {",
        f"  name = {_conf_str(name)};",
        '  output_backend = "stdout";',
        '  mdns_backend = "avahi";',
        f"  port = {int(port)};",
        f"  udp_port_base = {int(udp_port_base)};",
        "  udp_port_range = 8;",
        f"  airplay_device_id = 0x{dev_hex}L;",
        '  ignore_volume_control = "yes";',
        '  interpolation = "basic";',
        f"  audio_backend_latency_offset_in_seconds = {clamp_offset(latency_offset):.3f};",
        f"  audio_backend_buffer_desired_length_in_seconds = {BACKEND_BUFFER_SEC};",
        "};",
        "stdout = {",
        f"  output_rate = {SAMPLE_RATE};",
        '  output_format = "S16_LE";',
        f"  output_channels = {CHANNELS};",
        "};",
        "metadata = {",
        '  enabled = "yes";',
        '  include_cover_art = "no";',
        f"  pipe_name = {_conf_str(metadata_pipe)};",
        "};",
        "diagnostics = {",
        f"  log_verbosity = {sps_log_level(verbosity, statistics)};",
    ] + ([
        '  statistics = "yes";',
        '  log_show_time_since_startup = "no";',
        '  log_show_time_since_last_message = "no";',
        '  log_show_file_and_line = "yes";',
    ] if statistics else []) + [
        "};",
    ]
    return "\n".join(lines) + "\n"


def sps_log_level(verbosity, statistics: bool) -> int:
    """真正写进配置的日志级别：开统计时至少 1（级别 0 缓冲模式的统计行是空的）"""
    v = _clamp_verbosity(verbosity)
    return max(v, 1) if statistics else v


def _clamp_verbosity(v) -> int:
    """shairport 的日志级别 0–3；2 能看到冲掉旧数据、暂停 / 继续、缺包补静音这些，排查切歌问题用"""
    try:
        return max(0, min(3, int(v)))
    except (TypeError, ValueError):
        return 0


_ITEM_RE = re.compile(
    rb"<item><type>([0-9a-fA-F]{8})</type><code>([0-9a-fA-F]{8})</code><length>(\d+)</length>"
    rb"(?:\s*<data encoding=\"base64\">\s*([A-Za-z0-9+/=\s]*?)\s*</data>)?\s*</item>",
    re.S)


def parse_pipe_items(buf: bytes) -> tuple[list[tuple[str, str, bytes]], bytes]:
    """管道里的元数据是一条条 XML：
        <item><type>73736e63</type><code>70626567</code><length>0</length></item>
        <item><type>..</type><code>..</code><length>21</length>
        <data encoding="base64">
        LTE1LjAwLC0xNS4wMCwtMzAuMDAsMC4wMA==</data></item>
    返回 (解析出的 (类型, 代码, 内容) 列表, 还没收完整的尾巴)"""
    items, end = [], 0
    for m in _ITEM_RE.finditer(buf):
        end = m.end()
        try:
            typ = bytes.fromhex(m.group(1).decode()).decode("ascii", "replace")
            code = bytes.fromhex(m.group(2).decode()).decode("ascii", "replace")
            data = base64.b64decode(re.sub(rb"\s", b"", m.group(4))) if m.group(4) else b""
        except Exception:
            continue
        items.append((typ, code, data))
    rest = buf[end:]
    # 尾巴里只留最后一个 <item> 起的部分，防止垃圾越积越多
    i = rest.rfind(b"<item>")
    if i >= 0:
        rest = rest[i:]
    else:
        # 「<item>」本身被切在两次读之间（尾巴是 b"<it" 这种）：留着，不然下一条开头就丢了
        k = rest.rfind(b"<")
        rest = rest[k:] if k >= 0 and b"<item>".startswith(rest[k:]) else b""
    return items, rest


class MetaPipeParser:
    """一块块喂元数据管道读到的内容，收到完整的 </item> 才解析。

    封面图之类的大条目会分几百次读进来。旧写法每读 4KB 就把攒下的整个用正则重扫一遍，
    2MB 的一条在 .10 上要两分钟以上，这期间一直拿着 GIL，收声音的线程抢不到时间，
    shairport 只好扔「晚到」的包（2026-12-24 QQ 音乐一会卡一会卡）。
    现在没见到 </item> 就只存着；一直不结束的超过 MAX_PENDING 就扔掉。"""
    MAX_PENDING = 8 * 1024 * 1024
    _END = b"</item>"

    def __init__(self):
        self._parts: list[bytes] = []
        self.pending_bytes = 0
        self._tail = b""     # 上一块的最后几个字节：结束标记可能被切在两次读之间

    def feed(self, chunk: bytes) -> list[tuple[str, str, bytes]]:
        if not chunk:
            return []
        probe = self._tail + chunk
        self._parts.append(chunk)
        self.pending_bytes += len(chunk)
        self._tail = probe[-(len(self._END) - 1):]
        if self._END not in probe:
            if self.pending_bytes > self.MAX_PENDING:
                log.warning(f"AirPlay 2: 元数据一条超过 {self.MAX_PENDING // 1024 // 1024}MB 还没结束，丢掉")
                self._parts, self.pending_bytes = [], 0
            return []
        items, rest = parse_pipe_items(b"".join(self._parts))
        self._parts = [rest] if rest else []
        self.pending_bytes = len(rest)
        self._tail = rest[-(len(self._END) - 1):]
        return items


def clamp_offset(v) -> float:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return 0.0
    return max(MIN_OFFSET, min(MAX_OFFSET, v))


def pcm_peak(chunk: bytes) -> int:
    """16 位 PCM 的（抽样）峰值，只用来判断有没有声音。

    .10 那种慢 ARM 上 Python 逐个采样要 0.24µs，整块算一遍 32ms 的数据就要 1ms 多。
    所以：全零（shairport 出的静音就是全零）在 C 里一步判断；否则用 C 层切片每 15 个
    采样取一个（奇数步长，左右声道都取得到）再求最大。
    """
    if not chunk.strip(b"\x00"):
        return 0
    a = array.array("h")
    a.frombytes(chunk[: len(chunk) - len(chunk) % 2])
    if not a:                      # 收尾读到 1 个字节：以前 max() 抛错，收声音的线程就死了
        return 0
    if len(a) > 64:
        a = a[::15]
    return max(max(a), -min(a))


def parse_volume(payload: bytes) -> float | None:
    """pvol 的内容是 "airplay音量,输出音量,最低,最高"，第一个是手机发来的 dB（-30~0，静音 -144）"""
    try:
        return float(payload.decode("ascii", "ignore").split(",")[0])
    except (ValueError, IndexError):
        return None


# 歌名隔多久以内又换、歌手那栏没变，算歌词模式在滚歌词（真换歌不会这么快）
LYRIC_GAP_SEC = 20.0
# QQ 音乐歌词模式时歌手那栏写成「歌名 — 歌手」
LYRIC_SEP = " — "


_VIDEO_TITLE_MARKS = set("【】[]？?！!，,、：:｜|")


def _album_is_video_title(album: str, title: str) -> bool:
    """B 站也发“专辑名”，但就是把视频标题再发一遍（.10 12-28 23:28：
    「自嗨锅破产、拉面说清店，网红速食怎么就活不长」专辑名一字不差）。
    音乐的单曲专辑名也常和歌名一样（「几乎」专辑「几乎」），所以只有一样、而且
    标题像视频标题（长、或带【】？，这类标点）才算视频"""
    if not album or album.strip() != (title or "").strip():
        return False
    t = album.strip()
    return len(t) >= 16 or any(c in _VIDEO_TITLE_MARKS for c in t)


class ShairportAirPlayServer:
    """一台音箱对应一个 shairport-sync 进程"""

    def __init__(self, hostname: str, device_name: str, *, port: int = 0,
                 latency_offset: float = 0.0, model: str = "", conf_dir: str = "/tmp",
                 id_seed: str = "", key: str = ""):
        self.hostname = hostname
        self.device_name = device_name
        # id_seed：同名的第二台音箱传“名字+did”，不然两台广播同一个设备号，手机当成一台
        self.device_id = device_id_for(id_seed or device_name)
        self.latency_offset = clamp_offset(latency_offset)
        self.model = model
        self._conf_dir = conf_dir
        self._want_port = port

        self.rtsp_port = 0
        stream_port = (port + 1) if port else 0
        self._stream_server = AudioStreamServer(hostname, stream_port, audio_format="wav")

        self.on_play_start: Callable | None = None
        self.on_play_stop: Callable | None = None
        self.on_volume_change: Callable[[float], None] | None = None
        self._last_volume_db: float = -15.0
        self.last_begin_at = 0.0      # 最近一次 pbeg（新开始或切歌）的时间，音量那边用

        self._loop: asyncio.AbstractEventLoop | None = None
        self._proc: subprocess.Popen | None = None
        # 管道、配置文件按端口分（端口按音箱分好了）：以前按名字算的设备号分，两台同名音箱
        # （都叫“小米AI音箱”）写同一个管道、同一份配置，元数据被两边的线程各读走一半
        # 没固定端口时按 key（音箱 did）分，再不行才按设备号
        self._file_key = (str(port) if port
                          else re.sub(r"[^0-9A-Za-z_-]", "", key) or self.device_id.replace(':', ''))
        self._meta_pipe = os.path.join(conf_dir, f"miair-sps-{self._file_key}.meta")
        self._threads: list[threading.Thread] = []
        self._running = False
        self._playing = False
        self._end_seq = 0          # 每结束一次加一；延后关流时用来判断期间有没有又开始/又结束
        self._last_pcm = 0.0
        self._meta_seen = False       # 收到过元数据后，开始 / 结束只听元数据的
        self._idle_stopped = False    # 上一次是因为太久没声音结束的：再有声音就重新开始
        self._pending_end: float | None = None   # 收到 pend 后到这个时间还没新的开始，才真的结束
        # 每秒统计一次有没有声音（诊断日志用）
        self._sec_start, self._sec_peak, self._sec_bytes = time.time(), 0, 0
        self._silent_since: float | None = None
        self.client_name = ""         # 发送端设备名（元数据 snam），网页状态里显示
        # 在放什么：iPhone 不告诉是哪个 App，只能看流类型（听歌是缓冲、看视频是实时）和歌名歌手
        self.stream_type = ""         # 元数据 styp：Buffered / Realtime
        self.now_title = ""           # core/minm
        self.now_artist = ""          # core/asar
        self.now_album = ""           # core/asal
        # 歌词模式：QQ 音乐开着歌词时每唱一句就把这句当“歌名”发一次（歌手那栏是“歌名 — 歌手”）。
        # 认出来以后算“听歌”（视频不会滚歌词），显示歌手那栏，歌词不一句句记
        self._lyric_mode = False
        self._title_changed_at = 0.0
        self._logged_artist = None
        self._codes_seen: dict[str, int] = {}   # 这次播放收到的元数据代号，结束时记一行（认 App 用）
        # 开始/结束会话、切歌判断都在这把锁里做完（含通知音箱）：
        # 以前看守线程清掉「等结束」和真正结束之间没锁，pbeg 落进空当里新歌会被停掉
        self._lock = threading.RLock()
        self._restart_count = 0
        self._spawned_at = 0.0
        # 重启 shairport 只能一处在做：看守线程、广播检查、停服务以前各管各的，
        # 会同时起两个进程（一个没人管、占着端口）
        self._proc_lock = threading.RLock()
        # 局域网广播检查（测试里换成假的）
        self.mdns_visible: Callable[[], bool | None] = self._query_mdns
        self.restart_avahi: Callable[[], bool] = _restart_avahi

    # ---- 对外接口（与 AirPlayServer 一致）----

    @property
    def is_playing(self) -> bool:
        return self._playing

    @property
    def stream_url(self) -> str:
        return self._stream_server.stream_url

    async def start(self):
        self._loop = asyncio.get_running_loop()
        await self._stream_server.start()

        # 管道自己先建好（shairport 只在没有时才建），读线程就能马上等着
        try:
            if os.path.exists(self._meta_pipe) and not _is_fifo(self._meta_pipe):
                os.unlink(self._meta_pipe)
            if not os.path.exists(self._meta_pipe):
                os.mkfifo(self._meta_pipe, 0o600)
        except OSError as e:
            log.warning(f"AirPlay 2: 建元数据管道失败（{e}），开始 / 结束 / 音量只能靠有没有声音判断")

        self.rtsp_port = self._want_port or _free_tcp_port()
        # 先等 nqptp 准备好再起 shairport，不然刚开机那一下 shairport 会因为 nqptp 还没好直接退出
        if nqptp_running() and not await asyncio.to_thread(wait_nqptp_ready):
            log.warning(f"AirPlay 2: nqptp {NQPTP_READY_WAIT_SEC:.0f} 秒还没准备好，先启动 shairport 试试")
        self._running = True
        # 起不来（写配置失败、内存不够）不抛出去：音频端口已经占了，抛出去就没人还了；
        # 看守线程会接着试
        self._spawn_safe()
        for target in (self._meta_loop, self._watch_loop, self._mdns_loop):
            t = threading.Thread(target=target, daemon=True)
            t.start()
            self._threads = [x for x in self._threads if x.is_alive()]
            self._threads.append(t)

        self._nqptp_expected = nqptp_running()     # 起来时在跑，之后没了才去拉（看守线程）
        if not self._nqptp_expected:
            log.warning("AirPlay 2: 没找到 nqptp 进程，iPhone 的 AirPlay 2 会连不上；只剩 AirPlay 1 能用")
        log.info(f"AirPlay 2 服务已启动 (shairport-sync): {self.device_name}")
        log.info(f"  端口: {self.rtsp_port}，提前量: {self.latency_offset:+.2f}s")
        log.info(f"  音频流: {self._stream_server.stream_url}")

    async def stop(self):
        self._running = False
        await asyncio.to_thread(self._kill_locked)
        _unblock_fifo_reader(self._meta_pipe)
        await self._stream_server.stop()
        log.info(f"AirPlay 2 服务已停止: {self.device_name}")

    # ---- shairport 进程 ----

    def _conf_path(self) -> str:
        return os.path.join(self._conf_dir, f"miair-sps-{self._file_key}.conf")

    def _spawn(self):
        self._verbosity = _clamp_verbosity(os.environ.get("MIAIR_SHAIRPORT_VERBOSITY", 0))
        conf = build_config(
            name=self.device_name, device_id=self.device_id, port=self.rtsp_port,
            udp_port_base=(self.rtsp_port + 2) if self.rtsp_port else 6001,
            metadata_pipe=self._meta_pipe,
            latency_offset=self.latency_offset,
            verbosity=self._verbosity,
            statistics=stats_enabled(),
        )
        path = self._conf_path()
        with open(path, "w", encoding="utf-8") as f:
            f.write(conf)
        env = dict(os.environ)
        if self.model:
            env["SHAIRPORT_MODEL"] = self.model
        self._spawned_at = time.time()
        self._proc = subprocess.Popen(
            [SHAIRPORT_BIN, "-c", path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
            env=env, bufsize=0,
        )
        for target in (self._pcm_loop, self._stderr_loop):
            t = threading.Thread(target=target, args=(self._proc,), daemon=True)
            t.start()
            self._threads = [x for x in self._threads if x.is_alive()]
            self._threads.append(t)

    def _kill_locked(self):
        with self._proc_lock:
            self._kill()

    def _kill(self):
        p, self._proc = self._proc, None
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()
                try:
                    p.wait(timeout=2)      # 收尸，不然留个僵尸进程
                except subprocess.TimeoutExpired:
                    log.warning("shairport-sync 强杀后 2 秒还没退")

    def _watch_loop(self):
        """shairport 意外退出就重启（间隔逐步拉长），顺便收尾长时间没声音的会话"""
        while self._running:
            try:
                time.sleep(1.0)
                # 别的线程正在杀 / 起进程（广播检查重启）：这一轮不看。以前正好看到中间那一下
                # （旧的杀了、新的还没起），当成“意外退出”记一笔，Bark 还推一条
                if not self._proc_lock.acquire(blocking=False):
                    continue
                try:
                    p = self._proc
                    dead = self._running and (p is None or p.poll() is not None)
                finally:
                    self._proc_lock.release()
                # p 是 None：上次重启时没起来（写配置失败、内存不够），也要接着试
                if dead:
                    self._restart_count += 1
                    wait = min(30.0, RESTART_BACKOFF_SEC * self._restart_count)
                    why = f"code={p.returncode}" if p is not None else "上次没起来"
                    log.warning(f"shairport-sync 退出 ({why})，{wait:.0f}s 后重启")
                    self._end_session("shairport 退出")
                    if not self._sleep(wait):
                        return
                    with self._proc_lock:
                        # 等的这段时间广播检查已经重启过了，就不再起一个
                        if self._running and self._proc is p:
                            self._spawn_safe()
                    continue
                if self._restart_count and time.time() - self._spawned_at > RESTART_RESET_SEC:
                    self._restart_count = 0
                self._idle_check(time.time())
                self._nqptp_check(time.time())
                self._mem_check(time.time())
            except Exception as e:
                # 出错（比如写配置失败）不能让看守线程死掉，不然之后再也不自动重启
                log.error(f"AirPlay 2: 看守线程出错（接着看）: {e!r}")

    def _nqptp_check(self, now: float):
        """nqptp 中途退出（内存紧被杀、崩了）就拉起来。以前只在容器入口起一次，
        没了之后手机能搜到、但 AirPlay 2 连不上，要等容器重启"""
        if not getattr(self, "_nqptp_expected", False) or now < getattr(self, "_nqptp_next_check", 0.0):
            return
        self._nqptp_next_check = now + NQPTP_CHECK_SEC
        old = getattr(self, "_nqptp_proc", None)
        if old is not None:
            old.poll()                     # 上次自己拉起的退出了就收掉，不留僵尸
        if nqptp_running():
            return
        exe = shutil.which("nqptp")
        if not exe:
            return
        log.warning("AirPlay 2: nqptp 不在了（对时用，没有它 iPhone 连不上），重新拉起")
        try:
            logf = open("/tmp/nqptp.log", "ab")
        except OSError:
            logf = subprocess.DEVNULL
        try:
            self._nqptp_proc = subprocess.Popen([exe], stdin=subprocess.DEVNULL, stdout=logf,
                                                stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as e:
            log.error(f"AirPlay 2: nqptp 拉不起来: {e!r}")
        finally:
            if logf is not subprocess.DEVNULL:
                logf.close()

    def _mem_check(self, now: float):
        """shairport 内存涨太多就趁空闲重启（见 MEM_RESTART_MB）"""
        if now < getattr(self, "_mem_next_check", 0.0):
            return
        self._mem_next_check = now + MEM_CHECK_SEC
        p = self._proc
        if p is None or self._playing or self._pending_end is not None:
            return
        root = getattr(self, "_proc_root", "/proc")
        mb = proc_mem_mb(p.pid, root)
        if mb is None or mb < MEM_RESTART_MB:
            return
        if self.rtsp_port and tcp_established_on(self.rtsp_port, root):
            return   # 手机还连着（暂停中），重启会把连接断掉，等它走了再说
        log.info(f"AirPlay 2: shairport 占了 {mb:.0f}M 内存（它自己只涨不落），趁没在放重启一下")
        self._respawn()

    # ---- 手机搜不到时自动恢复广播 ----

    def _query_mdns(self) -> bool | None:
        """在局域网里查自己的 _airplay._tcp 广播；查不了（没装 zeroconf 等）返回 None"""
        try:
            from zeroconf import Zeroconf
        except Exception:
            return None
        try:
            ip = socket.gethostbyname(self.hostname)
        except OSError:
            ip = self.hostname
        try:
            zc = Zeroconf(interfaces=[ip])
        except Exception as e:
            log.debug(f"AirPlay 2: 查广播时开 zeroconf 失败: {e}")
            return None
        try:
            info = zc.get_service_info("_airplay._tcp.local.",
                                       f"{self.device_name}._airplay._tcp.local.",
                                       timeout=MDNS_QUERY_TIMEOUT_MS)
            return info is not None
        except Exception as e:
            log.debug(f"AirPlay 2: 查广播出错: {e}")
            return None
        finally:
            zc.close()

    def _busy(self) -> bool:
        """正在放、刚停正等切歌、或者手机还连着（暂停中）：这时重启 shairport 会把手机断开"""
        if self._playing or self._pending_end is not None:
            return True
        root = getattr(self, "_proc_root", "/proc")
        return bool(self.rtsp_port and tcp_established_on(self.rtsp_port, root))

    def _mdns_check_once(self) -> bool:
        """查一轮，必要时修；返回最后能不能搜到（查不了当作能）"""
        if self._busy():
            # 手机连着说明搜得到；慢机器忙、组播丢一次包就重启 shairport 会把播放 / 暂停中的连接掐断
            return True
        ok = self.mdns_visible()
        if ok is None or ok:
            return True
        log.warning(f"AirPlay 2: 局域网里搜不到「{self.device_name}」，重启 shairport 重新广播")
        if not self._respawn():
            return True
        if self._sleep(MDNS_RETRY_SEC) and self.mdns_visible() is not False:
            log.info("AirPlay 2: 重新广播成功")
            return True
        if not self._running:
            return True
        log.warning("AirPlay 2: 还是搜不到，重启 avahi-daemon 再试")
        if self._busy():
            return True          # 这十秒里手机连上了：搜得到，别再动
        if self.restart_avahi() and self._running:
            if not self._respawn():
                return True
            if self._sleep(MDNS_RETRY_SEC) and self.mdns_visible() is not False:
                log.info("AirPlay 2: 重启 avahi 后广播成功")
                return True
        log.error("AirPlay 2: 广播恢复不了，手机会搜不到；重启容器试试")
        return False

    def _mdns_loop(self):
        if not self._sleep(MDNS_FIRST_CHECK_SEC):
            return
        while self._running:
            try:
                self._mdns_check_once()
            except Exception as e:
                # 出一次错不能让广播检查就此停掉
                log.error(f"AirPlay 2: 广播检查出错（接着查）: {e!r}")
            if not self._sleep(MDNS_CHECK_EVERY_SEC):
                return

    def _sleep(self, sec: float) -> bool:
        """睡 sec 秒，中途停服务就提前返回 False"""
        end = time.time() + sec
        while self._running and time.time() < end:
            time.sleep(min(0.5, max(0.0, end - time.time())))
        return self._running

    def _respawn(self) -> bool:
        """重启 shairport；拿到锁后再看一次手机是不是刚连上（查广播那几秒可能已经开始放了），
        连上了就不动。返回有没有重启"""
        with self._proc_lock:
            if not self._running:
                return False
            if self._busy():
                log.info("AirPlay 2: 手机连着，先不重启 shairport")
                return False
            self._kill()
            self._end_session("重新广播")
            self._spawn_safe()
            return True

    def _spawn_safe(self):
        """起 shairport；起不来只记日志，_proc 留 None，看守线程会接着试"""
        try:
            self._spawn()
        except Exception as e:
            # 进程起来了、读线程没起来（内存紧时“can't start new thread”）：杀掉它。
            # 以前留着没人管，占着端口、stdout 没人读卡住，看守线程再起的都绑不上端口
            p, self._proc = self._proc, None
            if p is not None and p.poll() is None:
                try:
                    p.kill()
                    p.wait(timeout=2)
                except Exception:
                    pass
            log.error(f"AirPlay 2: 启动 shairport-sync 失败（稍后再试）: {e!r}")

    def _idle_check(self, now: float):
        with self._lock:
            due = self._pending_end
            if due is not None and now >= due:
                self._pending_end = None
                self._end_session("pend")
                return
            if self._playing and now - self._last_pcm > IDLE_STOP_SEC:
                self._end_session(f"{IDLE_STOP_SEC:.0f}s 没有声音", idle=True)

    def _stderr_loop(self, proc: subprocess.Popen):
        # 管道是无缓冲打开的，readline 会一个字节一次系统调用；包一层缓冲
        reader = io.BufferedReader(proc.stderr, 8192)
        if getattr(self, "_verbosity", 0) >= 2:
            self._stderr_to_file(reader)
            return
        stats = StatsLog()
        for raw in iter(reader.readline, b""):
            line = raw.decode("utf-8", "replace").rstrip()
            if not line:
                continue
            # 开统计时日志级别是 1，每行前面带 "文件:行号"，去掉再认
            m = _SPS_PREFIX_RE.match(line)
            msg = m.group(3) if m else line
            try:
                if stats.feed(msg):
                    continue
                if m and not _SPS_MAIN_LOG_RE.search(msg):
                    stats.extra(f"[{m.group(1)}:{m.group(2)}] {msg}")
                    continue
            except Exception:
                log.exception("认 shairport 统计出错")
            log.info(f"[shairport] {msg[1:] if msg.startswith('*') else msg}")

    def _stderr_to_file(self, reader, path: str | None = None,
                        max_bytes: int | None = None):
        """详细日志原样整块写文件，不逐行过 Python 日志；超过上限清空重写。"""
        path = path or DEBUG_LOG_PATH
        max_bytes = max_bytes or DEBUG_LOG_MAX_BYTES
        log.info(f"shairport 详细日志写到 {path}（上限 {max_bytes // 1024 // 1024}MB）")
        try:
            f = open(path, "ab")
        except OSError as e:
            log.warning(f"打不开 {path}: {e}，详细日志丢弃")
            f = None
        try:
            while True:
                chunk = reader.read1(65536)
                if not chunk:
                    break
                if f is None:
                    continue
                if len(chunk) > max_bytes:
                    chunk = chunk[-max_bytes:]
                if f.tell() + len(chunk) > max_bytes:
                    f.seek(0)
                    f.truncate()
                f.write(chunk)
                f.flush()
        finally:
            if f:
                f.close()

    def _pcm_loop(self, proc: subprocess.Popen):
        """stdout 是按播放节奏吐出来的 PCM，直接交给音箱的直播流。

        管道是无缓冲打开的（bufsize=0），直接 read 只返回眼下有的（实测平均 1.4KB）；
        包一层 BufferedReader，read(READ_BYTES) 才会凑满 32ms 再返回。
        """
        out = io.BufferedReader(proc.stdout, READ_BYTES * 4)
        self._sec_start, self._sec_peak, self._sec_bytes = time.time(), 0, 0
        while True:
            try:
                chunk = out.read(READ_BYTES)
            except Exception:
                break
            if not chunk:
                break
            try:
                self._on_pcm(chunk, time.time())
            except Exception as e:
                # 出一次错不能让这个线程死掉：死了没人读 shairport 的输出，一直没声音
                now = time.time()
                if now - getattr(self, "_pcm_err_logged", 0.0) > 10:
                    self._pcm_err_logged = now
                    log.error(f"AirPlay 2: 处理声音出错（接着收）: {e!r}")

    def _on_pcm(self, chunk: bytes, now: float):
        self._last_pcm = now
        peak = pcm_peak(chunk)
        # 诊断：有声 ↔ 静音 切换时记一笔（切歌后没声音这类问题靠它定位）
        self._sec_peak = max(self._sec_peak, peak)
        self._sec_bytes += len(chunk)
        if now - self._sec_start >= 1.0:
            if self._playing:
                if self._sec_peak < SILENT_PEAK:
                    if self._silent_since is None:
                        self._silent_since = self._sec_start
                    elif now - self._silent_since >= 3.0 and self._silent_since > 0:
                        log.info(f"AirPlay 2: shairport 在出静音（{now - self._silent_since:.0f}s），"
                                 f"{self._sec_bytes / (now - self._sec_start) / 1024:.0f}KB/s")
                        self._silent_since = -1.0   # 记过了，恢复前不再记
                else:
                    if self._silent_since == -1.0:
                        log.info("AirPlay 2: 恢复有声音")
                    self._silent_since = None
            self._sec_start, self._sec_peak, self._sec_bytes = now, 0, 0
        if not self._playing:
            if not self._meta_seen:
                # 元数据管道不通时的退路：有声音就当开始
                self._begin_session("有声音了")
            elif self._idle_stopped and peak >= SILENT_PEAK:
                # 因为太久没声音结束的（暂停很久、切歌卡住），又有声音了：不等元数据，直接接上
                self._begin_session("又有声音了")
        self._stream_server.write_pcm(chunk)

    # ---- 元数据：开始 / 结束 / 音量 ----

    def _meta_loop(self):
        """读元数据管道。打开会一直等到 shairport 那头打开；shairport 重启时读到 EOF 就重新打开"""
        while self._running:
            try:
                with open(self._meta_pipe, "rb", buffering=0) as f:
                    parser = MetaPipeParser()
                    while self._running:
                        chunk = f.read(4096)
                        if not chunk:
                            break
                        for item in parser.feed(chunk):
                            try:
                                self.handle_metadata(*item)
                            except Exception as e:
                                # 一条出错不能让元数据线程停掉，不然之后开始/结束/音量全收不到
                                log.error(f"AirPlay 2: 处理元数据 {item[1]} 出错: {e!r}")
            except OSError:
                time.sleep(1.0)

    def source_label(self) -> str:
        """「听歌 · 晴天 - 周杰伦」「看视频」这样一句；什么都不知道时空串"""
        # 不再按流类型分：12-28 实测 B 站也会用缓冲（19:01），QQ 开歌词反而是实时（18:45）。
        # 改看内容：音乐 App 发专辑名，视频 App 只发标题（和 UP 主）
        title, artist = getattr(self, "now_title", ""), getattr(self, "now_artist", "")
        album = getattr(self, "now_album", "")
        kind = "听歌" if album and not _album_is_video_title(album, title) else "看视频" if title else ""
        if getattr(self, "_lyric_mode", False):
            # QQ 音乐开着歌词：实时那种传法也是在听歌；“歌名”那栏是一句歌词，显示歌手那栏（歌名 — 歌手）
            return " · ".join(x for x in ("听歌", getattr(self, "_lyric_label", "") or artist or title) if x)
        song = title + (" - " + artist if title and artist else "")
        return " · ".join(x for x in (kind, song) if x)

    def _note_title_change(self, code: str, v: str):
        """歌名 / 歌手变了：记一条“在放”。歌词模式下歌名一句句地换、歌手那栏不变，不一句句记
        （以前每 4 秒一条，监控里 98 条事件 60 条是歌词，正经的事件被挤掉）"""
        now = time.time()
        if code == "asar" and LYRIC_SEP in v:
            # 「歌名 — 歌手」是 QQ 音乐歌词模式才有的写法：马上认作听歌，只在歌名变了时记一条
            self._lyric_mode = True
            if v == getattr(self, "_lyric_label", ""):
                return
            self._lyric_label = v
            self._logged_artist = v
            self._log_now()
            return
        if self._lyric_mode:
            # 歌词模式下歌名那栏是一句句歌词；歌手那栏还会在「歌手」和「歌名 — 歌手」之间来回换（19:56 实测）
            return
        if code == "minm":
            fast = now - self._title_changed_at < LYRIC_GAP_SEC
            self._title_changed_at = now
            if fast and self.now_artist and self.now_artist == self._logged_artist:
                # 连着两次才算（同一个歌手的歌连按两下“下一首”也会这么快）
                self._fast_titles = getattr(self, "_fast_titles", 0) + 1
                if self._fast_titles >= 2:
                    self._lyric_mode = True
                    self._log_now()
                    return
            else:
                self._fast_titles = 0
        elif code == "asal":
            if not self.now_title:
                return        # 专辑名比歌名先到：等歌名来了一起记
        else:
            return            # 歌手变了一般跟着歌名一起变，歌名那条记过了
        self._logged_artist = self.now_artist
        self._log_now()

    def _log_now(self):
        """记一条“在放”；和上一条一样就不记（专辑名晚到一点时只补记有变化的）。
        专辑名也写上，认 App 用（看 B 站发不发专辑名）"""
        label = self.source_label()
        if not label or label == getattr(self, "_last_label", None):
            return
        self._last_label = label
        album = getattr(self, "now_album", "")
        extra = f"（专辑：{album}）" if album else "（没有专辑名）"
        log.info(f"AirPlay 2: 在放 {label} → {self.device_name} {extra}")

    def handle_metadata(self, typ: str, code: str, payload: bytes):
        seen = self.__dict__.setdefault("_codes_seen", {})
        seen[typ + "/" + code] = seen.get(typ + "/" + code, 0) + 1
        if typ == "core":
            if code in ("minm", "asar", "asal"):
                v = payload.decode("utf-8", "replace").strip()
                attr = {"minm": "now_title", "asar": "now_artist", "asal": "now_album"}[code]
                old = getattr(self, attr, "")
                setattr(self, attr, v)
                # pend 之后（等切歌的 2 秒里）或没在放时来的歌名是下一首的，结束会话时别清
                self._title_next = getattr(self, "_pending_end", None) is not None or not getattr(self, "_playing", False)
                if v and v != old:
                    self._note_title_change(code, v)
            return
        if typ != "ssnc":
            return
        self._meta_seen = True
        if code == "styp":
            self.stream_type = payload.decode("utf-8", "replace").strip()
            return
        if code in ("pfls", "prsm", "pend", "pbeg", "paus", "pres", "abeg", "aend", "conn", "disc"):
            log.info(f"AirPlay 2 元数据: {code}")
        if code == "snam":
            self.client_name = payload.decode("utf-8", "replace")
        if code == "pbeg":
            self.last_begin_at = time.time()
        if code in ("pbeg", "prsm", "pres"):
            with self._lock:
                if self._pending_end is not None:
                    # pend 后马上又开始：是切歌，音箱接着拉同一条流，不停也不重推
                    self._pending_end = None
                    # pend 和 pbeg 之间到的歌名是新歌的，属于接着的这次会话；不清的话这次结束时
                    # 以为“下一次的歌名已经到了”，不清歌名 / 专辑 / 歌词模式，下次 B 站被认成听歌
                    self._title_next = False
                    log.info(f"AirPlay 2: 切歌，接着用同一条流 → {self.device_name}")
                    return
                # pres：暂停后继续。暂停超过 30 秒会话已经因为没声音结束了，这里要重新开始
                self._begin_session(code)
        elif code == "pend":
            with self._lock:
                if self._playing:
                    self._pending_end = time.time() + END_GRACE_SEC
                else:
                    self._end_session(code)
        elif code == "pvol":
            vol = parse_volume(payload)
            if vol is not None:
                self._last_volume_db = vol
                if self.on_volume_change:
                    try:
                        self.on_volume_change(vol)
                    except Exception as e:
                        log.error(f"on_volume_change error: {e}")

    def _begin_session(self, why: str):
        with self._lock:
            if self._playing:
                return
            self._playing = True
            self._idle_stopped = False
            self._pending_end = None
            self._title_next = False
            self._last_pcm = time.time()
            log.info(f"AirPlay 2: 开始播放 ({why}) → {self.device_name}")
            self._stream_server.start_streaming()
            if self.on_play_start:      # 只是把任务交给事件循环，不会卡住
                try:
                    self.on_play_start(self._stream_server.stream_url)
                except Exception as e:
                    log.error(f"on_play_start error: {e}")

    def _end_session(self, why: str, idle: bool = False):
        with self._lock:
            if not self._playing:
                if not idle:
                    self._idle_stopped = False   # 发送端明确结束了（pend 等），之后的声音不再接
                return
            self._playing = False
            self._idle_stopped = idle
            self._pending_end = None
            log.info(f"AirPlay 2: 停止播放 ({why}) → {self.device_name}")
            codes = getattr(self, "_codes_seen", None)
            if codes:
                seen = " ".join(f"{k}×{n}" for k, n in sorted(codes.items()))
                log.info(f"AirPlay 2: 这次收到的元数据（流类型 {getattr(self, 'stream_type', '') or '没说'}）: {seen[:400]}")
                self._codes_seen = {}
            # 歌名在这里清，不在开始时清：手机常常先发歌名再发 pbeg，开始时清会把这首的歌名清掉。
            # pend 后已经来了下一首的歌名（pbeg 晚于 2 秒宽限才到）就留着
            if not getattr(self, "_title_next", False):
                self.now_title = self.now_artist = self.now_album = ""
                self._last_label = None
                self._lyric_mode = False
                self._logged_artist = None
                self._fast_titles = 0
                self._lyric_label = ""
            self._title_next = False
            self._end_seq += 1
            t = threading.Timer(STREAM_CLOSE_MAX, self._close_stream_later, args=(self._end_seq,))
            t.daemon = True
            t.start()
            if self.on_play_stop:
                # 直接调：SpeakerAirPlay 的回调本身线程安全；以前经 call_soon_threadsafe 再转一手，
                # 会排到紧接着的「开始」后面
                try:
                    self.on_play_stop()
                except Exception as e:
                    log.error(f"on_play_stop error: {e}")


    def speaker_stopped(self):
        """音箱那边确认停了（小米云叫停成功）：过一会儿关音频流。

        以前结束后固定 3 秒关流；小米云叫停要 4 秒甚至超时的时候，音箱还在拉流就被关了，
        回来再拉拿到 404，小爱报“播放失败”。等关流这段时间流里一直补静音，音箱不会断。"""
        with self._lock:
            if self._playing:
                return
            t = threading.Timer(STREAM_CLOSE_AFTER_STOP, self._close_stream_later, args=(self._end_seq,))
            t.daemon = True
            t.start()

    def _close_stream_later(self, seq: int):
        """结束后过几秒再关音频流（这时音箱已经被叫停了）；期间又开始播放就不关"""
        with self._lock:
            if self._playing or seq != self._end_seq:
                return
            self._stream_server.stop_streaming()

def _avahi_alive() -> bool:
    try:
        return subprocess.run(["avahi-daemon", "--check"], capture_output=True, timeout=3).returncode == 0
    except Exception:
        return False


def _restart_avahi() -> bool:
    """重启容器里的 avahi-daemon（和 docker/entrypoint.sh 一样的起法）；不在容器里 / 没权限就返回 False。

    不用 `avahi-daemon -k`：.10 上实测它会卡住不返回（进程其实已经退了），
    卡住就走不到重新启动这一步，广播反而没了。直接按 pid 发 SIGTERM，不管结束得顺不顺都接着启动。
    """
    if not shutil.which("avahi-daemon") or not os.path.exists("/.dockerenv"):
        return False
    import signal
    try:
        with open("/run/avahi-daemon/pid") as f:
            os.kill(int(f.read().strip()), signal.SIGTERM)
    except Exception:
        pass
    for _ in range(20):
        if not _avahi_alive():
            break
        time.sleep(0.25)
    for f in ("/run/avahi-daemon/pid", "/run/avahi-daemon/socket"):
        try:
            os.unlink(f)
        except OSError:
            pass
    try:
        with open("/tmp/avahi.log", "ab") as logf:
            subprocess.Popen(["avahi-daemon", "--no-chroot", "--no-drop-root"],
                             stdout=logf, stderr=logf, stdin=subprocess.DEVNULL,
                             start_new_session=True)
    except Exception as e:
        log.warning(f"启动 avahi-daemon 出错: {e}")
        return False
    for _ in range(20):
        if _avahi_alive():
            return True
        time.sleep(0.25)
    return False


def _is_fifo(path: str) -> bool:
    import stat
    try:
        return stat.S_ISFIFO(os.stat(path).st_mode)
    except OSError:
        return False


def _unblock_fifo_reader(path: str) -> None:
    """读线程可能卡在 open() 上等写端：自己当一次写端把它放出来"""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
        os.close(fd)
    except OSError:
        pass


def _free_tcp_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("0.0.0.0", 0))
    port = s.getsockname()[1]
    s.close()
    return port
