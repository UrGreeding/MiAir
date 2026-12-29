"""Web 管理界面 API"""

import hashlib
import logging
import os
import sys
import tarfile
import tempfile
import urllib.request
import urllib.error

from aiohttp import web

import asyncio

from miair.config import Config, clamp_airplay2_offset, parse_int, parse_port
from miair.web.login import WebLogin
from miair.const import VERSION


log = logging.getLogger("miair")


# passToken 在返回给前端时使用的完整脱敏占位符（不是真实凭据）
MASKED_TOKEN = "********"


SPEAKER_NAME_MAX = 20   # 字；再加上 63 字节的限制（AirPlay 用 mDNS 广播名字，一段最多 63 字节）


def check_speaker_name(raw):
    """音箱名字：去掉首尾空格，不能空，最多 20 个字、63 字节。返回 (名字, 错误)。"""
    name = raw.strip() if isinstance(raw, str) else ""
    if not name:
        return "", "音箱名字不能空"
    if len(name) > SPEAKER_NAME_MAX or len(name.encode("utf-8")) > 63:
        return "", f"音箱名字太长了（最多 {SPEAKER_NAME_MAX} 个字）：{name[:SPEAKER_NAME_MAX]}…"
    return name, None


def _mask_value(key: str, value: str) -> str:
    """按字段生成脱敏后的展示值。

    - passToken: 完整敏感凭据，全部替换为占位符；
    - userId: 仅为账号标识，保留最后 3 位明文，其余用 * 覆盖（如 *****238），
      便于用户确认当前账号又不暴露完整 ID。
    其它字段保持原样。
    """
    if not value:
        return value
    if key == "passToken" or any(w in key.lower() for w in ("token", "security", "ssecurity")):
        return MASKED_TOKEN
    if key == "userId":
        if len(value) <= 3:
            return MASKED_TOKEN
        return MASKED_TOKEN + value[-3:]
    return value


def _mask_cookie(cookie: str) -> str:
    """对通过 /api/setting 返回给前端的 cookie 进行脱敏，隐藏 passToken 与 userId 的敏感部分。"""
    if not cookie:
        return cookie
    parts = []
    for item in cookie.split(";"):
        stripped = item.strip()
        if not stripped:
            continue
        if "=" in stripped:
            key, value = stripped.split("=", 1)
            key = key.strip()
            parts.append(f"{key}={_mask_value(key, value.strip())}")
            continue
        parts.append(stripped)
    return "; ".join(parts)


def _mask_key(key: str) -> str:
    """Bark 设备 Key 只给网页看最后 4 位（拿到 Key 就能往手机推消息）"""
    if not key:
        return ""
    return MASKED_TOKEN + key[-4:] if len(key) > 4 else MASKED_TOKEN


def _unmask_key(new_key: str, current_key: str) -> str:
    """网页回写的还是打码的（没改）就用原来的"""
    new_key = (new_key or "").strip()
    return current_key if MASKED_TOKEN in new_key else new_key


def masked_key_edited(new_key, current_key: str) -> bool:
    """在打码的那串后面接着粘贴了新 Key（“********abcdNEW…”）：以前当成没改，悄悄用旧的，
    网页还说“已保存”。只有和发给网页的打码值一模一样才算没改"""
    if not isinstance(new_key, str):
        return False
    new_key = new_key.strip()
    if MASKED_TOKEN not in new_key or new_key == _mask_key(current_key):
        return False
    # 只是打码值本身（另一个标签页刚改过 Key，这页还显示旧的后 4 位）：当没改，不拒
    rest = new_key.split(MASKED_TOKEN, 1)
    return not (rest[0] == "" and len(rest[1]) <= 4)


