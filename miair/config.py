from __future__ import annotations

import dataclasses
import ipaddress
import json
import logging
import os
import re
import socket
import subprocess
import threading
import uuid
from dataclasses import asdict, dataclass, field


log = logging.getLogger("miair")

# AirPlay 2 声音提前量的范围，和 airplay/shairport.py 的 MIN_OFFSET / MAX_OFFSET 一致（原因写在那边）
AIRPLAY2_OFFSET_MIN, AIRPLAY2_OFFSET_MAX = -0.5, 0.0


def clamp_airplay2_offset(v) -> float:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return 0.0
    return max(AIRPLAY2_OFFSET_MIN, min(AIRPLAY2_OFFSET_MAX, v))


def parse_int(v, lo: int, hi: int) -> int | None:
    """把网页 / 配置文件里的数字转成 lo..hi 之间的整数；空的、乱填的、小数、true/false、超范围都返回 None"""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, float):
        if not v.is_integer():
            return None
        v = int(v)
    elif isinstance(v, str):
        v = v.strip()
        if not re.fullmatch(r"-?\d+", v):
            return None
        v = int(v)
    elif not isinstance(v, int):
        return None
    return v if lo <= v <= hi else None


def parse_port(v) -> int | None:
    """端口：1-65535 的整数，不合法返回 None"""
    return parse_int(v, 1, 65535)


@dataclass
class Speaker:
    """单个小爱音箱的配置"""

    did: str = ""
    device_id: str = ""
    hardware: str = ""
    name: str = ""
    dlna_name: str = ""
    udn: str = ""
    use_music_api: bool = False
    compatibility_mode: bool | None = None
    enabled: bool = True

    # 不支持无损格式的音箱型号列表
    _NON_LOSSLESS_HARDWARE = {"L05B", "L05C", "LX06", "L16A"}

    def is_compatibility_mode(self) -> bool:
        if self.compatibility_mode is not None:
            return self.compatibility_mode
        # 默认：如果 hardware 在 NEED_USE_PLAY_MUSIC_API 中，则为 False，否则为 True
        from miair.const import NEED_USE_PLAY_MUSIC_API
        for model in NEED_USE_PLAY_MUSIC_API:
            if model in self.hardware:
                return False
        return True

    def get_dlna_name(self) -> str:
        return self.dlna_name or self.name or f"XiaoAI-{self.did}"

    def ensure_udn(self):
        if not self.udn:
            self.udn = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"miair-{self.did}"))

    def needs_audio_conversion(self, content_type: str = "") -> bool:
        """检查是否需要转换音频格式
        
        部分音箱不支持无损格式，需要转换为 WAV (PCM) 播放
        """
        if self.hardware not in self._NON_LOSSLESS_HARDWARE:
            return False
        
        # 已经是可直接播放的格式则不需要转换
        if content_type:
            ct = content_type.lower()
            if "mp3" in ct or "mpeg" in ct or "wav" in ct or "x-wav" in ct:
                return False
        
        return True


