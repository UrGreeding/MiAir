# MiAir - 为小爱音箱添加 DLNA 与 AirPlay 支持

## 引用以下开源项目代码 由衷感谢

**[XiaoMusic](https://github.com/hanxi/xiaomusic "XiaoMusic")** &ensp; **[AirPlay2 Receiver](https://github.com/openairplay/airplay2-receiver "AirPlay2 Receiver")** &ensp; **[MaCast](https://github.com/xfangfang/Macast "MaCast")**

## 本 fork（UrGreeding/MiAir）的改动

- **AirPlay 卡顿**：迟到的包不再丢掉，只给真正丢了的包补静音，缓冲加大（模拟丢 10% 的包也不断音）。
- **AirPlay 2**：镜像里带 shairport-sync（AirPlay 2）+ nqptp，iPhone 看视频（B 站等）投声音时声画同步；
  网页「AirPlay」里能切回内置 AirPlay 1，还能调「声音提前量」抵掉音箱拉流的缓冲。需要 host 网络、UDP 319/320 空着。
- **扫码登录**：账号弹窗里用米家 App 扫码，不用再去浏览器里抠 Cookie。
- **DLNA 投视频**：B 站等投来的视频地址只取声音播放。
- **精简镜像**：只编用得到的 ffmpeg 组件，arm64 镜像下载约 56MB。推送 main 自动在 GitHub Actions 编译（ghcr.io/urgreeding/miair）。
- 可选固定端口：环境变量 `MIAIR_AIRPLAY_PORT_BASE`（如 5010，第 i 台音箱用 base+10i 起的几个端口）。
- 排查用：环境变量 `MIAIR_SHAIRPORT_VERBOSITY`（0–3，默认 0）打开 shairport-sync 自己的日志，2 能看到冲掉旧数据、暂停 / 继续、缺包补静音。
- 暂停后继续（`pres`）会重新开始播放；因为 30 秒没声音结束的会话，再有声音会自动接上（`pend` 之后的不算）。
- 代码结构（2026-12 整理）：`airplay/server.py` 只留启动 / 停止，RTSP 指令在 `rtsp_handler.py`、收包解码在 `rtp_receiver.py`、
  重排 / 节奏 / 对时在 `rtp.py`、端口在 `ports.py`；`dlna/device_server.py` 拆成 `media_proxy.py`、`transcode.py`、`audio_seek.py`、
  `upnp_handlers.py`、`speaker_sync.py`（都是 mixin，方法原样搬）；网页拆成 `index.html` / `app.css` / `app.js`。删掉了加载不到的旧模块。
- 性能：`tests/perf_e2e.sh` + `tests/e2e_airplay.py --puller proc --sample` 量服务端 CPU；编译缓存写在配置目录 `.pycache`。
- **网页登录**：环境变量 `MIAIR_ADMIN_USER`（默认 admin）/ `MIAIR_ADMIN_PASSWORD` 设了密码就要先登录，连错 5 次锁 2 分钟，改密码后旧登录失效；不设密码和以前一样不用登录。
- **AirPlay 2 提前量**限制在 -0.5～0 秒：B 站等视频 App 只比画面提前约 0.7 秒发声音，提前更多会被整块扔掉、完全没声音。
- **卡一下不再越拖越晚**：音箱连着却卡住时，积压超过 0.5 秒就扔掉旧的、只留 0.2 秒；发送缓存也定小（原来能自己涨到几 MB）。音箱重连时新连接接手，旧连接不再把新的一起掐断。
- 开了“跟随设备当前音量”时，开始播放 / 切歌头 3 秒 iPhone 发来的音量（它记着的旧值）不用，音箱保持原来的音量。
- Docker 部署不支持网页里的在线更新（会拿上游源码覆盖），换新镜像即可。

## 快速开始
## Windows
*确保设备已安装 Python 3.12+*

前往Release页面下载最新版本\
进入项目目录，使用终端执行
```python
python miair.py
```
程序将自动安装相关依赖库，请确保网络畅通\
安装完成后访问 `http://主机IP:8300` 即可打开 Web 管理界面。

## Docker (Thanks @SyunSS)

支持平台：Linux / OpenWrt / macOS

### 使用脚本部署
```bash
# 安装 Git
opkg update
opkg install git
opkg install git-http

# 克隆项目
rm -rf MiAir # 如果是更新，需要清理旧的部署目录
git clone https://github.com/KiriChen-Wind/MiAir.git
cd MiAir

# 赋予权限并运行安装脚本
chmod +x deploy.sh manage.sh
./deploy.sh
```

安装完成后访问 `http://容器宿主机IP:8300` 即可打开 Web 管理界面。
请确保容器网络为Host。\
请确保 Docker 容器重启策略设定为 Unless Stopped。\
部分情况下，修改配置后容器可能无法自动重启，请手动重启容器。


### Docker 相关命令
```bash
docker logs -f miair     # 查看日志
docker stop miair        # 停止
docker start miair       # 启动
docker restart miair     # 重启
```

## 我们
**[需要帮助&交流&测试版本发布](https://qun.qq.com/universal-share/share?ac=1&authKey=1zXhx2zxgw9GG2mkecypT9clD7q0B3W3l4K0D4fQirmpDWakz0Oy2BI3ocDrgzbh&busi_data=eyJncm91cENvZGUiOiI3NDEyNjcyOTgiLCJ0b2tlbiI6InYwbitXQTF5cE9MaUJCR0hMUk03OWV0WkFoMThxbjJRaWI4dHVlbUpGdW5OdEZBVEpXMXF0T1dQUnRmRXRzYVgiLCJ1aW4iOiIxODQxOTM4MDQwIn0%3D&data=_OrA-eASJMwYwx-Uj-BReC1Xh3zGAdkn8CQskbEsQ5S66bhqvvO6dJ-QrSlRl-Ks00l5XDw1FANE8Um0w5yB8Q&svctype=4&tempid=h5_group_info "需要帮助&交流&测试版本发布")**

## 后续 可能 添加的功能

- ~~支持 Docker 部署~~ ✅ 已支持
- 支持 OpenWrt 部署
- ~~支持 MacOS 部署~~
- ......


[![preview](https://raw.githubusercontent.com/KiriChen-Wind/MiAir/main/preview.png "preview")](https://raw.githubusercontent.com/KiriChen-Wind/MiAir/main/preview.png "preview")