def _download_and_extract(url: str, app_dir: str) -> None:
    """一键更新：下载源码包解压到程序目录（在线程里跑）"""
    import shutil
    tmp_file = tempfile.NamedTemporaryFile(delete=False, suffix=".tar.gz")
    try:
        log.info(f"正在下载更新: {url}")
        with urllib.request.urlopen(url, timeout=60) as resp:
            shutil.copyfileobj(resp, tmp_file)
        tmp_file.close()
        log.info("正在解压更新...")
        root = os.path.realpath(app_dir)
        with tarfile.open(tmp_file.name, "r:gz") as tar:
            members = tar.getmembers()
            prefix = members[0].name.split("/")[0] + "/"
            for member in members:
                if not member.name.startswith(prefix):
                    continue
                name = member.name[len(prefix):]
                if not name:
                    continue
                target = os.path.realpath(os.path.join(app_dir, name))
                if target != root and not target.startswith(root + os.sep):
                    raise ValueError(f"压缩包里的路径跑出了程序目录: {member.name}")
                if member.isdir():
                    os.makedirs(target, exist_ok=True)
                elif member.isfile():
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    src = tar.extractfile(member)
                    if src:
                        with open(target, "wb") as dst:
                            shutil.copyfileobj(src, dst)
        log.info("更新下载并解压完成")
    finally:
        try:
            tmp_file.close()
        except OSError:
            pass
        try:
            os.unlink(tmp_file.name)
        except OSError:
            pass


def _unmask_cookie(new_cookie: str, current_cookie: str) -> str:
    """将前端回写的 cookie 还原为真实值。

    脱敏值中一定含有 `*`（passToken/userId 的真实值不含 `*`）。若某字段回写值仍带
    `*`（用户未修改），则用当前已存储的真实值替换，避免脱敏值被写坏凭据；用户填入
    的新值不含 `*`，按原样保存。
    """
    if not new_cookie or MASKED_TOKEN not in new_cookie:
        return new_cookie

    # 解析当前存储的真实值
    current = {}
    for item in (current_cookie or "").split(";"):
        item = item.strip()
        if "=" in item:
            k, v = item.split("=", 1)
            current[k.strip()] = v.strip()

    parts = []
    for item in new_cookie.split(";"):
        stripped = item.strip()
        if not stripped:
            continue
        if "=" in stripped:
            key, value = stripped.split("=", 1)
            key = key.strip()
            value = value.strip()
            if MASKED_TOKEN in value and current.get(key):
                parts.append(f"{key}={current[key]}")
                continue
            parts.append(f"{key}={value}")
            continue
        parts.append(stripped)
    return "; ".join(parts)


def _mask_devices(device_list, required_fields=['miotDID','hardware','name']):
    """按白名单裁剪设备信息，仅保留 required_fields 指定的字段。

    Args:
        device_list: 单个设备 dict，或设备 dict 组成的列表。
        required_fields: 需要保留的字段名列表，支持用点号表示嵌套路径
            （如 "capabilities.multiroom_music"）。

    Returns:
        仅含指定字段、并保持原嵌套结构的设备。设备中不存在的字段会被跳过。
        输入为列表时返回列表，输入为单个 dict 时返回单个 dict。
    """
    single = not isinstance(device_list, list)
    devices = [device_list] if single else device_list

    _MISSING = object()
    result = []
    for device in devices:
        masked = {}
        for field in required_fields:
            keys = field.split(".")

            # 沿路径逐级取值，任一级缺失或非 dict 则跳过该字段
            value = device
            for k in keys:
                if isinstance(value, dict) and k in value:
                    value = value[k]
                else:
                    value = _MISSING
                    break
            if value is _MISSING:
                continue

            # 沿路径逐级写入，重建嵌套结构
            target = masked
            for k in keys[:-1]:
                nested = target.get(k)
                if not isinstance(nested, dict):
                    nested = {}
                    target[k] = nested
                target = nested
            target[keys[-1]] = value

        result.append(masked)

    return result[0] if single else result


def _is_docker():
    """检测是否在 Docker 容器中运行"""
    # 1. 环境变量显式指定（最可靠）
    if os.environ.get("MIAIR_DOCKER"):
        return True
    # 2. Docker 会在容器根目录创建 .dockerenv 文件
    if os.path.exists("/.dockerenv"):
        return True
    # 3. 检查 cgroup（兼容 cgroup v1 和 v2）
    try:
        with open('/proc/1/cgroup', 'r') as f:
            content = f.read()
            return any(k in content for k in ('docker', 'containerd', 'kubepods'))
    except Exception:
        pass
    # 4. 检查 /proc/self/mountinfo 中的 overlay/docker 挂载
    try:
        with open('/proc/self/mountinfo', 'r') as f:
            content = f.read()
            return 'docker' in content or '/docker/' in content
    except Exception:
        pass
    return False


def _get_app_dir():
    """获取应用根目录（miair 包的上级目录）"""
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _airplay2_available() -> bool:
    try:
        from miair.airplay.shairport import shairport_available
        return shairport_available()
    except Exception:
        return False


