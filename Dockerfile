# 两段式构建（UrGreeding fork 精简版）
#   第一段 build：编一个只带 MiAir 用得到的功能的 ffmpeg（动态库），再让 PyAV 直接链接它
#                （PyAV 官方 wheel 自带一整套 ffmpeg，含一堆视频编解码，解开八十多 MB）；
#                Python 依赖装进 /opt/venv。
#   第二段：干净的 python:3.12-slim，只拷 ffmpeg 和 venv 进来，不带编译工具、pip。
# 原来直接 apt 装 Debian 全家桶 ffmpeg + libportaudio2 + dnsutils（后两个代码里没用到）。
#
# ffmpeg 只开 MiAir 用到的：
#   · PyAV 解 AirPlay 的 ALAC / AAC、重采样（swresample）；PyAV 链接时要 avfilter / avdevice / swscale 这几个库
#   · DLNA：读各种音频（mp3 / aac / m4a / flac / ogg / opus / wav / wma / ape …）和视频里的声音（mp4 / flv / mkv / ts / m3u8，-vn）、
#     http(s) 拉流、转 mp3（libmp3lame）/ wav、跳转时 -c copy 重新封装成 flac / mp3 / ogg / adts / wav / ipod(m4a) / asf(wma)
# 要加格式就在下面 --enable-decoder / --enable-demuxer / --enable-muxer 里加。组件名要和 ffmpeg 源码里的一致
# （写错会被静默跳过，比如 s16le 要写 pcm_s16le）。
#
# AirPlay 2：shairport-sync（--with-airplay-2，stdout 出 PCM 交给 MiAir 的直播流）+ nqptp（AirPlay 2 对时，
# 独占 UDP 319/320）。shairport 解码用的就是上面这份精简 ffmpeg。运行段要 avahi + dbus 做 mDNS 广播，
# 入口脚本 docker/entrypoint.sh 负责把它们和 nqptp 拉起来。运行库按 ldd 结果反查包名自动装，不手写包名。

ARG FFMPEG_VERSION=n7.1.1
ARG PYAV_VERSION=14.4.0
# 固定到测过的发布版本（以前跟 master/main，每周自动编译可能拿到两边不配套的开发代码）；升级时手动改
ARG SHAIRPORT_REF=5.9
ARG NQPTP_REF=1.2.9

