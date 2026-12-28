"""DLNA：回应手机的设备描述、控制指令（SOAP）、事件订阅"""

import asyncio
import logging
import re
import time

from aiohttp import web

from miair.dlna.eventing import EventManager, build_connection_manager_event, build_last_change_event
from miair.dlna.renderer import DLNARenderer
from miair.dlna.soap_handler import (
    handle_soap_request,
    is_query_action,
    parse_soap_action,
    parse_soap_body,
)
from miair.dlna.templates import (
    AVTRANSPORT_SCPD,
    CONNECTION_MANAGER_SCPD,
    RENDERING_CONTROL_SCPD,
    device_description_xml,
)

log = logging.getLogger("miair")

# 订阅时长上限（秒）：手机要 infinite 或很长的，也按这个给，到期不续就清掉
_MAX_SUBSCRIBE_TIMEOUT = 1800


class UpnpHandlersMixin:
    """从 DeviceServer 拆出来的方法（原样搬过来），DeviceServer 继承它"""

    def _get_renderer(self, request: web.Request) -> DLNARenderer | None:
        """从请求中提取 UDN 并获取对应的渲染器"""
        udn = request.match_info.get("udn", "")
        return self.renderers.get(udn)

    async def _handle_description(self, request: web.Request) -> web.Response:
        """处理设备描述请求"""
        renderer = self._get_renderer(request)
        if not renderer:
            return web.Response(status=404, text="Device not found")

        base_url = f"http://{self.hostname}:{self.dlna_port}"
        xml = device_description_xml(renderer.udn, renderer.friendly_name, base_url)
        return web.Response(
            text=xml,
            content_type="text/xml",
            charset="utf-8",
        )

    async def _handle_avtransport_scpd(self, request: web.Request) -> web.Response:
        """返回 AVTransport SCPD"""
        return web.Response(text=AVTRANSPORT_SCPD, content_type="text/xml", charset="utf-8")

    async def _handle_rendering_control_scpd(self, request: web.Request) -> web.Response:
        """返回 RenderingControl SCPD"""
        return web.Response(
            text=RENDERING_CONTROL_SCPD, content_type="text/xml", charset="utf-8"
        )

    async def _handle_connection_manager_scpd(self, request: web.Request) -> web.Response:
        """返回 ConnectionManager SCPD"""
        return web.Response(
            text=CONNECTION_MANAGER_SCPD, content_type="text/xml", charset="utf-8"
        )

    async def _handle_control(self, request: web.Request) -> web.Response:
        """处理 SOAP 控制请求"""
        renderer = self._get_renderer(request)
        if not renderer:
            return web.Response(status=404, text="Device not found")

        # 记录最后活动时间（只用来判断控制端还在不在；查询也算“还在”）
        renderer._last_control_time = time.time()

        # 解析 SOAPAction
        soap_action = request.headers.get("SOAPAction", "")
        if not soap_action:
            soap_action = request.headers.get("SOAPACTION", "")
        service_urn, action = parse_soap_action(soap_action)
        if not is_query_action(action):
            # 改变状态的指令才算“用户操作过”（自动续播据此决定要不要续）
            renderer._last_user_op_time = time.time()

        # 解析请求体
        body = await request.text()
        params = parse_soap_body(body)

        # 处理请求
        response_xml, status_code = await handle_soap_request(
            renderer, service_urn, action, params
        )

        return web.Response(
            text=response_xml,
            status=status_code,
            content_type="text/xml",
            charset="utf-8",
        )

    async def _handle_subscribe(self, request: web.Request) -> web.Response:
        """处理 SUBSCRIBE 请求"""
        udn = request.match_info.get("udn", "")
        service = request.match_info.get("service", "")
        event_manager = self.event_managers.get(udn)
        if not event_manager:
            return web.Response(status=404)

        # 记录活动时间（续订或新订阅都说明控制端仍在连接）
        renderer = self.renderers.get(udn)
        if renderer:
            renderer._last_control_time = time.time()

        # 检查是否是续订 (有 SID header)
        sid = request.headers.get("SID", "")
        if sid:
            timeout = self._parse_timeout(request.headers.get("TIMEOUT", ""))
            if event_manager.renew(sid, timeout):
                return web.Response(
                    status=200,
                    headers={
                        "SID": sid,
                        "TIMEOUT": f"Second-{timeout}",
                    },
                )
            return web.Response(status=412)  # Precondition Failed

        # 新订阅
        callback = request.headers.get("CALLBACK", "")
        if not callback:
            return web.Response(status=400)

        # 提取 URL (格式: <http://...>，可以有好几个 <http://a><http://b>，用第一个)
        m = re.search(r"<(http[^>]+)>", callback)
        callback_url = m.group(1) if m else callback.strip().strip("<>")
        timeout = self._parse_timeout(request.headers.get("TIMEOUT", ""))

        sid = event_manager.subscribe(callback_url, timeout, service=service)

        # 发送初始事件 (参照 MaCast: 在后台发送完整状态，不阻塞 SUBSCRIBE 响应)
        renderer = self.renderers.get(udn)
        if renderer:
            # 客户端建立新订阅，视为新会话或重连，重置音量初始化标志
            # 以便在接下来的播放中重新应用默认音量
            renderer._volume_initialized = False
            task = asyncio.get_running_loop().create_task(
                self._send_initial_event(event_manager, sid, renderer, service)
            )
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)

        return web.Response(
            status=200,
            headers={
                "SID": sid,
                "TIMEOUT": f"Second-{timeout}",
            },
        )

    async def _send_initial_event(
        self, em: EventManager, sid: str, renderer: DLNARenderer, service: str
    ):
        """发送初始事件 (后台执行，包含完整状态变量)"""
        sub = em._subscriptions.get(sid)
        if not sub:
            return
        # 参照 MaCast: 初始事件发送该服务的所有 observed 状态变量
        if service == "ConnectionManager":
            from miair.const import SUPPORTED_PROTOCOLS
            event_xml = build_connection_manager_event(SUPPORTED_PROTOCOLS)
        else:
            event_xml = build_last_change_event(
                transport_state=renderer.transport_state,
                volume=renderer.volume,
                service=service,
            )
        if event_xml is None:
            return
        try:
            await em._send_notify(sub, event_xml)
        except Exception:
            pass

    async def _handle_unsubscribe(self, request: web.Request) -> web.Response:
        """处理 UNSUBSCRIBE 请求"""
        udn = request.match_info.get("udn", "")
        event_manager = self.event_managers.get(udn)
        if not event_manager:
            return web.Response(status=404)

        sid = request.headers.get("SID", "")
        if sid and event_manager.unsubscribe(sid):
            return web.Response(status=200)
        return web.Response(status=412)

    @staticmethod
    def _parse_timeout(timeout_header: str) -> int:
        """解析 TIMEOUT header (e.g., 'Second-1800')，封顶 1800 秒"""
        if timeout_header.startswith("Second-"):
            try:
                t = int(timeout_header[7:])
                if t > 0:
                    return min(t, _MAX_SUBSCRIBE_TIMEOUT)
            except ValueError:
                pass
        return _MAX_SUBSCRIBE_TIMEOUT
