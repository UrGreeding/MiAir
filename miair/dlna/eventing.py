"""UPnP 事件订阅管理"""

import asyncio
import logging
import time
import uuid

import aiohttp
from xml.sax.saxutils import escape

log = logging.getLogger("miair")

# 每台渲染器最多留这么多订阅：手机反复重连只订不退时，满了踢掉最老的
_MAX_SUBSCRIPTIONS = 32


class Subscription:
    """一个事件订阅"""

    def __init__(self, sid: str, callback_url: str, timeout: int = 1800, service: str = ""):
        self.sid = sid
        self.callback_url = callback_url
        self.service = service          # AVTransport / RenderingControl / ConnectionManager
        self.timeout = timeout
        self.created_at = time.time()
        self.seq: int = 0

    @property
    def expired(self) -> bool:
        return (time.time() - self.created_at) > self.timeout

    def renew(self, timeout: int = 1800):
        self.timeout = timeout
        self.created_at = time.time()


class EventManager:
    """UPnP 事件订阅管理器 (参照 MaCast: 持久连接 + 非阻塞发送)"""

    def __init__(self):
        self._subscriptions: dict[str, Subscription] = {}  # sid -> Subscription
        self._cleanup_task: asyncio.Task | None = None
        self._session: aiohttp.ClientSession | None = None
        self._session_idle_since: float = 0.0  # session 空闲开始时间
        # 正在发的 NOTIFY 任务，留引用免得发到一半被回收
        self._tasks: set[asyncio.Task] = set()
        _SESSION_IDLE_TIMEOUT = 300  # session 空闲 5 分钟后关闭

    def _get_session(self) -> aiohttp.ClientSession:
        """获取或创建持久 HTTP session"""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=5)
            )
        self._session_idle_since = 0.0  # 正在使用，重置空闲计时
        return self._session

    async def _close_idle_session(self):
        """关闭空闲的 session 以释放资源"""
        if (self._session and not self._session.closed
                and not self._subscriptions):
            await self._session.close()
            self._session = None

    def subscribe(self, callback_url: str, timeout: int = 1800, service: str = "") -> str:
        """创建新订阅"""
        sid = f"uuid:{uuid.uuid4()}"
        # 先清过期的，还满就踢最老的（dict 按加入顺序，前面的老）
        for old in [k for k, v in self._subscriptions.items() if v.expired]:
            del self._subscriptions[old]
        while len(self._subscriptions) >= _MAX_SUBSCRIPTIONS:
            old = next(iter(self._subscriptions))
            del self._subscriptions[old]
            log.info(f"订阅太多，踢掉最老的: SID={old}")
        self._subscriptions[sid] = Subscription(sid, callback_url, timeout, service)
        log.info(f"新订阅: SID={sid} {service} callback={callback_url} timeout={timeout}s")
        return sid

    def renew(self, sid: str, timeout: int = 1800) -> bool:
        """续订"""
        if sid in self._subscriptions:
            self._subscriptions[sid].renew(timeout)
            return True
        return False

    def unsubscribe(self, sid: str) -> bool:
        """取消订阅"""
        if sid in self._subscriptions:
            del self._subscriptions[sid]
            log.info(f"取消订阅: SID={sid}")
            return True
        return False

    def has_subscribers(self) -> bool:
        """检查是否有未过期的订阅者"""
        return any(not sub.expired for sub in self._subscriptions.values())

    async def notify_all(self, event_xml: str | None = None, *,
                         transport_state: str = "", volume: int = -1):
        """向所有活跃订阅者发送事件通知 (fire-and-forget，不等待慢订阅者)。
        不给 event_xml 时按各订阅的服务分别生成：播放控制收 AVT 的状态，音量控制收 RCS 的音量，
        连接管理不收 LastChange（以前三种订阅收的都是 AVT 那份，音量订阅按 RCS 认的手机收不到音量）"""
        expired_sids = []
        for sid, sub in self._subscriptions.items():
            if sub.expired:
                expired_sids.append(sid)
                continue
            xml = event_xml
            if xml is None:
                xml = build_last_change_event(transport_state, volume, service=sub.service)
                if xml is None:
                    continue
            # fire-and-forget: 创建任务但不等待，避免慢订阅者阻塞事件通知
            task = asyncio.create_task(self._send_notify(sub, xml))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

        for sid in expired_sids:
            del self._subscriptions[sid]

    async def _send_notify(self, sub: Subscription, event_xml: str):
        """发送 NOTIFY 到订阅者 (使用持久 session)"""
        headers = {
            "Content-Type": 'text/xml; charset="utf-8"',
            "NT": "upnp:event",
            "NTS": "upnp:propchange",
            "SID": sub.sid,
            "SEQ": str(sub.seq),
        }
        sub.seq += 1
        try:
            session = self._get_session()
            async with session.request(
                "NOTIFY",
                sub.callback_url,
                headers=headers,
                data=event_xml,
            ):
                pass
        except Exception:
            pass

    def start_cleanup(self):
        """启动定期清理过期订阅的任务"""
        self._cleanup_task = asyncio.create_task(self._cleanup_loop())

    async def _cleanup_loop(self):
        """定期清理过期订阅和空闲 session"""
        try:
            while True:
                await asyncio.sleep(60)  # 从 300 秒缩短到 60 秒，更及时释放资源
                expired = [
                    sid for sid, sub in self._subscriptions.items() if sub.expired
                ]
                for sid in expired:
                    del self._subscriptions[sid]
                # 没有订阅者时关闭空闲 session
                if not self._subscriptions:
                    await self._close_idle_session()
        except asyncio.CancelledError:
            pass

    async def stop(self):
        """停止事件管理器"""
        for t in list(self._tasks):
            t.cancel()
        self._tasks.clear()
        if self._cleanup_task:
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass
        if self._session and not self._session.closed:
            await self._session.close()