_shutdown_hook = None        # MiAir.stop：重启进程前先正常关一遍
_restarting = False
_graceful_task = None        # 留着引用，免得任务半路被回收


def set_shutdown_hook(fn):
    global _shutdown_hook
    _shutdown_hook = fn


def _restart_process():
    """重启当前 Python 进程。在事件循环里时先正常关一遍（最多 15 秒）：以前直接退出，
    监控最近几分钟的数据（含触发自动重启的那些出错事件）没写盘，正在放的音箱也报“播放失败”"""
    global _restarting, _graceful_task
    if _restarting:
        return
    _restarting = True
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None and _shutdown_hook is not None:
        async def graceful():
            try:
                await asyncio.wait_for(_shutdown_hook(), timeout=15.0)
            except BaseException as e:      # 关不干净也照样重启
                log.warning(f"重启前正常关闭没做完: {e!r}")
            _restart_now()
        _graceful_task = loop.create_task(graceful())
        return
    _restart_now()


def _restart_now():
    log.info(f"重启进程: {sys.executable} {sys.argv}")
    
    # 检测是否在 Docker 容器中
    if _is_docker():
        # Docker 环境下，直接退出进程
        # Docker 容器已设置 restart=unless-stopped，会自动重启
        log.info("在 Docker 环境中，退出进程，Docker 会自动重启容器")
        # 使用 exit code 0，unless-stopped 策略下任何退出都会重启
        os._exit(0)
    elif sys.platform == "win32":
        # Windows 上 os.execv 行为不同，使用 subprocess 重启
        import subprocess
        subprocess.Popen([sys.executable] + sys.argv)
        os._exit(0)
    else:
        os.execv(sys.executable, [sys.executable] + sys.argv)


_STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
_index_cache: tuple[float, str] | None = None


def _render_index() -> str | None:
    """index.html 里的 __ASSET_VER__ 换成 app.css + app.js + monitor.js 内容的哈希；文件没改就用缓存"""
    global _index_cache
    paths = [os.path.join(_STATIC_DIR, n) for n in ("index.html", "app.css", "app.js", "monitor.js")]
    try:
        stamp = max(os.path.getmtime(p) for p in paths)
    except OSError:
        return None
    if _index_cache and _index_cache[0] == stamp:
        return _index_cache[1]
    h = hashlib.sha1()
    for p in paths[1:]:
        with open(p, "rb") as f:
            h.update(f.read())
    with open(paths[0], encoding="utf-8") as f:
        html = f.read().replace("__ASSET_VER__", h.hexdigest()[:10])
    _index_cache = (stamp, html)
    return html


