#!/bin/sh
# 容器入口：
#   1. 没有配置文件就从示例复制一份
#   2. 拉起 dbus + avahi-daemon（shairport-sync 的 AirPlay 2 广播要用）
#   3. 拉起 nqptp（AirPlay 2 对时，独占 UDP 319/320）
#   4. exec 启动 MiAir
# 2、3 失败都不阻断启动：MiAir 发现没有 AirPlay 2 条件会退回内置 AirPlay 1，DLNA 照常用。
#
# 网页里保存设置时 MiAir 会退出进程，靠 Docker 的 restart 策略重启容器；容器文件系统还是同一个，
# 上一轮留下的 pid / socket 文件会让 dbus、avahi 以为自己还在跑而拒绝启动，所以先清掉。

CONF=/app/conf
[ -f "$CONF/config.json" ] || cp /app/config-example.json "$CONF/config.json"
[ -f "$CONF/.env" ] || cp /app/.env.example "$CONF/.env"

if [ "${MIAIR_AIRPLAY2:-1}" = "1" ] && command -v shairport-sync >/dev/null 2>&1; then
    rm -f /run/dbus/pid /run/dbus/system_bus_socket /run/avahi-daemon/pid /run/avahi-daemon/socket
    mkdir -p /run/dbus /run/avahi-daemon /var/lib/dbus
    [ -s /var/lib/dbus/machine-id ] || dbus-uuidgen > /var/lib/dbus/machine-id 2>/dev/null

    if dbus-daemon --system --fork 2>/tmp/dbus.err; then
        echo "[entrypoint] dbus 已启动"
    else
        echo "[entrypoint] dbus 启动失败：$(head -n 2 /tmp/dbus.err | tr '\n' ' ')"
    fi

    # 前台模式丢后台，失败原因留在 /tmp/avahi.log（--daemonize 时报错进 syslog，看不到）
    avahi-daemon --no-chroot --no-drop-root >/tmp/avahi.log 2>&1 &
    i=0
    while [ $i -lt 20 ] && ! avahi-daemon --check >/dev/null 2>&1; do sleep 0.25; i=$((i + 1)); done
    if avahi-daemon --check >/dev/null 2>&1; then
        echo "[entrypoint] avahi-daemon 已启动"
    else
        echo "[entrypoint] avahi-daemon 启动失败，AirPlay 2 在手机上会搜不到："
        sed 's/^/[entrypoint]   /' /tmp/avahi.log | head -n 6
    fi

    if command -v nqptp >/dev/null 2>&1; then
        nqptp >/tmp/nqptp.log 2>&1 &
        sleep 0.5
        if kill -0 $! 2>/dev/null; then
            echo "[entrypoint] nqptp 已启动"
        else
            echo "[entrypoint] nqptp 启动失败（UDP 319/320 被占用？）："
            sed 's/^/[entrypoint]   /' /tmp/nqptp.log | head -n 4
        fi
    fi
fi

# 编译缓存放到配置目录（映射在宿主上，重启、换镜像都还在）：镜像里不带 .pyc 省空间，
# 不缓存的话每次启动都要重新编译，.10 上要多花 6 秒多 CPU。换了镜像源文件变了会自动重编。
export PYTHONPYCACHEPREFIX="${MIAIR_PYCACHE:-$CONF/.pycache}"
unset PYTHONDONTWRITEBYTECODE

exec python /app/miair.py --conf-path "$CONF"
