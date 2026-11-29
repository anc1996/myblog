"""
音视频四格式外挂字幕 / 同步歌词 / 会议录音文字记录解析、安全清洗与存储服务。

支持输入格式：
1. .vtt (WebVTT)：提取合法 cue，剥离上传者自带 STYLE / REGION / NOTE / 定位参数后重建；
2. .srt (SubRip)：支持开头空行、逗号/点号毫秒、多行文本与发言人前缀（如 `李卡: ...`）；
3. .txt (飞书妙记 / 会议录音转写)：识别头部总时长（如 `1小时 18分钟 12秒`）、跳过 `关键词:`，
   从行尾向左锚定时间戳（`发言人 MM:SS` / `发言人 HH:MM:SS`，兼容说话人含空格与行尾空格）；
4. .lrc (MP3 同步歌词)：支持 `[mm:ss]` / `[mm:ss.xx]` / `[mm:ss.xxx]`、单行多时间戳与 `[offset:ms]`。

所有合法输入统一清洗 XSS / 危险控制字符后，转为标准无 BOM UTF-8 WebVTT 存入 `subtitles/<uuid>.vtt`。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import transaction

from media_library.models import (
    Audio,
    MediaSubtitleTrack,
    SubtitleFormatChoices,
    SubtitleKindChoices,
    Video,
)
from media_library.storage import ControlledFileSystemStorage

DEFAULT_SUBTITLE_MAX_BYTES = 10 * 1024 * 1024
HARD_SUBTITLE_MAX_BYTES = 20 * 1024 * 1024
MAX_SUBTITLE_TRACKS_PER_ASSET = 20
MAX_SUBTITLE_CUES = 5000
MAX_SINGLE_CUE_CHARS = 4000
MAX_LRC_TIMESTAMPS_PER_LINE = 32
MAX_LRC_TOTAL_TIMESTAMPS = MAX_SUBTITLE_CUES * 2
DEFAULT_LAST_CUE_DURATION_MS = 5000

_LOCAL_SUBTITLE_STORAGE: ControlledFileSystemStorage | None = None


def get_subtitle_storage():
    """
    字幕专用受控私有存储：
    - 配置了 RustFS/S3 时直接复用私有桶（default_storage）；
    - 本地回退开发模式下绝不写入 DEBUG 会直接暴露的 MEDIA_ROOT，
      而是写入独立私有目录 `.private_subtitles/`，彻底杜绝 `/media/subtitles/<uuid>.vtt` 绕过网关鉴权。
    """
    global _LOCAL_SUBTITLE_STORAGE
    if hasattr(default_storage, "bucket_name") and hasattr(default_storage, "connection"):
        return default_storage
    if _LOCAL_SUBTITLE_STORAGE is None:
        private_root = Path(getattr(settings, "BASE_DIR", ".")) / ".private_subtitles"
        private_root.mkdir(parents=True, exist_ok=True)
        _LOCAL_SUBTITLE_STORAGE = ControlledFileSystemStorage(location=str(private_root))
    return _LOCAL_SUBTITLE_STORAGE

_BCP47_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# SRT / VTT 时间轴行
_TIMECODE_LINE_RE = re.compile(
    r"^(?P<start>(?:\d{1,3}:)?[0-5]\d:[0-5]\d[.,]\d{1,3})\s*-->\s*"
    r"(?P<end>(?:\d{1,3}:)?[0-5]\d:[0-5]\d[.,]\d{1,3})(?:\s+.*)?$"
)

# 会议转写 TXT 头部总时长，如：2026年11月13日 下午 5:49|1小时 18分钟 12秒
_TXT_DURATION_RE = re.compile(
    r"(?:(?P<h>\d+)\s*(?:小时|时))?\s*(?:(?P<m>\d+)\s*(?:分钟|分))?\s*(?:(?P<s>\d+)\s*秒)"
)
_TXT_BODY_MARKER_RE = re.compile(r"^\s*(?:文字记录|正文|转写内容)\s*[:：]\s*$")
_TXT_KEYWORD_MARKER_RE = re.compile(r"^\s*关键词\s*[:：]\s*$")
# 从行尾向左锚定时间戳，兼容说话人姓名含空格（如 `发言人 1 00:15`）与行尾空格（如 `李卡 00:01 `）
_TXT_SPEAKER_TS_RE = re.compile(
    r"^(?P<speaker>\S(?:.*\S)?)\s+(?P<ts>(?:\d{1,3}:)?[0-5]\d:[0-5]\d)\s*$"
)

# LRC 时间标签与偏移标签
_LRC_TS_RE = re.compile(r"\[(\d{1,3}):([0-5]\d)(?:[.:](\d{1,3}))?\]")
_LRC_OFFSET_RE = re.compile(r"^\[offset\s*:\s*([+-]?\d+)\s*\]$", re.IGNORECASE)
_LRC_META_RE = re.compile(r"^\[[a-zA-Z]{1,12}\s*:[^\]]*\]$")


@dataclass
class SubtitleCue:
    start_ms: int
    end_ms: int
    text: str


def get_subtitle_max_upload_bytes() -> int:
    try:
        from site_settings.models import MediaUploadSettings

        return int(MediaUploadSettings.get_effective_limits()["subtitle_max_bytes"])
    except Exception:
        configured = int(getattr(settings, "MEDIA_SUBTITLE_MAX_UPLOAD_SIZE", DEFAULT_SUBTITLE_MAX_BYTES))
        hard_max = int(getattr(settings, "MEDIA_SUBTITLE_HARD_MAX_BYTES", HARD_SUBTITLE_MAX_BYTES))
        return max(1024, min(configured, hard_max))


def normalize_language_code(raw: str | None) -> str:
    val = (raw or "zh-CN").strip()
    if not val or len(val) > 32 or not _BCP47_RE.match(val):
        raise ValidationError("语言代码格式无效（示例：zh-CN、en、ja）。")
    parts = val.split("-")
    normalized = [parts[0].lower()]
    for p in parts[1:]:
        if len(p) == 2 and p.isalpha():
            normalized.append(p.upper())
        elif len(p) == 4 and p.isalpha():
            normalized.append(p.capitalize())
        else:
            normalized.append(p)
    return "-".join(normalized)


def _decode_text_bytes(raw_bytes: bytes) -> str:
    if not raw_bytes:
        raise ValidationError("字幕文件不能为空。")
    max_bytes = get_subtitle_max_upload_bytes()
    if len(raw_bytes) > max_bytes:
        raise ValidationError(f"字幕文件超过允许上限（最大 {max_bytes // (1024 * 1024)} MiB）。")
    if b"\x00" in raw_bytes:
        raise ValidationError("字幕文件包含非法 NUL 字节，疑似二进制文件。")

    text: str | None = None
    for enc in ("utf-8-sig", "gb18030"):
        try:
            text = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValidationError("无法识别字幕文件编码，请保存为 UTF-8 或 GB18030/GBK 后重试。")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _parse_timecode_ms(raw: str) -> int:
    normalized = raw.strip().replace(",", ".")
    if "." in normalized:
        hms, frac = normalized.split(".", 1)
        ms = int(frac.ljust(3, "0")[:3])
    else:
        hms = normalized
        ms = 0
    parts = hms.split(":")
    if len(parts) == 2:
        hours = 0
        minutes = int(parts[0])
        seconds = int(parts[1])
    elif len(parts) == 3:
        hours = int(parts[0])
        minutes = int(parts[1])
        seconds = int(parts[2])
    else:
        raise ValidationError(f"无法解析时间戳：{raw}")
    if seconds >= 60 or (len(parts) == 3 and minutes >= 60):
        raise ValidationError(f"时间戳数值越界：{raw}")
    return ((hours * 3600) + (minutes * 60) + seconds) * 1000 + ms


def _format_vtt_timecode(ms: int) -> str:
    clamped = max(0, int(ms))
    total_seconds, millis = divmod(clamped, 1000)
    hours, rem = divmod(total_seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"


def _sanitize_cue_text(raw_text: str) -> str:
    # 剥离内联 HTML/WebVTT 样式标签与危险控制字符，再转义实体并消除非法 `-->` 注入
    cleaned = _HTML_TAG_RE.sub("", raw_text)
    cleaned = _CONTROL_CHAR_RE.sub("", cleaned)
    lines: list[str] = []
    for line in cleaned.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        stripped = stripped.replace("-->", "->")
        stripped = stripped.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        lines.append(stripped)
    joined = "\n".join(lines).strip()
    if len(joined) > MAX_SINGLE_CUE_CHARS:
        joined = joined[:MAX_SINGLE_CUE_CHARS].rstrip() + "…"
    return joined


def _parse_srt_or_vtt(text: str, *, is_vtt: bool) -> list[SubtitleCue]:
    lines = text.split("\n")
    idx = 0
    total = len(lines)

    if is_vtt:
        # 跳过开头空行并严格校验 WEBVTT 文件头
        while idx < total and not lines[idx].strip():
            idx += 1
        if idx >= total or not lines[idx].strip().startswith("WEBVTT"):
            raise ValidationError("WebVTT 文件必须以 WEBVTT 开头。")
        idx += 1

    cues: list[SubtitleCue] = []
    while idx < total:
        line = lines[idx].strip()
        if not line:
            idx += 1
            continue

        # VTT 忽略上传者自带的 STYLE / REGION / NOTE 块，防止样式注入
        if is_vtt and (
            line == "STYLE"
            or line == "REGION"
            or line == "NOTE"
            or line.startswith("NOTE ")
            or line.startswith("NOTE\t")
        ):
            idx += 1
            while idx < total and lines[idx].strip():
                idx += 1
            continue

        match = _TIMECODE_LINE_RE.match(line)
        if not match:
            # 可能是序号行（SRT）或 cue ID（VTT），看下一行是否为时间轴
            if idx + 1 < total and _TIMECODE_LINE_RE.match(lines[idx + 1].strip()):
                idx += 1
                match = _TIMECODE_LINE_RE.match(lines[idx].strip())
            else:
                raise ValidationError(f"第 {idx + 1} 行格式无法识别，缺少合法时间轴。")

        start_ms = _parse_timecode_ms(match.group("start"))
        end_ms = _parse_timecode_ms(match.group("end"))
        if end_ms <= start_ms:
            raise ValidationError(f"第 {idx + 1} 行结束时间必须晚于开始时间。")
        idx += 1

        payload_lines: list[str] = []
        while idx < total and lines[idx].strip():
            payload_lines.append(lines[idx])
            idx += 1

        safe_text = _sanitize_cue_text("\n".join(payload_lines))
        if safe_text:
            cues.append(SubtitleCue(start_ms=start_ms, end_ms=end_ms, text=safe_text))
            if len(cues) > MAX_SUBTITLE_CUES:
                raise ValidationError(f"字幕段数超过上限（最多 {MAX_SUBTITLE_CUES} 段）。")

    if not cues:
        raise ValidationError("未解析到任何有效字幕内容。")
    return cues


def _extract_txt_header_duration_ms(header_lines: list[str]) -> int | None:
    for line in header_lines:
        target = line.split("|", 1)[1] if "|" in line else line
        m = _TXT_DURATION_RE.search(target)
        if not m:
            continue
        hours = int(m.group("h") or 0)
        minutes = int(m.group("m") or 0)
        seconds = int(m.group("s") or 0)
        total_ms = ((hours * 3600) + (minutes * 60) + seconds) * 1000
        if total_ms > 0:
            return total_ms
    return None


def _parse_meeting_txt(text: str, *, fallback_duration_seconds: int | None = None) -> list[SubtitleCue]:
    lines = text.split("\n")
    header_lines: list[str] = []
    body_start_idx = 0
    found_body_marker = False
    in_keywords = False

    for i, raw_line in enumerate(lines):
        stripped = raw_line.strip()
        if _TXT_BODY_MARKER_RE.match(raw_line):
            body_start_idx = i + 1
            found_body_marker = True
            break
        if _TXT_KEYWORD_MARKER_RE.match(raw_line):
            in_keywords = True
            continue
        if not in_keywords and _TXT_SPEAKER_TS_RE.match(raw_line):
            body_start_idx = i
            break
        if not in_keywords and stripped:
            header_lines.append(stripped)

    header_duration_ms = _extract_txt_header_duration_ms(header_lines)

    raw_entries: list[tuple[int, str, list[str], int]] = []
    current_ts_ms: int | None = None
    current_speaker = ""
    current_lines: list[str] = []
    current_line_no = 0

    for offset, raw_line in enumerate(lines[body_start_idx:], start=body_start_idx + 1):
        m = _TXT_SPEAKER_TS_RE.match(raw_line)
        if m:
            if current_ts_ms is not None:
                raw_entries.append((current_ts_ms, current_speaker, current_lines, current_line_no))
            ts_ms = _parse_timecode_ms(m.group("ts"))
            if raw_entries and ts_ms < raw_entries[-1][0]:
                raise ValidationError(f"第 {offset} 行时间戳倒序（{m.group('ts')}），请检查文稿顺序。")
            if current_ts_ms is not None and ts_ms < current_ts_ms:
                raise ValidationError(f"第 {offset} 行时间戳倒序（{m.group('ts')}），请检查文稿顺序。")
            current_ts_ms = ts_ms
            current_speaker = m.group("speaker").strip()
            current_lines = []
            current_line_no = offset
            continue

        if current_ts_ms is not None:
            stripped = raw_line.strip()
            if stripped:
                current_lines.append(stripped)
        elif found_body_marker and raw_line.strip():
            raise ValidationError(f"第 {offset} 行缺少「发言人 时间戳」标题行。")

    if current_ts_ms is not None:
        raw_entries.append((current_ts_ms, current_speaker, current_lines, current_line_no))

    if not raw_entries:
        raise ValidationError("未在 .txt 文件中识别到任何「发言人 MM:SS / HH:MM:SS」时间戳段落。")

    # 合并同一时间戳的发言，保留发言人前缀，合并前限制单段累计长度防止内存放大
    merged: list[tuple[int, list[str]]] = []
    for ts_ms, speaker, body_lines, _line_no in raw_entries:
        content = " ".join(body_lines).strip()[:MAX_SINGLE_CUE_CHARS]
        formatted = f"{speaker}: {content}" if content else f"{speaker}:"
        if merged and merged[-1][0] == ts_ms:
            cur_len = sum(len(s) for s in merged[-1][1])
            if cur_len < MAX_SINGLE_CUE_CHARS:
                merged[-1][1].append(formatted[: max(0, MAX_SINGLE_CUE_CHARS - cur_len)])
        else:
            merged.append((ts_ms, [formatted]))

    if len(merged) > MAX_SUBTITLE_CUES:
        raise ValidationError(f"文字记录段数超过上限（最多 {MAX_SUBTITLE_CUES} 段）。")

    cues: list[SubtitleCue] = []
    for i, (start_ms, parts) in enumerate(merged):
        if i + 1 < len(merged):
            end_ms = merged[i + 1][0]
        else:
            # 末段终点优先级：文件头总时长 > 大于末段起点的媒体 duration > 末段起点 + 5 秒
            if header_duration_ms and header_duration_ms > start_ms:
                end_ms = header_duration_ms
            elif fallback_duration_seconds and fallback_duration_seconds * 1000 > start_ms:
                end_ms = fallback_duration_seconds * 1000
            else:
                end_ms = start_ms + DEFAULT_LAST_CUE_DURATION_MS
        if end_ms <= start_ms:
            end_ms = start_ms + 1000
        safe_text = _sanitize_cue_text("\n".join(parts))
        if safe_text:
            cues.append(SubtitleCue(start_ms=start_ms, end_ms=end_ms, text=safe_text))

    if not cues:
        raise ValidationError("未解析到任何有效会议文字记录。")
    return cues


def _parse_lrc(text: str, *, fallback_duration_seconds: int | None = None) -> list[SubtitleCue]:
    offset_ms = 0
    timed_lines: list[tuple[int, str]] = []

    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        m_off = _LRC_OFFSET_RE.match(line)
        if m_off:
            offset_ms = int(m_off.group(1))
            continue

        matches = list(_LRC_TS_RE.finditer(line))
        if not matches:
            if _LRC_META_RE.match(line):
                continue
            continue

        lyric_text = _LRC_TS_RE.sub("", line).strip()
        if not lyric_text:
            continue
        if len(matches) > MAX_LRC_TIMESTAMPS_PER_LINE:
            raise ValidationError(f"单行 LRC 时间戳过多（最多 {MAX_LRC_TIMESTAMPS_PER_LINE} 个）。")
        bounded_lyric = lyric_text[:MAX_SINGLE_CUE_CHARS]

        for m in matches:
            minutes = int(m.group(1))
            seconds = int(m.group(2))
            frac = m.group(3)
            if frac is None:
                ms = 0
            elif len(frac) == 2:
                ms = int(frac) * 10
            else:
                ms = int(frac.ljust(3, "0")[:3])
            start_ms = max(0, (minutes * 60 + seconds) * 1000 + ms + offset_ms)
            timed_lines.append((start_ms, bounded_lyric))
            if len(timed_lines) > MAX_LRC_TOTAL_TIMESTAMPS:
                raise ValidationError(f"歌词时间戳总数超过上限（最多 {MAX_LRC_TOTAL_TIMESTAMPS} 个）。")

    if not timed_lines:
        raise ValidationError("未在 .lrc 歌词文件中识别到任何有效时间戳。")

    timed_lines.sort(key=lambda item: item[0])

    merged: list[tuple[int, list[str]]] = []
    for start_ms, lyric in timed_lines:
        if merged and merged[-1][0] == start_ms:
            cur_len = sum(len(s) for s in merged[-1][1])
            if cur_len < MAX_SINGLE_CUE_CHARS:
                merged[-1][1].append(lyric[: max(0, MAX_SINGLE_CUE_CHARS - cur_len)])
        else:
            merged.append((start_ms, [lyric]))

    if len(merged) > MAX_SUBTITLE_CUES:
        raise ValidationError(f"歌词行数超过上限（最多 {MAX_SUBTITLE_CUES} 行）。")

    cues: list[SubtitleCue] = []
    for i, (start_ms, parts) in enumerate(merged):
        if i + 1 < len(merged):
            end_ms = merged[i + 1][0]
        elif fallback_duration_seconds and fallback_duration_seconds * 1000 > start_ms:
            end_ms = fallback_duration_seconds * 1000
        else:
            end_ms = start_ms + DEFAULT_LAST_CUE_DURATION_MS
        if end_ms <= start_ms:
            end_ms = start_ms + 1000
        safe_text = _sanitize_cue_text("\n".join(parts))
        if safe_text:
            cues.append(SubtitleCue(start_ms=start_ms, end_ms=end_ms, text=safe_text))

    if not cues:
        raise ValidationError("未解析到任何有效歌词内容。")
    return cues


def parse_and_normalize_subtitle(
    raw_bytes: bytes,
    source_format: str,
    *,
    fallback_duration_seconds: int | None = None,
) -> tuple[str, int]:
    """
    解析并安全清洗 .vtt / .srt / .txt / .lrc，返回标准无 BOM UTF-8 WebVTT 文本及段数。
    """
    fmt = (source_format or "").strip().lower().lstrip(".")
    if fmt not in {c.value for c in SubtitleFormatChoices}:
        raise ValidationError("不支持的字幕格式（仅支持 .vtt、.srt、.txt、.lrc）。")

    decoded = _decode_text_bytes(raw_bytes)
    if fmt == SubtitleFormatChoices.VTT:
        cues = _parse_srt_or_vtt(decoded, is_vtt=True)
    elif fmt == SubtitleFormatChoices.SRT:
        cues = _parse_srt_or_vtt(decoded, is_vtt=False)
    elif fmt == SubtitleFormatChoices.TXT:
        cues = _parse_meeting_txt(decoded, fallback_duration_seconds=fallback_duration_seconds)
    else:
        cues = _parse_lrc(decoded, fallback_duration_seconds=fallback_duration_seconds)

    out_blocks = ["WEBVTT"]
    for cue in cues:
        out_blocks.append(f"{_format_vtt_timecode(cue.start_ms)} --> {_format_vtt_timecode(cue.end_ms)}\n{cue.text}")
    vtt_text = "\n\n".join(out_blocks) + "\n"

    vtt_bytes_len = len(vtt_text.encode("utf-8"))
    max_bytes = get_subtitle_max_upload_bytes()
    if vtt_bytes_len > max_bytes:
        raise ValidationError("转换后的 WebVTT 文件超出大小上限，请精简字幕后重试。")
    return vtt_text, len(cues)


def create_subtitle_track_for_asset(
    *,
    parent_asset: Video | Audio,
    raw_bytes: bytes,
    source_format: str,
    label: str,
    language: str = "zh-CN",
    kind: str | None = None,
    is_default: bool = False,
) -> tuple[MediaSubtitleTrack, int]:
    """
    为指定 Video 或 Audio 创建一条受控字幕轨：
    1. 先完成解析与安全清洗，写入私有前缀 `subtitles/<uuid>.vtt`；
    2. 在事务内锁父行校验轨数上限、处理 is_default 切换并落库。
    """
    is_video = isinstance(parent_asset, Video)
    is_audio = isinstance(parent_asset, Audio)
    if not (is_video or is_audio):
        raise ValidationError("仅支持为 Video 或 Audio 挂载字幕轨。")

    clean_label = (label or "").strip()
    if not clean_label or len(clean_label) > 120:
        raise ValidationError("字幕轨名称不能为空且不超过 120 字符。")
    clean_lang = normalize_language_code(language)

    if is_audio:
        clean_kind = SubtitleKindChoices.METADATA
    else:
        clean_kind = (kind or SubtitleKindChoices.SUBTITLES).strip().lower()
        if clean_kind not in {SubtitleKindChoices.SUBTITLES, SubtitleKindChoices.CAPTIONS}:
            clean_kind = SubtitleKindChoices.SUBTITLES

    vtt_text, cue_count = parse_and_normalize_subtitle(
        raw_bytes,
        source_format,
        fallback_duration_seconds=getattr(parent_asset, "duration", None),
    )
    vtt_bytes = vtt_text.encode("utf-8")
    track_uuid = uuid4()
    storage_key = f"subtitles/{track_uuid}.vtt"

    # 先将规范 VTT 写入字幕专用私有存储（SQL 回滚时保留对象待离线对账，不直接物理删）
    saved_key = get_subtitle_storage().save(storage_key, ContentFile(vtt_bytes))

    parent_model = Video if is_video else Audio
    parent_filter = {"video_id": parent_asset.pk} if is_video else {"audio_id": parent_asset.pk}

    with transaction.atomic():
        locked_parent = parent_model.objects.select_for_update().get(pk=parent_asset.pk)
        existing_qs = MediaSubtitleTrack.objects.filter(**parent_filter)
        if existing_qs.count() >= MAX_SUBTITLE_TRACKS_PER_ASSET:
            raise ValidationError(f"单个音视频最多挂载 {MAX_SUBTITLE_TRACKS_PER_ASSET} 条字幕轨。")

        if existing_qs.filter(language=clean_lang, kind=clean_kind, label=clean_label).exists():
            raise ValidationError("已存在相同语言、类型与名称的字幕轨，请更换名称或先删除旧轨。")

        # 若尚无任何轨道，自动设为默认轨方便开箱即用
        effective_default = bool(is_default) or (not existing_qs.exists())
        if effective_default:
            existing_qs.filter(is_default=True).update(is_default=False)

        track = MediaSubtitleTrack.objects.create(
            public_id=track_uuid,
            video=locked_parent if is_video else None,
            audio=locked_parent if is_audio else None,
            storage_key=saved_key,
            byte_size=len(vtt_bytes),
            source_format=(source_format or "").strip().lower().lstrip("."),
            language=clean_lang,
            label=clean_label,
            kind=clean_kind,
            is_default=effective_default,
        )
    return track, cue_count


def set_default_subtitle_track(track: MediaSubtitleTrack) -> MediaSubtitleTrack:
    """锁父行并在同一事务内基于最新数据库状态原子切换默认字幕轨，避免并发使用旧内存状态。"""
    is_video = bool(track.video_id)
    parent_model = Video if is_video else Audio
    parent_pk = track.video_id if is_video else track.audio_id
    parent_filter = {"video_id": parent_pk} if is_video else {"audio_id": parent_pk}

    with transaction.atomic():
        parent_model.objects.select_for_update().get(pk=parent_pk)
        MediaSubtitleTrack.objects.filter(**parent_filter, is_default=True).exclude(pk=track.pk).update(
            is_default=False
        )
        MediaSubtitleTrack.objects.filter(pk=track.pk, **parent_filter).update(is_default=True)
    track.refresh_from_db()
    return track