def create_web_app(config: Config, app_instance, login: WebLogin | None = None) -> web.Application:
    """创建 Web 管理应用"""
    web_app = web.Application()
    login = login or WebLogin(config.conf_path)
    login.setup(web_app)

    async def handle_index(request):
        """主页：CSS / JS 地址带上内容版本号，换了镜像浏览器就会重新拉，不用旧缓存"""
        html = _render_index()
        if html is None:
            return web.Response(text="MiAir Web UI", content_type="text/html")
        return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-cache"})

    async def handle_get_setting(request):
        """获取当前设置和设备列表 (类似 xiaomusic /getsetting)"""
        need_device_list = request.query.get("need_device_list", "false") == "true"

        data = {
            "version": VERSION,
            "hostname": config.hostname,
            "dlna_port": config.dlna_port,
            "web_port": config.web_port,
            "proxy_enabled": config.proxy_enabled,
            "auto_play_on_set_uri": config.auto_play_on_set_uri,
            "mi_did": config.mi_did,
            "has_account": bool(config.account or config.cookie),
            "cookie": _mask_cookie(config.cookie),
            "dlna_running": app_instance.dlna_running,
            "renderers_count": len(app_instance.renderers),
            # 实验性功能
            "auto_resume_on_interrupt": config.auto_resume_on_interrupt,
            "resume_delay_seconds": config.resume_delay_seconds,
            "default_volume": config.default_volume,
            "follow_device_volume": config.follow_device_volume,
            "auto_restart": config.auto_restart,
            "airplay_mode": config.airplay_mode,
            "airplay2_latency_offset": config.airplay2_latency_offset,
            "airplay2_available": _airplay2_available(),
            "bark_enabled": config.bark_enabled,
            "bark_server": config.bark_server,
            "bark_key": _mask_key(config.bark_key),
            "in_docker": _is_docker(),
            "login_enabled": login.enabled,
            "login_user": login.user if login.enabled else "",
            "login_source": login.source,          # web=网页上改过 env=.env 里的 none=没设密码
        }

        # 返回已配置的 speakers 信息
        speakers_info = {}
        for did in config.get_did_list():
            speaker = config.get_speaker(did)
            speakers_info[did] = {
                "did": did,
                "name": speaker.name,
                "dlna_name": speaker.get_dlna_name(),
                "hardware": speaker.hardware,
                "enabled": speaker.enabled,
                "compatibility_mode": speaker.is_compatibility_mode(),
            }
        data["speakers"] = speakers_info

        from miair.const import NEED_USE_PLAY_MUSIC_API
        data["need_use_play_music_api"] = NEED_USE_PLAY_MUSIC_API

        if need_device_list:
            device_list = await app_instance.get_all_devices()
            data["device_list"] = _mask_devices(device_list)

        return web.json_response(data)

    async def handle_save_setting(request):
        """保存设置 (账号、密码、cookie、选中的设备)"""
        try:
            data = await request.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return web.json_response({"ok": False, "error": "设置格式不对"}, status=400)
        # 格式先全部查完再改：以前 speakers 不对时在账号、端口已经改进内存后才 500，
        # 没存盘，下一次保存把这半截改动一起写进去
        if "speakers" in data and not (isinstance(data["speakers"], dict) and
                                       all(isinstance(v, dict) for v in data["speakers"].values())):
            return web.json_response({"ok": False, "error": "设置格式不对"}, status=400)
        if masked_key_edited(data.get("bark_key"), config.bark_key):
            return web.json_response({"ok": False, "error": "Bark Key 要先清空再填新的"}, status=400)

        # 数字项先全部校验，有一个不合法就整个不存（以前空端口会存成 null，重启后 DLNA 永久坏掉）
        nums = {}
        for key, label, lo, hi in (("dlna_port", "DLNA 端口", 1, 65535),
                                   ("web_port", "网页端口", 1, 65535),
                                   ("resume_delay_seconds", "续播等待秒数", None, None),
                                   ("default_volume", "开始播放时的音量", None, None)):
            if key not in data:
                continue
            v = parse_port(data[key]) if lo else parse_int(data[key], -10**9, 10**9)
            if v is None:
                rng = f"{lo}-{hi} 的整数" if lo else "整数"
                return web.json_response({"ok": False, "error": f"{label}要填 {rng}"}, status=400)
            nums[key] = v

        # 音箱名字也先校验：手机上 AirPlay / DLNA 看到的就是它，太长广播不出去（mDNS 名字最多 63 字节）
        # 只管选中的、以前存过的音箱：账号里没选的音箱名字是小米云给的，可能很长，
        # 以前也拿来检查，一台超过 20 个字就怎么都保存不了
        names = {}
        sel = data.get("mi_did", config.mi_did)
        selected = {d.strip() for d in sel.split(",") if d.strip()} if isinstance(sel, str) else set()
        for did, sd in (data.get("speakers") or {}).items():
            if did not in selected and did not in config.speakers:
                continue
            if "dlna_name" in sd:
                cur = config.get_speaker(did)
                # 网页上显示的是 get_dlna_name()（没起名时是小米云给的名字），跟它比才知道改没改
                if did not in selected and sd["dlna_name"] in (cur.dlna_name, cur.get_dlna_name()):
                    continue                      # 没选、名字也没改：不查
                name, err = check_speaker_name(sd["dlna_name"])
                if err:
                    return web.json_response({"ok": False, "error": err}, status=400)
                names[did] = name

        # 更新账号信息
        if "account" in data:
            config.account = data["account"]
        if "password" in data:
            config.password = data["password"]
        if "cookie" in data:
            # 若前端回写的是脱敏占位符（未修改 passToken等），还原为已存储的真实值
            config.cookie = _unmask_cookie(data["cookie"], config.cookie)

        # 更新设备选择
        if "mi_did" in data:
            config.mi_did = data["mi_did"]

        # 更新其他配置
        if "auto_play_on_set_uri" in data:
            config.auto_play_on_set_uri = data["auto_play_on_set_uri"]

        # 更新端口配置
        if "dlna_port" in nums:
            config.dlna_port = nums["dlna_port"]
        if "web_port" in nums:
            config.web_port = nums["web_port"]

        # 更新实验性功能配置
        if "auto_resume_on_interrupt" in data:
            config.auto_resume_on_interrupt = data["auto_resume_on_interrupt"]
        if "resume_delay_seconds" in nums:
            config.resume_delay_seconds = max(1, min(15, nums["resume_delay_seconds"]))
        if "default_volume" in nums:
            config.default_volume = max(1, min(100, nums["default_volume"]))
        if "follow_device_volume" in data:
            config.follow_device_volume = data["follow_device_volume"]
        if "auto_restart" in data:
            config.auto_restart = data["auto_restart"]
        if data.get("airplay_mode") in ("auto", "ap2", "ap1"):
            config.airplay_mode = data["airplay_mode"]
        if "airplay2_latency_offset" in data:
            config.airplay2_latency_offset = clamp_airplay2_offset(data["airplay2_latency_offset"])
        if "bark_enabled" in data:
            config.bark_enabled = bool(data["bark_enabled"])
        if isinstance(data.get("bark_server"), str):
            config.bark_server = data["bark_server"].strip()[:200] or "https://api.day.app"
        if isinstance(data.get("bark_key"), str):
            config.bark_key = _unmask_key(data["bark_key"], config.bark_key)[:200]

        # 更新 speaker 名称和兼容模式
        if "speakers" in data:
            for did, speaker_data in data["speakers"].items():
                if did not in selected and did not in config.speakers:
                    continue                      # 没选过的音箱不建记录
                speaker = config.get_speaker(did)
                if did in names:
                    speaker.dlna_name = names[did]
                if "compatibility_mode" in speaker_data:
                    speaker.compatibility_mode = speaker_data["compatibility_mode"]

        config.save()

        # 改了网页端口才要整个程序重启；改了音箱、名字、账号、DLNA 端口、AirPlay 设置只在后台重启服务；
        # 其它设置程序用到时才读，保存后马上生效。以前每次保存都让整个容器重启（十几秒，正在放的会断）
        running_port = getattr(app_instance, "_running_web_port", None)
        if hasattr(app_instance, "request_restart_services") and running_port in (None, config.web_port):
            need = (app_instance.needs_restart() if hasattr(app_instance, "needs_restart")
                    else app_instance.restart_key() != getattr(app_instance, "_applied_key", None))
            if not need:
                return web.json_response({"ok": True, "restart": False, "message": "已保存，马上生效"})
            app_instance.restarting = True       # 网页马上就能看到“正在重启”
            app_instance.request_restart_services()
            return web.json_response({"ok": True, "restart": "services",
                                      "message": "已保存，正在后台重启服务"})

        # 先返回响应，然后重启进程
        resp = web.json_response({"ok": True, "restart": True, "web_port": config.web_port,
                                  "message": "配置已保存，正在重启..."})
        await resp.prepare(request)
        await resp.write_eof()

        # 安排进程重启
        log.info("配置已保存，正在重启进程...")
        asyncio.get_running_loop().call_soon(_restart_process)
        return resp

    async def handle_restart_services(request):
        """网页上点“重启服务”：设置没变也在后台把 DLNA / AirPlay 重新起一遍（网页不动、不重启容器）"""
        should_run = getattr(app_instance, "_should_run", None)
        if should_run is not None and not should_run():
            return web.json_response({"ok": False, "error": "还没登录小米账号或没选音箱，没有服务可以重启"})
        app_instance.restarting = True       # 网页马上就能看到“正在重启”
        app_instance.request_restart_services(force=True)
        return web.json_response({"ok": True, "restart": "services", "message": "正在后台重启服务"})

    async def handle_get_devices(request):
        """获取小米账号下所有设备列表"""
        if not config.cookie:
            return web.json_response(
                {"error": "请先配置 Cookie"}, status=400
            )

        try:
            devices = await app_instance.get_all_devices()
            if not devices and not app_instance.auth.is_logged_in():
                return web.json_response({
                    "devices": [],
                    "error": "登录失败，请检查账号密码或尝试使用 Cookie 登录"
                })
            return web.json_response({"devices": _mask_devices(devices)})
        except Exception as e:
            return web.json_response(
                {"error": f"获取设备列表失败: {e}"}, status=500
            )

    async def handle_get_speakers(request):
        """获取当前运行中的渲染器状态"""
        speakers_info = []
        for did, controller in app_instance.speaker_manager.controllers.items():
            speaker = controller.speaker
            renderer = app_instance.get_renderer_by_did(did)
            # 获取 DLNA 状态
            transport_state = renderer.transport_state if renderer else "UNKNOWN"
            current_uri = renderer.current_uri if renderer else ""
            
            # 获取 AirPlay 状态
            airplay_active = False
            airplay_client = ""
            airplay_source = ""
            if app_instance.airplay_manager:
                sap = app_instance.airplay_manager.speaker_airplays.get(did)
                if sap and sap.airplay_server:
                    if sap.airplay_server.is_playing:
                        airplay_active = True
                        airplay_client = sap.airplay_server.client_name
                        airplay_source = getattr(sap.airplay_server, "source_label", lambda: "")()

            speakers_info.append({
                "did": did,
                "name": speaker.name,
                "dlna_name": speaker.get_dlna_name(),
                "hardware": speaker.hardware,
                "enabled": speaker.enabled,
                "udn": speaker.udn,
                "transport_state": transport_state,
                "current_uri": current_uri,
                "airplay_active": airplay_active,
                "airplay_client": airplay_client,
                "airplay_source": airplay_source,
            })
        return web.json_response(speakers_info)

    async def handle_rename_speaker(request):
        """重命名音箱的 DLNA 名称"""
        did = request.match_info["did"]
        data = await request.json()
        new_name, err = check_speaker_name(data.get("dlna_name", ""))
        if err:
            return web.json_response({"error": err}, status=400)

        speaker = config.get_speaker(did)
        speaker.dlna_name = new_name
        config.save()
        
        # 更新对应的DLNA渲染器名称
        for udn, renderer in app_instance.renderers.items():
            if renderer.did == did:
                renderer.friendly_name = new_name
                log.info(f"已更新渲染器名称: {new_name} (did={did})")
                break
        
        return web.json_response({"ok": True, "dlna_name": new_name})

    async def handle_status(request):
        """系统状态"""
        return web.json_response({
            "version": VERSION,
            "dlna_running": app_instance.dlna_running,
            "renderers_count": len(app_instance.renderers),
            "restarting": bool(getattr(app_instance, "restarting", False)),
            "restart_error": str(getattr(app_instance, "last_restart_error", "") or ""),
            "hostname": config.hostname,
            "dlna_port": config.dlna_port,
            "web_port": config.web_port,
        })

    async def handle_bark_test(request):
        """发一条测试通知：用网页上现在填的（还没保存也行），Key 没改就用存着的"""
        try:
            data = await request.json()
        except Exception:
            data = {}
        server = str(data.get("bark_server") or config.bark_server or "").strip()
        key = _unmask_key(str(data.get("bark_key") or ""), config.bark_key)
        from miair.notify import send_bark
        ok, msg = await asyncio.to_thread(send_bark, server, key, "miair · 测试通知",
                                          "能收到这条，说明 Bark 通知设置好了")
        return web.json_response({"ok": ok, "message": msg})

    async def handle_monitor(request):
        """运行监控：内存曲线、播放时段、重启 / 卡顿等事件"""
        mon = getattr(app_instance, "monitor", None)
        if mon is None:
            return web.json_response({"ok": False, "error": "运行监控没开"}, status=503)
        try:
            hours = float(request.query.get("hours", "24"))
        except ValueError:
            hours = 24.0
        hours = min(72.0, max(1.0, hours))
        from miair.airplay.shairport import MEM_RESTART_MB
        brief = request.query.get("brief") == "1"
        return web.json_response(mon.report(hours, MEM_RESTART_MB, brief=brief))

    async def handle_execute_update(request):
        """执行一键更新：从 GitHub 下载最新代码覆盖后重启"""
        app_dir = _get_app_dir()
        in_docker = _is_docker()
        if in_docker:
            # 镜像是 fork 自己编的（精简 ffmpeg、shairport-sync 等）：拿上游源码盖进容器会丢掉修改，
            # 还会因为缺 pip 装不了依赖。Docker 部署一律换新镜像。
            return web.json_response(
                {"ok": False, "error": "Docker 部署不支持在线更新，请拉取新镜像后重建容器"},
                status=400,
            )
        url = "https://github.com/KiriChen-Wind/MiAir/archive/refs/heads/main.tar.gz"

        log.info(f"开始一键更新 (目录: {app_dir}, Docker: {in_docker})")

        try:
            # 下载、解压、写文件都在线程里做：以前直接在主循环里跑（下载还没设超时），
            # 下载那几十秒 AirPlay、DLNA 全停，GitHub 连不上时一直卡着
            await asyncio.to_thread(_download_and_extract, url, app_dir)
        except Exception as e:
            log.error(f"更新失败: {e}")
            return web.json_response(
                {"ok": False, "error": f"更新失败: {e}"},
                status=500,
            )

        # 更新完成后重启
        resp = web.json_response({"ok": True, "message": "更新完成，正在重启..."})
        await resp.prepare(request)
        await resp.write_eof()

        log.info("一键更新完成，正在重启进程...")
        asyncio.get_running_loop().call_soon(_restart_process)
        return resp

    # ---- 扫码登录（米家 App 扫码，流程同 miair-new）----
    from miair.qr_login import QRManager, CONFIRMED, EXPIRED, FAILED
    qr = QRManager()

    async def handle_qr_start(request):
        session = qr.start()
        try:
            code = await session.fetch_code()
        except Exception as e:
            await qr.finish(session.sid)
            return web.json_response({"ok": False, "error": f"获取二维码失败: {e}"}, status=502)
        if not code:
            await qr.finish(session.sid)
            return web.json_response({"ok": False, "error": "获取二维码失败，请稍后再试"}, status=502)
        return web.json_response({"ok": True, "sid": session.sid,
                                  "image": f"./api/qr/image?sid={session.sid}",
                                  "login_url": code.get("login_url", "")})

    async def handle_qr_image(request):
        session = qr.get(request.query.get("sid", ""))
        if not session:
            return web.Response(status=404, text="二维码已失效")
        try:
            data, ctype = await session.fetch_image()
        except Exception as e:
            return web.Response(status=502, text=str(e))
        return web.Response(body=data, content_type=ctype.split(";")[0],
                            headers={"Cache-Control": "no-store"})

    async def handle_qr_poll(request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        sid = str(body.get("sid", ""))
        session = qr.get(sid)
        if not session:
            return web.json_response({"state": EXPIRED, "message": "二维码已过期，请刷新"})
        result = await session.poll()
        if result.get("state") == CONFIRMED:
            config.cookie = session.cookie()
            config.save()
            await qr.finish(sid)
            if hasattr(app_instance, "request_restart_services"):
                # 换了账号：只在后台重新登录、重启服务，网页和容器都不用重启
                log.info("扫码登录成功，已保存凭据，在后台重启服务...")
                app_instance.restarting = True
                app_instance.request_restart_services()
                return web.json_response({"state": CONFIRMED, "restart": "services",
                                          "message": "登录成功，正在后台重启服务..."})
            log.info("扫码登录成功，已保存凭据，正在重启...")
            resp = web.json_response({"state": CONFIRMED, "message": "登录成功，正在重启..."})
            await resp.prepare(request)
            await resp.write_eof()
            asyncio.get_running_loop().call_later(0.5, _restart_process)
            return resp
        if result.get("state") in (EXPIRED, FAILED):
            await qr.finish(sid)
        return web.json_response(result)

    web_app.router.add_post("/api/qr/start", handle_qr_start)
    web_app.router.add_get("/api/qr/image", handle_qr_image)
    web_app.router.add_post("/api/qr/poll", handle_qr_poll)

    # 注册路由
    web_app.router.add_get("/", handle_index)
    web_app.router.add_get("/api/setting", handle_get_setting)
    web_app.router.add_post("/api/setting", handle_save_setting)
    web_app.router.add_post("/api/restart-services", handle_restart_services)
    web_app.router.add_get("/api/devices", handle_get_devices)
    web_app.router.add_get("/api/speakers", handle_get_speakers)
    web_app.router.add_post("/api/speakers/{did}/rename", handle_rename_speaker)
    web_app.router.add_get("/api/status", handle_status)
    web_app.router.add_get("/api/monitor", handle_monitor)
    web_app.router.add_post("/api/bark/test", handle_bark_test)
    web_app.router.add_post("/api/update", handle_execute_update)

    # 静态文件
    import os
    static_dir = os.path.join(os.path.dirname(__file__), "static")
    if os.path.exists(static_dir):
        web_app.router.add_static("/static", static_dir)

    return web_app
