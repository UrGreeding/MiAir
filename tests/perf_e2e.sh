#!/bin/sh
# 端到端 + CPU 对比（在 .10 宿主上跑，容器 host 网络）
# 用法: perf_e2e.sh <代码目录> <builtin|shairport> <丢包率> <标签> ["--puller proc --sample"]
#   <代码目录> 下要有 miair/ 和 tests/（比如 git archive 出来的某个版本）；需要宿主上
#   /tmp/atvenv（pyatv）和 /tmp/e2e/tone.wav（30 秒 440Hz）。完整日志存 /tmp/perf/log-<标签>.txt
# pyatv 当 iPhone 推 30 秒正弦波 → 被测代码 → 自己拉 WAV 流；顺带记 python / shairport 用掉的 CPU 秒数
CODE=$1; IMPL=$2; LOSS=$3; TAG=$4; EXTRA="$5"; PORT=5110
docker rm -f e2e >/dev/null 2>&1
docker run -d --name e2e --network host -v $CODE/miair:/app/miair -v $CODE/tests:/app/tests -v /tmp/e2e:/tmp/e2e -w /app --entrypoint sh miair:latest -c "
  mkdir -p /run/dbus /run/avahi-daemon /var/lib/dbus; dbus-uuidgen > /var/lib/dbus/machine-id
  dbus-daemon --system --fork; avahi-daemon --no-chroot --no-drop-root >/tmp/avahi.log 2>&1 &
  nqptp >/tmp/nqptp.log 2>&1 & sleep 1
  exec python tests/e2e_airplay.py $EXTRA --impl $IMPL --port $PORT --atvremote external --input /tmp/e2e/tone.wav --seconds 45" >/dev/null
rm -f /tmp/e2e/port; for i in $(seq 1 120); do [ -s /tmp/e2e/port ] && break; sleep 0.5; done; sleep 1
P=$(docker inspect -f '{{.State.Pid}}' e2e)
timeout 60 /tmp/atvenv/bin/atvremote --manual --address 127.0.0.1 --port $(cat /tmp/e2e/port) --protocol raop --id e2e --name e2e stream_file=/tmp/e2e/tone.wav > /tmp/e2e/sender.log 2>&1 &
RULE=""
if [ "$LOSS" != "0" ]; then
  RULE="INPUT -i lo -p udp -m length --length 300:65535 -m statistic --mode random --probability $LOSS -j DROP"
  iptables -I $RULE
fi
TCK=$(getconf CLK_TCK); PY=0; SP=0
while docker ps -q --filter name=^/e2e$ | grep -q .; do
  [ -r /proc/$P/stat ] && PY=$(awk '{print $14+$15}' /proc/$P/stat)
  for s in $(pgrep -P $P shairport-sync); do SP=$(awk '{print $14+$15}' /proc/$s/stat); done
  sleep 1
done
wait
[ -n "$RULE" ] && iptables -D $RULE
docker logs e2e > /tmp/perf/log-$TAG.txt 2>&1
docker logs e2e 2>&1 | grep -vE "zeroconf|Network is unreachable" | grep -E "结果|Error|error|Traceback|%  |== |s  |\[CPU\]" | tail -40 | sed "s/^/[$TAG] /"
echo "[$TAG] CPU：python $(echo "scale=2; $PY/$TCK" | bc) 秒，shairport $(echo "scale=2; $SP/$TCK" | bc) 秒"
grep -iE "error|exception" /tmp/e2e/sender.log | tail -3 | sed "s/^/[$TAG pyatv] /"
docker rm -f e2e >/dev/null 2>&1