FROM python:3.12-slim AS build
ARG FFMPEG_VERSION
ARG PYAV_VERSION
ARG SHAIRPORT_REF
ARG NQPTP_REF
RUN apt-get update && apt-get install -y --no-install-recommends \
        git ca-certificates build-essential pkg-config zlib1g-dev libmp3lame-dev libssl-dev \
        autoconf automake libtool xxd libpopt-dev libconfig-dev libavahi-client-dev \
        libplist-dev libplist-utils libsodium-dev libgcrypt20-dev uuid-dev \
    && rm -rf /var/lib/apt/lists/*

RUN git clone --depth 1 --branch "$FFMPEG_VERSION" https://github.com/FFmpeg/FFmpeg.git /src/ffmpeg \
    && cd /src/ffmpeg \
    && ./configure --prefix=/usr/local --enable-shared --disable-static \
        --enable-version3 --enable-openssl --enable-libmp3lame --enable-zlib \
        --disable-autodetect --enable-pthreads \
        --disable-everything --disable-programs --enable-ffmpeg \
        --disable-doc --disable-debug --disable-postproc \
        --enable-protocol=file,pipe,http,https,tls,tcp,httpproxy,hls,crypto,data \
        --enable-demuxer=aac,mp3,flac,ogg,wav,mov,matroska,flv,mpegts,hls,ape,asf,aiff,w64,wv,ac3,eac3,dts,amr,pcm_s16le,data \
        --enable-decoder=aac,aac_latm,alac,mp1,mp1float,mp2,mp2float,mp3,mp3float,flac,vorbis,opus,wavpack,ape,wmav1,wmav2,wmapro,ac3,eac3,dca,amrnb,amrwb,pcm_s16le,pcm_s16be,pcm_s24le,pcm_s24be,pcm_s32le,pcm_s32be,pcm_f32le,pcm_f32be,pcm_u8,pcm_alaw,pcm_mulaw \
        --enable-parser=aac,aac_latm,mpegaudio,flac,opus,vorbis,ac3,dca \
        --enable-bsf=aac_adtstoasc \
        --enable-encoder=libmp3lame,pcm_s16le,alac \
        --enable-muxer=mp3,pcm_s16le,wav,flac,ogg,adts,ipod,mp4,asf,null \
        --enable-indev=lavfi \
        --enable-filter=abuffer,abuffersink,aformat,anull,aresample,atrim,sine,anullsrc,volume \
        --enable-swresample \
    && make -j"$(nproc)" \
    && make install DESTDIR=/out \
    && make install && ldconfig \
    && rm -rf /src/ffmpeg /out/usr/local/share \
    && strip --strip-unneeded /out/usr/local/bin/* /out/usr/local/lib/*.so.*

# nqptp：AirPlay 2 的对时小程序
RUN git clone --depth 1 --branch "$NQPTP_REF" https://github.com/mikebrady/nqptp.git /src/nqptp \
    && cd /src/nqptp && autoreconf -fi && ./configure --prefix=/usr/local && make -j"$(nproc)" \
    && install -D -m 755 nqptp /out/usr/local/bin/nqptp \
    && rm -rf /src/nqptp

# shairport-sync（AirPlay 2）。型号补丁：上游写死 "ShairportSync"，改成读环境变量 SHAIRPORT_MODEL
RUN git clone --depth 1 --branch "$SHAIRPORT_REF" https://github.com/mikebrady/shairport-sync.git /src/sps \
    && cd /src/sps \
    && sed -i 's|config.model = x\?strdup("ShairportSync");|config.model = strdup(getenv("SHAIRPORT_MODEL") ? getenv("SHAIRPORT_MODEL") : "ShairportSync");|' shairport.c \
    && grep -q 'SHAIRPORT_MODEL' shairport.c \
    && autoreconf -fi \
    && PKG_CONFIG_PATH=/usr/local/lib/pkgconfig ./configure --prefix=/usr/local --sysconfdir=/etc \
        --with-airplay-2 --with-stdout --with-avahi --with-ssl=openssl --with-metadata \
    && make -j"$(nproc)" \
    && install -D -m 755 shairport-sync /out/usr/local/bin/shairport-sync \
    && strip --strip-unneeded /out/usr/local/bin/shairport-sync /out/usr/local/bin/nqptp \
    && rm -rf /src/sps

# 运行段要装的系统库：按 ldd 找出来的 .so 反查所属的包（两段同一个基础镜像，包名一致）
RUN for f in $(ldd /out/usr/local/bin/shairport-sync /out/usr/local/bin/nqptp | awk '/=> \//{print $3}' | sort -u); do \
        case "$f" in /usr/local/*) continue;; esac; \
        p=$(dpkg -S "$f" 2>/dev/null || dpkg -S "/usr$f" 2>/dev/null || dpkg -S "$(readlink -f "$f")" 2>/dev/null) \
            || { echo "找不到 $f 属于哪个包"; exit 1; }; \
        echo "${p%%:*}"; \
    done | sort -u > /out/runtime-pkgs.txt \
    && cat /out/runtime-pkgs.txt

# PyAV 从源码编，链接上面的精简 ffmpeg；其余依赖照 pyproject 装
COPY pyproject.toml README.md /src/miair/
COPY miair /src/miair/miair
RUN python -m venv /opt/venv \
    && PKG_CONFIG_PATH=/usr/local/lib/pkgconfig /opt/venv/bin/pip install --no-cache-dir \
        --no-binary av "av==${PYAV_VERSION}" \
    && /opt/venv/bin/pip install --no-cache-dir /src/miair \
    && /opt/venv/bin/pip uninstall -y pip setuptools miair \
    && find /opt/venv -name '__pycache__' -prune -exec rm -rf {} + \
    && find /opt/venv -name '*.pyi' -delete \
    && find /opt/venv -name '*.so' -exec strip --strip-unneeded {} +


FROM python:3.12-slim

LABEL maintainer="MiAir"
LABEL description="DLNA/AirPlay receiver for Xiaomi AI Speaker"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH=/opt/venv/bin:$PATH \
    TZ=Asia/Shanghai

COPY --from=build /out/runtime-pkgs.txt /tmp/runtime-pkgs.txt
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates tzdata libmp3lame0 \
        dbus avahi-daemon tini $(cat /tmp/runtime-pkgs.txt) \
    && rm -rf /var/lib/apt/lists/* /usr/share/doc /usr/share/man /usr/share/locale /tmp/runtime-pkgs.txt \
    && (python -m pip uninstall -y pip setuptools wheel || true)

COPY --from=build /out/usr/local/bin/ /usr/local/bin/
COPY --from=build /out/usr/local/lib/ /usr/local/lib/
COPY --from=build /opt/venv /opt/venv

# 编出来的东西缺库就让构建直接失败；顺便验一下：PyAV 能建 ALAC / AAC 解码器和重采样器，
# ffmpeg 能出 mp3、能解回 PCM、能转 wav、能把 mp3 重新封装（跳转用的 -c copy）
RUN ldconfig \
    && ! ldd /usr/local/bin/ffmpeg /usr/local/bin/shairport-sync /usr/local/bin/nqptp | grep 'not found' \
    && shairport-sync -V | tee /dev/stderr | grep -q 'AirPlay2' \
    && shairport-sync -h 2>&1 | grep -q 'stdout' \
    && ! find /opt/venv -name '*.so' -exec ldd {} + | grep 'not found' \
    && python -c "import av; av.codec.CodecContext.create(av.codec.Codec('alac','r')); av.codec.CodecContext.create(av.codec.Codec('aac','r')); av.AudioResampler(format=av.AudioFormat('s16').packed, layout='stereo', rate=44100); print('PyAV', av.__version__)" \
    && ffmpeg -hide_banner -loglevel error -f lavfi -i sine=frequency=440:duration=2:sample_rate=44100 -ac 2 -c:a libmp3lame -b:a 128k /tmp/t.mp3 \
    && ffmpeg -hide_banner -loglevel error -i /tmp/t.mp3 -vn -f s16le -ar 44100 -ac 2 - | head -c 4000 | wc -c | grep -qv '^0$' \
    && ffmpeg -hide_banner -loglevel error -i /tmp/t.mp3 -vn -c:a pcm_s16le -ar 44100 -ac 2 /tmp/t.wav \
    && ffmpeg -hide_banner -loglevel error -y -ss 1 -i /tmp/t.mp3 -c copy -f mp3 /tmp/t2.mp3 \
    && rm -f /tmp/t.mp3 /tmp/t2.mp3 /tmp/t.wav \
    && python -c "import aiohttp, miservice, zeroconf, Crypto"

WORKDIR /app

# 这里明确把示例配置文件也拷贝进镜像的备用区
COPY config-example.json .env.example ./
COPY miair.py ./
COPY miair/ ./miair/

# 官方 Python 镜像删掉了编译缓存（.pyc），这里又设了不写缓存：每次启动都从源码重新编译，
# 在 .10 上量过：程序启动加载 14 秒、每 30 秒一次的健康检查 1.9 秒 CPU。
# 只把真正用到的模块编好（全部编要多几十 MB）：启动 2.6 秒，健康检查 0.17 秒，镜像多约 8MB
RUN mkdir -p /app/conf \
    && PYTHONDONTWRITEBYTECODE= python -c "import miair.app, miair.airplay.shairport, miair.airplay.speaker_airplay, miair.dlna.device_server, miair.web.api, miair.qr_login, socket, sys" \
    && PYTHONDONTWRITEBYTECODE= python -S -c "import socket, sys" \
    && python -m compileall -q /app/miair /app/miair.py

EXPOSE 8200 8300

# 网页端口跟着 conf/config.json 的 web_port 走
# 用最轻的写法（不加载第三方包、不用 json/urllib）：以前每次要 1.9 秒 CPU，慢机器上会超时被杀
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s \
    CMD python -S -c "import socket,sys;t=open('/app/conf/config.json').read();i=t.find('\"web_port\"');d=''.join(c for c in t[t.find(':',i)+1:][:12].split(',')[0] if c.isdigit()) if i>=0 else '';s=socket.create_connection(('127.0.0.1',int(d or 8300)),3);s.settimeout(3);s.sendall(b'GET /api/status HTTP/1.0\r\n\r\n');sys.exit(0 if b' 200 ' in s.recv(64) else 1)" || exit 1

# 入口：补默认配置 → 拉起 dbus / avahi（AirPlay 2 广播）和 nqptp（AirPlay 2 对时）→ 启动 MiAir
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh
# tini 当 1 号进程：收养并回收没人管的子进程（健康检查超时被杀时留下的 python 会变僵尸，一直累积）
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/entrypoint.sh"]
