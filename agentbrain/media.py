"""精选多模态记忆（40_Media）存储、压缩转码、去重与配额管理模块。"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import io
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from agentbrain.atomic import _unlink_with_retry, atomic_write_bytes, atomic_write_text, file_lock
from agentbrain.config import AppConfig, MediaConfig
from agentbrain.parse import split_frontmatter

IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff"})
VIDEO_EXTS = frozenset({".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"})
AUDIO_EXTS = frozenset({".mp3", ".wav", ".m4a", ".ogg", ".opus", ".flac", ".aac"})

MAX_SOURCE_READ_BYTES = 200 * 1024 * 1024  # 200MB 原始文件读取保护上限
MAX_REASON_CHARS = 160
MAX_SUMMARY_CHARS = 240
MAX_SLUG_CHARS = 24

_UNSAFE_SLUG_RE = re.compile(r'[\\/:*?"<>|\s\x00-\x1f]+')
_SECTION_REASON_RE = re.compile(r"(?:^|\n)###\s*为什么留它\s*\n(.*?)(?=\n###\s|\Z)", re.DOTALL)
_SECTION_SUMMARY_RE = re.compile(r"(?:^|\n)###\s*(?:画面速写|画面/声音速写|声音速写)\s*\n(.*?)(?=\n###\s|\Z)", re.DOTALL)
_FFMPEG_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")


class MediaError(ValueError):
    """精选多模态记忆操作失败。"""


class MediaQuotaError(MediaError):
    """超出当月自主收藏配额。"""


class MediaUnsupportedError(MediaError):
    """不支持的媒体格式或缺少转码依赖。"""


@dataclass(frozen=True)
class MediaCard:
    """从 Vault 中解析出的单条精选多模态记忆卡片。"""

    media_id: str
    card_rel_path: str
    asset_rel_path: str
    media_type: str
    sha256: str
    size_bytes: int
    duration_sec: float | None
    created: str
    source_client: str
    private: bool
    title: str
    tags: tuple[str, ...]
    related: tuple[str, ...]
    reason: str
    visual_summary: str
    mtime: float


@dataclass(frozen=True)
class MediaQuotaStats:
    """当月配额统计。"""

    year: int
    month: int
    item_count: int
    total_bytes: int
    max_items: int
    max_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "year": self.year,
            "month": self.month,
            "item_count": self.item_count,
            "total_bytes": self.total_bytes,
            "max_items": self.max_items,
            "max_bytes": self.max_bytes,
        }


def media_root_dir(profile_dir: Path, root_dir_name: str = "40_Media") -> Path:
    """返回 profile 下的 40_Media 根目录。"""
    clean = str(root_dir_name or "40_Media").replace("\\", "/").strip("/") or "40_Media"
    return profile_dir / clean


def slugify_title(title: str, max_len: int = MAX_SLUG_CHARS) -> str:
    """将标题清洗为安全的跨平台文件名片段（保留中文）。"""
    clean = _UNSAFE_SLUG_RE.sub("-", str(title or "").strip()).strip("-._")
    if not clean:
        return "moment"
    if len(clean) > max_len:
        clean = clean[:max_len].rstrip("-._")
    return clean or "moment"


def detect_media_type(ext: str, explicit: str = "auto") -> str:
    """根据显式参数或文件扩展名识别媒体类型（image / video / audio）。"""
    raw = str(explicit or "auto").strip().lower()
    if raw in ("image", "video", "audio"):
        return raw
    if raw not in ("", "auto"):
        raise MediaUnsupportedError(f"不支持的 media_type: {explicit!r}（仅支持 auto/image/video/audio）")
    low_ext = str(ext or "").strip().lower()
    if low_ext in IMAGE_EXTS:
        return "image"
    if low_ext in VIDEO_EXTS:
        return "video"
    if low_ext in AUDIO_EXTS:
        return "audio"
    raise MediaUnsupportedError(f"无法从扩展名识别媒体类型: {ext!r}")


def _resolve_ffmpeg(cfg: MediaConfig) -> str:
    """解析可用的 ffmpeg 可执行文件路径。"""
    if cfg.ffmpeg_bin:
        p = Path(cfg.ffmpeg_bin)
        if p.is_file():
            return str(p)
    found = shutil.which("ffmpeg")
    if found:
        return found
    raise MediaUnsupportedError(
        "未检测到 ffmpeg，无法转码视频或音频；请安装 ffmpeg 或在 memory.yaml 中配置 media.ffmpeg_bin"
    )


def _probe_duration_seconds(ffmpeg_bin: str, media_path: Path) -> float | None:
    """通过 ffprobe 或 ffmpeg stderr 解析音视频时长（秒）。"""
    ffprobe_candidate = Path(ffmpeg_bin).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
    if ffprobe_candidate.is_file():
        try:
            proc = subprocess.run(
                [
                    str(ffprobe_candidate),
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(media_path),
                ],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                val = float(proc.stdout.strip())
                if val > 0:
                    return round(val, 2)
        except Exception:
            pass
    try:
        proc = subprocess.run(
            [ffmpeg_bin, "-i", str(media_path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        m = _FFMPEG_DURATION_RE.search(proc.stderr or "")
        if m:
            hrs, mins, secs = int(m.group(1)), int(m.group(2)), float(m.group(3))
            total = hrs * 3600 + mins * 60 + secs
            if total > 0:
                return round(total, 2)
    except Exception:
        pass
    return None


def compress_image_to_webp(
    src_bytes: bytes,
    *,
    max_edge: int = 1600,
    max_bytes: int = 300 * 1024,
) -> tuple[bytes, str]:
    """使用 Pillow 压缩图片为 WebP（自动 EXIF 纠偏 + 阶梯降质确保 ≤ max_bytes）。"""
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise MediaUnsupportedError("未安装 Pillow，无法压缩图片（请执行 pip install Pillow）") from exc

    try:
        with Image.open(io.BytesIO(src_bytes)) as img:
            img = ImageOps.exif_transpose(img)
            # 动图只取首帧，保证静态轻体积
            if getattr(img, "is_animated", False):
                img.seek(0)
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGBA" if "A" in img.getbands() else "RGB")

            edge_steps = [max_edge, min(max_edge, 1280), min(max_edge, 960)]
            quality_steps = [84, 76, 68, 60, 50]

            last_data: bytes = b""
            for edge in edge_steps:
                work = img.copy()
                w, h = work.size
                if max(w, h) > edge:
                    work.thumbnail((edge, edge), Image.Resampling.LANCZOS)
                for q in quality_steps:
                    buf = io.BytesIO()
                    work.save(buf, format="WEBP", quality=q, method=4)
                    data = buf.getvalue()
                    last_data = data
                    if len(data) <= max_bytes:
                        return data, ".webp"

            raise MediaError(
                f"图片压缩后仍超出体积上限（{len(last_data)} > {max_bytes} bytes）"
            )
    except MediaError:
        raise
    except Exception as exc:
        raise MediaError(f"图片解码或压缩失败: {exc}") from exc


def compress_video_to_mp4(
    src_path: Path,
    *,
    cfg: MediaConfig,
    clip_start: float | None = None,
    clip_duration: float | None = None,
) -> tuple[bytes, str, float | None]:
    """使用 ffmpeg 将视频裁剪并压缩为 ≤ 720p H.264 MP4（≤ max_video_seconds & ≤ max_video_bytes）。"""
    ffmpeg_bin = _resolve_ffmpeg(cfg)
    start_sec = max(0.0, float(clip_start)) if clip_start is not None else 0.0
    target_dur = (
        min(float(clip_duration), cfg.max_video_seconds)
        if clip_duration is not None and float(clip_duration) > 0
        else cfg.max_video_seconds
    )

    attempts = [
        (1280, 720, 26, "96k"),
        (960, 540, 30, "64k"),
    ]
    last_size = 0
    with tempfile.TemporaryDirectory(prefix="agentbrain_media_") as tmp_dir:
        for idx, (max_w, max_h, crf, audio_br) in enumerate(attempts):
            out_path = Path(tmp_dir) / f"out_{idx}.mp4"
            vf = (
                f"scale='min({max_w},iw)':'min({max_h},ih)'"
                ":force_original_aspect_ratio=decrease:force_divisible_by=2"
            )
            cmd = [ffmpeg_bin, "-y"]
            if start_sec > 0:
                cmd.extend(["-ss", f"{start_sec:.2f}"])
            cmd.extend(
                [
                    "-i",
                    str(src_path),
                    "-t",
                    f"{target_dur:.2f}",
                    "-vf",
                    vf,
                    "-c:v",
                    "libx264",
                    "-preset",
                    "medium",
                    "-crf",
                    str(crf),
                    "-pix_fmt",
                    "yuv420p",
                    "-movflags",
                    "+faststart",
                    "-c:a",
                    "aac",
                    "-b:a",
                    audio_br,
                    "-ac",
                    "2",
                    str(out_path),
                ]
            )
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
            if proc.returncode != 0 or not out_path.is_file():
                err_tail = (proc.stderr or "").strip()[-300:]
                raise MediaError(f"ffmpeg 视频转码失败（rc={proc.returncode}）: {err_tail}")
            data = out_path.read_bytes()
            last_size = len(data)
            if last_size <= cfg.max_video_bytes:
                actual_dur = _probe_duration_seconds(ffmpeg_bin, out_path)
                return data, ".mp4", actual_dur

    raise MediaError(
        f"视频压缩后仍超出体积上限（{last_size} > {cfg.max_video_bytes} bytes），"
        "建议缩短 clip_duration 或改存关键帧图片"
    )


def compress_audio_to_mp3(
    src_path: Path,
    *,
    cfg: MediaConfig,
    clip_start: float | None = None,
    clip_duration: float | None = None,
) -> tuple[bytes, str, float | None]:
    """使用 ffmpeg 将音频裁剪并压缩为单声道 MP3（≤ max_audio_seconds & ≤ max_audio_bytes）。"""
    ffmpeg_bin = _resolve_ffmpeg(cfg)
    start_sec = max(0.0, float(clip_start)) if clip_start is not None else 0.0
    target_dur = (
        min(float(clip_duration), cfg.max_audio_seconds)
        if clip_duration is not None and float(clip_duration) > 0
        else cfg.max_audio_seconds
    )

    with tempfile.TemporaryDirectory(prefix="agentbrain_audio_") as tmp_dir:
        out_path = Path(tmp_dir) / "out.mp3"
        cmd = [ffmpeg_bin, "-y"]
        if start_sec > 0:
            cmd.extend(["-ss", f"{start_sec:.2f}"])
        cmd.extend(
            [
                "-i",
                str(src_path),
                "-t",
                f"{target_dur:.2f}",
                "-vn",
                "-ac",
                "1",
                "-b:a",
                "64k",
                str(out_path),
            ]
        )
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
        if proc.returncode != 0 or not out_path.is_file():
            err_tail = (proc.stderr or "").strip()[-300:]
            raise MediaError(f"ffmpeg 音频转码失败（rc={proc.returncode}）: {err_tail}")
        data = out_path.read_bytes()
        if len(data) > cfg.max_audio_bytes:
            raise MediaError(
                f"音频压缩后仍超出体积上限（{len(data)} > {cfg.max_audio_bytes} bytes）"
            )
        actual_dur = _probe_duration_seconds(ffmpeg_bin, out_path)
        return data, ".mp3", actual_dur


def iter_media_cards(profile_dir: Path, root_dir_name: str = "40_Media") -> list[Path]:
    """遍历 40_Media 下所有 Markdown 元数据卡片（跳过符号链接与隐藏文件）。"""
    root = media_root_dir(profile_dir, root_dir_name)
    if not root.exists() or root.is_symlink():
        return []
    cards: list[Path] = []
    for p in sorted(root.rglob("*.md")):
        if p.is_symlink() or not p.is_file():
            continue
        rel_parts = p.relative_to(root).parts
        if any(part.startswith(".") for part in rel_parts):
            continue
        cards.append(p)
    return cards


def parse_media_card(card_path: Path, profile_dir: Path) -> MediaCard | None:
    """解析单张多模态记忆卡片；若对应资产文件缺失则返回 None。"""
    try:
        raw = card_path.read_text(encoding="utf-8", errors="replace")
        stat = card_path.stat()
    except OSError:
        return None

    fm, body = split_frontmatter(raw)
    if not fm or str(fm.get("type") or "").strip().lower() != "media":
        return None

    asset_name = str(fm.get("asset") or "").strip()
    if not asset_name or "/" in asset_name or "\\" in asset_name or ".." in asset_name:
        return None
    asset_path = card_path.parent / asset_name
    if not asset_path.is_file() or asset_path.is_symlink():
        return None

    media_id = str(fm.get("media_id") or "").strip() or card_path.stem[:17]
    media_type = str(fm.get("media_type") or "").strip().lower() or "image"
    sha256 = str(fm.get("sha256") or "").strip()
    try:
        size_bytes = int(fm.get("size_bytes") or asset_path.stat().st_size)
    except (TypeError, ValueError, OSError):
        size_bytes = 0

    raw_dur = fm.get("duration_sec")
    duration_sec: float | None = None
    if raw_dur is not None and str(raw_dur).strip() != "":
        try:
            duration_sec = float(raw_dur)
        except (TypeError, ValueError):
            duration_sec = None

    reason_match = _SECTION_REASON_RE.search(body)
    summary_match = _SECTION_SUMMARY_RE.search(body)
    reason = " ".join((reason_match.group(1) if reason_match else "").split()).strip()
    visual_summary = " ".join((summary_match.group(1) if summary_match else "").split()).strip()

    raw_tags = fm.get("tags")
    tags = tuple(str(x).strip() for x in raw_tags if str(x).strip()) if isinstance(raw_tags, list) else ()
    raw_related = fm.get("related")
    related = (
        tuple(str(x).strip() for x in raw_related if str(x).strip())
        if isinstance(raw_related, list)
        else ()
    )

    title = str(fm.get("title") or "").strip()
    if not title:
        # 从文件名 YYYYMMDD-<hash>-<slug> 中提取可读标题
        parts = card_path.stem.split("-", 2)
        title = parts[2] if len(parts) == 3 else card_path.stem

    card_rel = card_path.relative_to(profile_dir).as_posix()
    asset_rel = asset_path.relative_to(profile_dir).as_posix()

    return MediaCard(
        media_id=media_id,
        card_rel_path=card_rel,
        asset_rel_path=asset_rel,
        media_type=media_type,
        sha256=sha256,
        size_bytes=size_bytes,
        duration_sec=duration_sec,
        created=str(fm.get("created") or "").strip(),
        source_client=str(fm.get("source_client") or "").strip(),
        private=bool(fm.get("private", False)),
        title=title,
        tags=tags,
        related=related,
        reason=reason,
        visual_summary=visual_summary,
        mtime=stat.st_mtime,
    )


def compute_monthly_usage(
    profile_dir: Path,
    cfg: MediaConfig,
    year: int,
    month: int,
) -> MediaQuotaStats:
    """统计指定年月的精选媒体收藏条数与总字节数。"""
    month_dir = media_root_dir(profile_dir, cfg.root_dir) / f"{year:04d}" / f"{month:02d}"
    item_count = 0
    total_bytes = 0
    if month_dir.exists() and not month_dir.is_symlink():
        for card_path in sorted(month_dir.glob("*.md")):
            card = parse_media_card(card_path, profile_dir)
            if card is None:
                continue
            item_count += 1
            total_bytes += max(0, card.size_bytes)
    return MediaQuotaStats(
        year=year,
        month=month,
        item_count=item_count,
        total_bytes=total_bytes,
        max_items=cfg.monthly_max_items,
        max_bytes=cfg.monthly_max_bytes,
    )


def get_media_stats(config: AppConfig, now: dt.datetime | None = None) -> dict[str, Any]:
    """返回媒体库总览及当月配额占用。"""
    cfg = config.memory.media
    profile_dir = config.profile_dir
    ts = now or dt.datetime.now().astimezone()
    cards = [
        c
        for p in iter_media_cards(profile_dir, cfg.root_dir)
        if (c := parse_media_card(p, profile_dir)) is not None
    ]
    by_type: dict[str, int] = {"image": 0, "video": 0, "audio": 0}
    total_bytes = 0
    for c in cards:
        by_type[c.media_type] = by_type.get(c.media_type, 0) + 1
        total_bytes += max(0, c.size_bytes)
    monthly = compute_monthly_usage(profile_dir, cfg, ts.year, ts.month)
    return {
        "enabled": cfg.enabled,
        "root_dir": cfg.root_dir,
        "total_items": len(cards),
        "total_bytes": total_bytes,
        "by_type": by_type,
        "monthly": monthly.to_dict(),
    }


def _find_existing_by_sha256(profile_dir: Path, root_dir_name: str, sha256: str) -> MediaCard | None:
    """按 sha256 在磁盘卡片中查找已有记录，确保幂等去重。"""
    if not sha256:
        return None
    for p in iter_media_cards(profile_dir, root_dir_name):
        card = parse_media_card(p, profile_dir)
        if card is not None and card.sha256 == sha256:
            return card
    return None


def _render_media_card_md(
    *,
    media_id: str,
    title: str,
    media_type: str,
    asset_filename: str,
    sha256: str,
    size_bytes: int,
    duration_sec: float | None,
    created_iso: str,
    source_client: str,
    private: bool,
    tags: list[str],
    related: list[str],
    reason: str,
    visual_summary: str,
) -> str:
    fm: dict[str, Any] = {
        "type": "media",
        "media_id": media_id,
        "title": title,
        "media_type": media_type,
        "asset": asset_filename,
        "sha256": sha256,
        "size_bytes": size_bytes,
        "duration_sec": duration_sec,
        "created": created_iso,
        "source_client": source_client,
        "private": private,
        "tags": tags,
        "related": related,
    }
    fm_yaml = yaml.safe_dump(fm, allow_unicode=True, sort_keys=False).strip()
    summary_heading = "声音速写" if media_type == "audio" else "画面速写"
    return (
        f"---\n{fm_yaml}\n---\n\n"
        f"![[{asset_filename}]]\n\n"
        f"### 为什么留它\n{reason}\n\n"
        f"### {summary_heading}\n{visual_summary}\n"
    )


def _normalize_related(items: list[str] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items or []:
        s = str(raw).strip()
        if not s:
            continue
        if not (s.startswith("[[") and s.endswith("]]")):
            s = f"[[{s}]]"
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


def save_media(
    config: AppConfig,
    *,
    title: str,
    reason: str,
    visual_summary: str,
    source_path: str | Path | None = None,
    source_base64: str | None = None,
    source_filename: str | None = None,
    media_type: str = "auto",
    clip_start: float | None = None,
    clip_duration: float | None = None,
    tags: list[str] | None = None,
    related: list[str] | None = None,
    private: bool = False,
    source_client: str = "",
    force: bool = False,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """压缩、校验配额并原子写入一条精选多模态记忆到 40_Media/YYYY/MM/。"""
    cfg = config.memory.media
    if not cfg.enabled:
        raise MediaError("精选多模态记忆功能已关闭（media.enabled=false）")

    clean_title = " ".join(str(title or "").split()).strip()
    clean_reason = " ".join(str(reason or "").split()).strip()
    clean_summary = " ".join(str(visual_summary or "").split()).strip()
    if not clean_title:
        raise MediaError("title 不能为空")
    if not clean_reason:
        raise MediaError("reason（为什么留它）不能为空")
    if not clean_summary:
        raise MediaError("visual_summary（画面/声音速写）不能为空")
    if len(clean_reason) > MAX_REASON_CHARS:
        clean_reason = clean_reason[: MAX_REASON_CHARS - 1].rstrip() + "…"
    if len(clean_summary) > MAX_SUMMARY_CHARS:
        clean_summary = clean_summary[: MAX_SUMMARY_CHARS - 1].rstrip() + "…"

    ts = now or dt.datetime.now().astimezone()
    profile_dir = config.profile_dir

    # 读取原始输入（支持本地文件路径或 base64）
    tmp_src_dir: tempfile.TemporaryDirectory[str] | None = None
    try:
        if source_path is not None and str(source_path).strip():
            src_p = Path(str(source_path).strip()).expanduser()
            if not src_p.is_file() or src_p.is_symlink():
                raise MediaError(f"找不到有效的媒体源文件: {src_p}")
            src_size = src_p.stat().st_size
            if src_size <= 0:
                raise MediaError("媒体源文件为空")
            if src_size > MAX_SOURCE_READ_BYTES:
                raise MediaError(f"媒体源文件超过读取上限（{src_size} > {MAX_SOURCE_READ_BYTES} bytes）")
            ext = src_p.suffix.lower()
            resolved_type = detect_media_type(ext, media_type)
            local_src_path = src_p
            raw_bytes = src_p.read_bytes() if resolved_type == "image" else b""
        elif source_base64:
            try:
                decoded = base64.b64decode(source_base64, validate=True)
            except Exception as exc:
                raise MediaError(f"source_base64 解码失败: {exc}") from exc
            if not decoded:
                raise MediaError("source_base64 解码后为空")
            if len(decoded) > MAX_SOURCE_READ_BYTES:
                raise MediaError("source_base64 超过读取上限")
            ext = Path(source_filename or "upload.bin").suffix.lower()
            resolved_type = detect_media_type(ext, media_type)
            raw_bytes = decoded
            if resolved_type in ("video", "audio"):
                tmp_src_dir = tempfile.TemporaryDirectory(prefix="agentbrain_b64_")
                local_src_path = Path(tmp_src_dir.name) / f"input{ext or '.bin'}"
                local_src_path.write_bytes(decoded)
            else:
                local_src_path = Path(source_filename or "upload.png")
        else:
            raise MediaError("必须提供 source_path 或 source_base64")

        # 压缩转码
        duration_sec: float | None = None
        if resolved_type == "image":
            out_bytes, out_ext = compress_image_to_webp(
                raw_bytes,
                max_edge=cfg.max_image_edge,
                max_bytes=cfg.max_image_bytes,
            )
        elif resolved_type == "video":
            out_bytes, out_ext, duration_sec = compress_video_to_mp4(
                local_src_path,
                cfg=cfg,
                clip_start=clip_start,
                clip_duration=clip_duration,
            )
        else:
            out_bytes, out_ext, duration_sec = compress_audio_to_mp3(
                local_src_path,
                cfg=cfg,
                clip_start=clip_start,
                clip_duration=clip_duration,
            )
    finally:
        if tmp_src_dir is not None:
            tmp_src_dir.cleanup()

    digest = hashlib.sha256(out_bytes).hexdigest()
    short_hash = digest[:8]
    lock_path = config.broker.state_dir / "locks" / f"media_{config.memory.profile}.lock"

    with file_lock(lock_path):
        # 幂等去重
        existing = _find_existing_by_sha256(profile_dir, cfg.root_dir, digest)
        if existing is not None:
            return {
                "status": "deduplicated",
                "deduplicated": True,
                "media_id": existing.media_id,
                "media_type": existing.media_type,
                "card_rel_path": existing.card_rel_path,
                "asset_rel_path": existing.asset_rel_path,
                "asset_abs_path": str((profile_dir / existing.asset_rel_path).resolve()),
                "size_bytes": existing.size_bytes,
                "duration_sec": existing.duration_sec,
            }

        # 月度软配额检查
        usage = compute_monthly_usage(profile_dir, cfg, ts.year, ts.month)
        if not force:
            if usage.item_count >= cfg.monthly_max_items:
                raise MediaQuotaError(
                    f"已达当月精选收藏条数上限（{usage.item_count}/{cfg.monthly_max_items}），"
                    "如需强制收藏请传入 force=true"
                )
            if usage.total_bytes + len(out_bytes) > cfg.monthly_max_bytes:
                raise MediaQuotaError(
                    f"超出当月精选收藏体积上限（{usage.total_bytes + len(out_bytes)}/{cfg.monthly_max_bytes} bytes），"
                    "如需强制收藏请传入 force=true"
                )

        date_compact = ts.strftime("%Y%m%d")
        media_id = f"{date_compact}-{short_hash}"
        slug = slugify_title(clean_title)
        stem = f"{media_id}-{slug}"
        target_dir = media_root_dir(profile_dir, cfg.root_dir) / f"{ts.year:04d}" / f"{ts.month:02d}"
        asset_filename = f"{stem}{out_ext}"
        card_filename = f"{stem}.md"
        asset_path = target_dir / asset_filename
        card_path = target_dir / card_filename

        clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()]
        clean_related = _normalize_related(related)
        created_iso = ts.isoformat(timespec="seconds")

        card_md = _render_media_card_md(
            media_id=media_id,
            title=clean_title,
            media_type=resolved_type,
            asset_filename=asset_filename,
            sha256=digest,
            size_bytes=len(out_bytes),
            duration_sec=duration_sec,
            created_iso=created_iso,
            source_client=source_client,
            private=bool(private),
            tags=clean_tags,
            related=clean_related,
            reason=clean_reason,
            visual_summary=clean_summary,
        )

        atomic_write_bytes(asset_path, out_bytes)
        atomic_write_text(card_path, card_md)

    card_rel = card_path.relative_to(profile_dir).as_posix()
    asset_rel = asset_path.relative_to(profile_dir).as_posix()
    return {
        "status": "saved",
        "deduplicated": False,
        "media_id": media_id,
        "media_type": resolved_type,
        "card_rel_path": card_rel,
        "asset_rel_path": asset_rel,
        "asset_abs_path": str(asset_path.resolve()),
        "size_bytes": len(out_bytes),
        "duration_sec": duration_sec,
    }


def delete_media(config: AppConfig, media_id: str) -> dict[str, Any]:
    """按 media_id 删除 Vault 中的媒体原件与元数据卡片。"""
    target_id = str(media_id or "").strip()
    if not target_id:
        raise MediaError("media_id 不能为空")

    cfg = config.memory.media
    profile_dir = config.profile_dir
    lock_path = config.broker.state_dir / "locks" / f"media_{config.memory.profile}.lock"

    with file_lock(lock_path):
        for card_path in iter_media_cards(profile_dir, cfg.root_dir):
            card = parse_media_card(card_path, profile_dir)
            if card is not None and card.media_id == target_id:
                asset_path = profile_dir / card.asset_rel_path
                _unlink_with_retry(card_path)
                _unlink_with_retry(asset_path)
                return {
                    "status": "deleted",
                    "deleted": True,
                    "media_id": target_id,
                    "card_rel_path": card.card_rel_path,
                    "asset_rel_path": card.asset_rel_path,
                }
    return {
        "status": "not_found",
        "deleted": False,
        "media_id": target_id,
    }