@dataclass
class Config:
    """MiAir 全局配置"""

    account: str = ""
    password: str = ""
    mi_did: str = ""
    cookie: str = ""
    hostname: str = ""
    dlna_port: int = 8200
    web_port: int = 8300
    conf_path: str = "conf"
    verbose: bool = False
    # log_file 不存储，动态计算相对于 conf_path
    proxy_enabled: bool = False
    auto_play_on_set_uri: bool = False
    # 实验性功能：打断后续播
    auto_resume_on_interrupt: bool = False
    resume_delay_seconds: int = 5
    # 默认音量 (1-100)
    default_volume: int = 38
    # 实验性功能：跟随设备当前音量
    follow_device_volume: bool = True
    # 语音控制
    enable_voice_control: bool = False
    # 自动重启（当登录失败或服务异常时）
    auto_restart: bool = False
    voice_poll_interval: int = 1
    # AirPlay 接收方式：auto（有 shairport-sync 就用 AirPlay 2）/ ap2 / ap1（内置 AirPlay 1）
    airplay_mode: str = "auto"
    # AirPlay 2 声音提前量（秒，负数 = 提前出声，抵掉小爱音箱拉流的缓冲，让口型对上）
    airplay2_latency_offset: float = 0.0
    # 出了重要的事推到手机（Bark，可选）：服务器默认官方的，也可以填自建的
    bark_enabled: bool = False
    bark_server: str = "https://api.day.app"
    bark_key: str = ""
    speakers: dict = field(default_factory=dict)

    # 保存配置的线程锁（类级别共享）
    _save_lock = threading.Lock()

    @property
    def log_file(self) -> str:
        """日志文件路径，动态计算"""
        return os.path.join(self.conf_path, "miair.log")

    def __post_init__(self):
        # 以前网页能把空端口存成 null，读回来 DLNA 就永久起不来：不合法的数字恢复默认值
        if parse_port(self.dlna_port) is None:
            log.warning(f"配置里的 DLNA 端口不合法（{self.dlna_port!r}），改用 8200")
        self.dlna_port = parse_port(self.dlna_port) or 8200
        if parse_port(self.web_port) is None:
            log.warning(f"配置里的网页端口不合法（{self.web_port!r}），改用 8300")
        self.web_port = parse_port(self.web_port) or 8300
        rd = parse_int(self.resume_delay_seconds, -10**9, 10**9)
        self.resume_delay_seconds = max(1, min(15, 5 if rd is None else rd))
        dv = parse_int(self.default_volume, -10**9, 10**9)
        self.default_volume = 38 if dv is None else max(0, min(100, dv))
        if self.airplay_mode not in ("auto", "ap2", "ap1"):
            self.airplay_mode = "auto"
        self.airplay2_latency_offset = clamp_airplay2_offset(self.airplay2_latency_offset)
        # 从环境变量来的、自动识别的值只在内存里用，保存时写回文件里原来的值：
        # 否则账号密码会落盘，换网段、改环境变量后也不再生效
        self._not_saved: dict[str, tuple[object, object]] = {}   # 字段 → (文件里的值, 用的值)

        def use(field: str, value):
            self._not_saved[field] = (getattr(self, field), value)
            setattr(self, field, value)
        if not self.account and os.getenv("MI_USER"):
            use("account", os.getenv("MI_USER"))
        if not self.password and os.getenv("MI_PASS"):
            use("password", os.getenv("MI_PASS"))
        if not self.mi_did and os.getenv("MI_DID"):
            use("mi_did", os.getenv("MI_DID"))
        env_hostname = os.getenv("MIAIR_HOSTNAME", "").strip()
        if env_hostname:
            use("hostname", env_hostname)
        if not self.hostname:
            use("hostname", self._detect_local_ip())

    @staticmethod
    def _detect_local_ip() -> str:
        """自动检测本机局域网 IP，避免多网卡时误选默认 WAN 出口。"""
        candidates = Config._collect_local_ipv4_candidates()
        usable = []
        seen = set()
        for ip, source in candidates:
            if ip in seen or not Config._is_usable_local_ipv4(ip):
                continue
            seen.add(ip)
            usable.append((ip, source, Config._score_local_ipv4(ip, source)))

        if usable:
            usable.sort(key=lambda item: item[2], reverse=True)
            selected = usable[0][0]
            summary = ", ".join(f"{ip}({source})" for ip, source, _ in usable[:6])
            log.info(f"自动检测局域网 IP: {selected}; 候选: {summary}")
            return selected

        ip = Config._detect_default_route_ip()
        if Config._is_usable_local_ipv4(ip):
            log.info(f"自动检测局域网 IP fallback: {ip}")
            return ip
        return "127.0.0.1"

    @staticmethod
    def _collect_local_ipv4_candidates() -> list[tuple[str, str]]:
        """枚举本机 IPv4 候选地址，返回 (ip, 来源/接口名)。"""
        candidates: list[tuple[str, str]] = []

        # Linux/OpenWrt: 最可靠，可拿到接口名用于降低 Docker/VPN 等虚拟网卡优先级。
        candidates.extend(Config._collect_from_ip_addr())

        # Windows/macOS fallback: 解析系统网络配置输出。
        candidates.extend(Config._collect_from_ipconfig())
        candidates.extend(Config._collect_from_ifconfig())

        # 标准库 fallback: 不依赖外部命令，但通常拿不到接口名。
        for host in {socket.gethostname(), socket.getfqdn()}:
            if not host:
                continue
            try:
                infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_DGRAM)
            except OSError:
                continue
            for info in infos:
                candidates.append((info[4][0], f"hostname:{host}"))

        # 最后保留旧逻辑作为 fallback 候选，不能作为唯一的首选依据。
        candidates.append((Config._detect_default_route_ip(), "default-route"))
        return candidates

    @staticmethod
    def _collect_from_ip_addr() -> list[tuple[str, str]]:
        try:
            proc = subprocess.run(
                ["ip", "-o", "-4", "addr", "show", "scope", "global"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return []
        result = []
        for line in proc.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 4:
                result.append((parts[3].split("/", 1)[0], parts[1]))
        return result

    @staticmethod
    def _collect_from_ipconfig() -> list[tuple[str, str]]:
        try:
            proc = subprocess.run(
                ["ipconfig"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return []
        result = []
        adapter = "ipconfig"
        for raw_line in proc.stdout.splitlines():
            line = raw_line.strip()
            if line.endswith(":") and not re.search(r"\d+\.\d+\.\d+\.\d+", line):
                adapter = line[:-1]
            if "ipv4" not in line.lower():
                continue
            match = re.search(r"(\d{1,3}(?:\.\d{1,3}){3})", line)
            if match:
                result.append((match.group(1), adapter))
        return result

    @staticmethod
    def _collect_from_ifconfig() -> list[tuple[str, str]]:
        try:
            proc = subprocess.run(
                ["ifconfig"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return []
        result = []
        iface = "ifconfig"
        for raw_line in proc.stdout.splitlines():
            if raw_line and not raw_line[0].isspace():
                iface = raw_line.split(":", 1)[0].strip()
            match = re.search(r"\binet\s+(\d{1,3}(?:\.\d{1,3}){3})", raw_line)
            if match:
                result.append((match.group(1), iface))
        return result

    @staticmethod
    def _detect_default_route_ip() -> str:
        s = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        except OSError:
            return "127.0.0.1"
        finally:
            if s:
                s.close()

    @staticmethod
    def _is_usable_local_ipv4(ip: str) -> bool:
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return not (
            addr.is_loopback
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_unspecified
            or addr.is_reserved
        )

    @staticmethod
    def _score_local_ipv4(ip: str, source: str = "") -> int:
        addr = ipaddress.ip_address(ip)
        source_lower = source.lower()
        score = 0
        if addr.is_private:
            score += 100
        if ip.startswith("192.168."):
            score += 50
        elif ip.startswith("10."):
            score += 40
        elif ipaddress.ip_address("172.16.0.0") <= addr <= ipaddress.ip_address("172.31.255.255"):
            score += 30

        virtual_markers = (
            "docker", "veth", "br-", "vmware", "virtualbox", "vbox", "hyper-v",
            "wsl", "tailscale", "zerotier", "vpn", "tun", "tap", "wg", "ppp",
            "utun", "awdl", "llw", "anpi",
        )
        if any(marker in source_lower for marker in virtual_markers):
            score -= 120
        if ip.startswith("172.17.") or ip.startswith("172.18."):
            score -= 30
        if source_lower == "default-route":
            score -= 20
        return score

    @property
    def mi_token_home(self) -> str:
        return os.path.join(self.conf_path, ".mi.token")

    @property
    def config_file(self) -> str:
        return os.path.join(self.conf_path, "config.json")

    def get_did_list(self) -> list[str]:
        """获取配置的设备 DID 列表"""
        if not self.mi_did:
            return []
        return [d.strip() for d in self.mi_did.split(",") if d.strip()]

    def get_speaker(self, did: str) -> Speaker:
        """获取或创建指定 DID 的 Speaker 配置"""
        if did not in self.speakers:
            self.speakers[did] = Speaker(did=did)
        speaker = self.speakers[did]
        if isinstance(speaker, dict):
            # 不认识的字段丢掉（退回旧版、手改过）：以前直接报错，启动失败、网页都打不开
            names = {f.name for f in dataclasses.fields(Speaker)}
            speaker = Speaker(**{k: v for k, v in speaker.items() if k in names})
            self.speakers[did] = speaker
        speaker.ensure_udn()
        return speaker

    def get_enabled_speakers(self) -> list[Speaker]:
        """获取所有已启用的 Speaker"""
        result = []
        for did in self.get_did_list():
            speaker = self.get_speaker(did)
            if speaker.enabled:
                result.append(speaker)
        return result

    def save(self):
        """保存配置到文件（线程安全）"""
        with self._save_lock:
            os.makedirs(self.conf_path, exist_ok=True)
            data = asdict(self)
            # speakers 中的 Speaker 对象转为 dict
            speakers_data = {}
            for did, speaker in data.get("speakers", {}).items():
                if isinstance(speaker, Speaker):
                    speakers_data[did] = asdict(speaker)
                else:
                    speakers_data[did] = speaker
            data["speakers"] = speakers_data
            for field, (orig, used) in getattr(self, "_not_saved", {}).items():
                if data.get(field) == used:      # 没在网页上改过，存回文件里原来的
                    data[field] = orig

            # 先写临时文件再换上去：写到一半出事（进程被杀、磁盘满）原来的不会坏。
            # 里面有小米账号凭证，只给自己读
            tmp = self.config_file + ".tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.config_file)
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)

    @classmethod
    def load(cls, conf_path: str = "conf") -> "Config":
        """从文件加载配置"""
        # 标准化路径为绝对路径，确保无论从哪里运行都能正确定位
        if not os.path.isabs(conf_path):
            conf_path = os.path.abspath(conf_path)
        config_file = os.path.join(conf_path, "config.json")
        if os.path.exists(config_file):
            with open(config_file, encoding="utf-8") as f:
                data = json.load(f)
            data["conf_path"] = conf_path
            # 过滤掉不存在的字段，避免TypeError
            import inspect
            sig = inspect.signature(cls.__init__)
            valid_params = list(sig.parameters.keys())
            filtered_data = {k: v for k, v in data.items() if k in valid_params}
            return cls(**filtered_data)
        return cls(conf_path=conf_path)
