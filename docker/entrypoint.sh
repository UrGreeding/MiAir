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

    # 前台模式丢后台，失败原因留在 /tmp/avahi.log（--daemonize 时报错进 syslog，看不到）。
    # 套一层子 shell：它马上退出，avahi 挂到 1 号进程 tini 名下，退出了由 tini 收；
    # 不套的话下面 exec 成 python 后它是 python 的子进程，被 MiAir 重启 avahi 时杀掉就成了僵尸
    ( avahi-daemon --no-chroot --no-drop-root >/tmp/avahi.log 2>&1 & )
    i=0
    while [ $i -lt 20 ] && ! avahi-daemon --check >/dev/null 2>&1; do sleep 0.25; i=$((i + 1)); done
    if avahi-daemon --check >/dev/null 2>&1; then
        echo "[entrypoint] avahi-daemon 已启动"
    else
        echo "[entrypoint] avahi-daemon 启动失败，AirPlay 2 在手机上会搜不到："
        sed 's/^/[entrypoint]   /' /tmp/avahi.log | head -n 6
    fi

    if command -v nqptp >/dev/null 2>&1; then
        ( nqptp >/tmp/nqptp.log 2>&1 & )       # 同上，挂到 tini 名下
        sleep 0.5
        if grep -qx nqptp /proc/[0-9]*/comm 2>/dev/null; then
            echo "[entrypoint] nqptp 已启动"
        else
            echo "[entrypoint] nqptp 启动失败（UDP 319/320 被占用？）："
            sed 's/^/[entrypoint]   /' /tmp/nqptp.log | head -n 4
        fi
    fi
fi

# 编译缓存（.pyc）镜像里已经预编译好了，直接用（换了镜像第一次启动也不用重编）。
# 以前放在配置目录 conf/.pycache，现在用不上了，删掉
rm -rf "$CONF/.pycache"

exec python /app/miair.py --conf-path "$CONF"
