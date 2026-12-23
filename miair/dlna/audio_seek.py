"""DLNA：识别音频格式、按比例在 FLAC / MP3 / WAV / AAC 里定位（快进用）"""

import logging


log = logging.getLogger("miair")


class AudioSeekMixin:
    """从 DeviceServer 拆出来的方法（原样搬过来），DeviceServer 继承它"""

    @staticmethod
    def _detect_audio_format(data: bytes | bytearray) -> str:
        """通过文件魔数 (magic bytes) 检测音频格式"""
        if len(data) < 12:
            return "unknown"
        # FLAC: 'fLaC'
        if data[:4] == b"fLaC":
            return "flac"
        # RIFF/WAV: 'RIFF' + size + 'WAVE'
        if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
            return "wav"
        # OGG: 'OggS'
        if data[:4] == b"OggS":
            return "ogg"
        # ID3 tag (MP3 with ID3v2 header)
        if data[:3] == b"ID3":
            return "mp3"
        # M4A/MP4: 'ftyp' box at offset 4
        if data[4:8] == b"ftyp":
            return "m4a"
        # AAC ADTS: 0xFFF with specific bits (layer=00)
        if len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xF6) == 0xF0:
            return "aac"
        # MP3 sync frame: 0xFF + 0xE0 mask (but not AAC)
        if len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0:
            return "mp3"
        # WMA/ASF header GUID
        if data[:4] == b"\x30\x26\xb2\x75":
            return "wma"
        return "unknown"

    @staticmethod
    def _format_seek(
        data: bytearray, seek_ratio: float, content_type: str
    ) -> bytearray | None:
        """不依赖 ffmpeg 的格式感知 seek（通过魔数检测格式）"""
        fmt = AudioSeekMixin._detect_audio_format(data)
        if fmt == "flac":
            return AudioSeekMixin._seek_flac(data, seek_ratio)
        if fmt == "mp3":
            return AudioSeekMixin._seek_mp3(data, seek_ratio)
        if fmt == "wav":
            return AudioSeekMixin._seek_wav(data, seek_ratio)
        if fmt == "aac":
            return AudioSeekMixin._seek_aac(data, seek_ratio)
        # ogg, m4a, wma 等复杂容器格式需要 ffmpeg
        return None

    @staticmethod
    def _seek_flac(data: bytearray, seek_ratio: float) -> bytearray | None:
        """FLAC seek: 提取元数据头 + 从目标位置的帧边界开始的音频数据"""
        if len(data) < 42 or data[:4] != b"fLaC":
            return None

        # 解析元数据块，找到音频数据的起始位置
        pos = 4
        while pos + 4 <= len(data):
            header_byte = data[pos]
            is_last = (header_byte & 0x80) != 0
            block_len = (data[pos + 1] << 16) | (data[pos + 2] << 8) | data[pos + 3]
            pos += 4 + block_len
            if is_last:
                break
        metadata_end = pos

        if metadata_end >= len(data):
            return None

        # 复制元数据并修补 STREAMINFO
        metadata = bytearray(data[:metadata_end])
        # STREAMINFO 数据从 file byte 8 开始（4 fLaC + 4 block header）
        # 将 total_samples 设为 0（"未知"），清除 MD5
        si = 8  # STREAMINFO data offset in file
        if len(metadata) >= si + 34:
            # total_samples 高 4 位在 byte si+13 的低 4 位
            metadata[si + 13] &= 0xF0
            # total_samples 低 32 位在 bytes si+14 ~ si+17
            metadata[si + 14] = metadata[si + 15] = 0
            metadata[si + 16] = metadata[si + 17] = 0
            # 清除 MD5 签名 (bytes si+18 ~ si+33)
            for i in range(si + 18, si + 34):
                metadata[i] = 0

        # 在音频数据区定位目标帧
        audio_start = metadata_end
        audio_len = len(data) - audio_start
        target = int(seek_ratio * audio_len)

        # 从 target 附近搜索 FLAC 帧同步码 (0xFF 0xF8 或 0xFF 0xF9)
        search_lo = max(0, target - 65536)
        search_hi = min(audio_len - 1, target + 65536)
        frame_pos = None
        for i in range(search_lo, search_hi):
            if data[audio_start + i] == 0xFF and (data[audio_start + i + 1] & 0xFE) == 0xF8:
                frame_pos = i
                if i >= target:
                    break  # 优先取目标之后的第一个帧

        if frame_pos is None:
            log.warning("FLAC seek: 未找到帧同步码")
            return None

        result = metadata + data[audio_start + frame_pos :]
        return result

    @staticmethod
    def _seek_mp3(data: bytearray, seek_ratio: float) -> bytearray | None:
        """MP3 seek: 跳过 ID3 tag 后从目标字节位置找到最近的同步帧"""
        audio_start = 0
        # 跳过 ID3v2 头
        if len(data) >= 10 and data[:3] == b"ID3":
            tag_size = (
                (data[6] & 0x7F) << 21
                | (data[7] & 0x7F) << 14
                | (data[8] & 0x7F) << 7
                | (data[9] & 0x7F)
            )
            audio_start = 10 + tag_size

        audio_len = len(data) - audio_start
        if audio_len <= 0:
            return None
        target = audio_start + int(seek_ratio * audio_len)
        # 从 target 向后扫描 MP3 帧同步 (0xFF + 0xE0 mask)
        for i in range(max(audio_start, target), min(len(data) - 1, target + 8192)):
            if data[i] == 0xFF and (data[i + 1] & 0xE0) == 0xE0:
                return bytearray(data[i:])
        return None

    @staticmethod
    def _seek_wav(data: bytearray, seek_ratio: float) -> bytearray | None:
        """WAV seek: 保留文件头，从 data chunk 中按块对齐偏移"""
        if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
            return None

        # 找到 'data' chunk
        pos = 12
        data_offset = -1
        data_size = 0
        while pos + 8 <= len(data):
            chunk_id = data[pos : pos + 4]
            chunk_size = int.from_bytes(data[pos + 4 : pos + 8], "little")
            if chunk_id == b"data":
                data_offset = pos + 8
                data_size = chunk_size
                break
            pos += 8 + chunk_size
            if chunk_size % 2:
                pos += 1  # 对齐

        if data_offset < 0:
            return None

        # 获取块对齐信息（从 fmt chunk）
        block_align = 4  # 默认
        fmt_pos = 12
        while fmt_pos + 8 <= len(data):
            cid = data[fmt_pos : fmt_pos + 4]
            csz = int.from_bytes(data[fmt_pos + 4 : fmt_pos + 8], "little")
            if cid == b"fmt ":
                if csz >= 16:
                    block_align = int.from_bytes(
                        data[fmt_pos + 8 + 12 : fmt_pos + 8 + 14], "little"
                    )
                break
            fmt_pos += 8 + csz
            if csz % 2:
                fmt_pos += 1

        if block_align <= 0:
            block_align = 4

        # 计算 seek 偏移（块对齐）
        target_in_data = int(seek_ratio * data_size)
        target_in_data = (target_in_data // block_align) * block_align

        new_data_size = data_size - target_in_data
        if new_data_size <= 0:
            return None

        # 构造新 WAV: 原始头（到 data chunk 头）+ 修改后的 data
        header = bytearray(data[:data_offset])
        # 更新 RIFF size
        new_riff_size = len(header) - 8 + new_data_size
        header[4:8] = new_riff_size.to_bytes(4, "little")
        # 更新 data chunk size
        header[-4:] = new_data_size.to_bytes(4, "little")

        result = header + data[data_offset + target_in_data : data_offset + data_size]
        return result

    @staticmethod
    def _seek_aac(data: bytearray, seek_ratio: float) -> bytearray | None:
        """AAC ADTS seek: 从目标位置找到最近的 ADTS 帧同步"""
        target = int(seek_ratio * len(data))
        for i in range(max(0, target), min(len(data) - 1, target + 8192)):
            # ADTS sync: 0xFFF with layer=00
            if data[i] == 0xFF and (data[i + 1] & 0xF6) == 0xF0:
                return bytearray(data[i:])
        return None
