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

ARG FFMPEG_VERSION=n7.1.1
ARG PYAV_VERSION=14.4.0

FROM python:3.12-slim AS build
ARG FFMPEG_VERSION
ARG PYAV_VERSION
RUN apt-get update && apt-get install -y --no-install-recommends \
        git ca-certificates build-essential pkg-config zlib1g-dev libmp3lame-dev libssl-dev \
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

RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates tzdata libmp3lame0 \
    && rm -rf /var/lib/apt/lists/* /usr/share/doc /usr/share/man /usr/share/locale \
    && (python -m pip uninstall -y pip setuptools wheel || true)

COPY --from=build /out/usr/local/ /usr/local/
COPY --from=build /opt/venv /opt/venv

# 编出来的东西缺库就让构建直接失败；顺便验一下：PyAV 能建 ALAC / AAC 解码器和重采样器，
# ffmpeg 能出 mp3、能解回 PCM、能转 wav、能把 mp3 重新封装（跳转用的 -c copy）
RUN ldconfig \
    && ! ldd /usr/local/bin/ffmpeg | grep 'not found' \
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

RUN mkdir -p /app/conf

EXPOSE 8200 8300

# 网页端口跟着 conf/config.json 的 web_port 走
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s \
    CMD python -c "import json,urllib.request;p=json.load(open('/app/conf/config.json')).get('web_port') or 8300;urllib.request.urlopen('http://127.0.0.1:%s/api/status' % p, timeout=3).read()" || exit 1

# 智能启动命令：
# 1. 检查 /app/conf/config.json 是否存在，不存在就复制一份示例文件过去
# 2. 检查 /app/conf/.env 是否存在，不存在也复制过去
# 3. 最后使用 exec 移交进程控制权并启动真正的 Python 服务
ENTRYPOINT ["/bin/sh", "-c", "if [ ! -f /app/conf/config.json ]; then cp /app/config-example.json /app/conf/config.json; fi && if [ ! -f /app/conf/.env ]; then cp /app/.env.example /app/conf/.env; fi && exec python miair.py --conf-path /app/conf"]
