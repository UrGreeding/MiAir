"""AirPlay 固定端口分配（内置 AirPlay 1 和 shairport 共用）"""

import logging
import os
import socket
import threading


log = logging.getLogger("miair")


# ---- 固定端口（可选）----
# 原来所有端口都是随机的：RTSP、音频流各一个 TCP，每次连接再开 3 个 UDP。
# 设了 MIAIR_AIRPLAY_PORT_BASE（比如 5010）就按音箱顺序分配：第 i 台音箱用
# base+10i 起的 5 个端口（RTSP、音频流、RTP、控制、对时）；被占了就退回随机。
# 按音箱 did 记：改名后重启服务还是同一组端口；服务停掉就把端口还回来，
# 新来的音箱从最小的空位起，不会越挪越远（防火墙只放行了 5010/5011）。
_PORT_BASE = int(os.environ.get("MIAIR_AIRPLAY_PORT_BASE", "0") or 0)


_slot_lock = threading.Lock()


_slots: dict[str, int] = {}


def alloc_port_slot(key: str = "") -> int | None:
    if _PORT_BASE <= 0:
        return None
    with _slot_lock:
        if key and key in _slots:
            slot = _slots[key]
        else:
            used = set(_slots.values())
            slot = 0
            while slot in used:
                slot += 1
            _slots[key or f"#{slot}"] = slot
    return _PORT_BASE + slot * 10


def release_port_slot(key: str) -> None:
    """音箱的服务停了，把它那组端口还回来。"""
    with _slot_lock:
        _slots.pop(key, None)


def bind_preferred(sock: socket.socket, port: int) -> None:
    """优先绑定指定端口；0 或者被占用时用随机端口。"""
    if port:
        try:
            sock.bind(("0.0.0.0", port))
            return
        except OSError as e:
            log.warning(f"端口 {port} 绑定失败（{e}），改用随机端口")
    sock.bind(("0.0.0.0", 0))