def build_last_change_event(transport_state: str = "", volume: int = -1,
                            service: str = "") -> str | None:
    """构建 LastChange 事件 XML (参照 MaCast: 内部 Event XML 整体转义)。
    service 是订阅的服务：RenderingControl 只发音量（RCS 命名空间），ConnectionManager 没有
    LastChange（回 None），别的（AVTransport、没写服务的老订阅）照旧发状态和音量（AVT 命名空间）"""
    if service == "ConnectionManager":
        return None
    event_parts = []
    ns = "AVT"
    if service == "RenderingControl":
        ns = "RCS"
        transport_state = ""
    if transport_state:
        event_parts.append(
            f'<TransportState val="{transport_state}"/>'
        )
    if volume >= 0:
        event_parts.append(f'<Volume channel="Master" val="{volume}"/>')
    if not event_parts:
        return None

    inner = "".join(event_parts)
    event_xml = (
        f'<Event xmlns="urn:schemas-upnp-org:metadata-1-0/{ns}/">'
        f'<InstanceID val="0">{inner}</InstanceID>'
        '</Event>'
    )
    escaped_event = escape(event_xml)

    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<e:propertyset xmlns:e="urn:schemas-upnp-org:event-1-0">\n'
        "  <e:property>\n"
        f"    <LastChange>{escaped_event}</LastChange>\n"
        "  </e:property>\n"
        "</e:propertyset>"
    )


def build_connection_manager_event(sink_protocols: str) -> str:
    """连接管理订阅的初始事件：它的状态变量是播放格式和连接号，没有 LastChange"""
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<e:propertyset xmlns:e="urn:schemas-upnp-org:event-1-0">\n'
        "  <e:property><SourceProtocolInfo></SourceProtocolInfo></e:property>\n"
        f"  <e:property><SinkProtocolInfo>{escape(sink_protocols)}</SinkProtocolInfo></e:property>\n"
        "  <e:property><CurrentConnectionIDs>0</CurrentConnectionIDs></e:property>\n"
        "</e:propertyset>"
    )
