#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""网易云音乐人批量上传与预检工具核心引擎 + CLI。

设计参照 EddydENA/fanqie-publisher：
1. GUI 与 CLI 共用同一套扫描、预检、配置、会话与 Playwright 上传逻辑；
2. 零额外第三方依赖（除 playwright>=1.40.0 外均使用 Python 3.10+ 标准库）；
3. 默认采用安全的「存草稿箱」模式，也支持「半自动预填」停在签约授权前；
4. 绝不自动越权签署独家协议、绝不绕过验证码、绝不隐瞒 AI 辅助创作属性。
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import os
import re
import struct
import sys
import time
import wave
from pathlib import Path
from typing import Any, Callable

# 项目根目录与默认数据文件位置
ROOT_DIR = Path(__file__).resolve().parent
CONFIG_FILE = ROOT_DIR / "config.json"
GUI_STATE_FILE = ROOT_DIR / ".gui_state.json"
AUTH_FILE_PREFIX = "auth_"
AUTH_FILE_SUFFIX = ".json"
DEFAULT_ACCOUNT = "default"

# 网易云音乐人后台 URL（2026-12-27 实测确认）
LOGIN_URL = (
    "https://music.163.com/#/login"
    "?targetUrl=https%3A%2F%2Fmusic.163.com%2Fst%2Fmusician"
)
MUSICIAN_HOME_URL = "https://music.163.com/st/musician"
UPLOAD_ENTRY_URL = "https://music.163.com/musician/artist/manage/album/uploadentry"
UPLOAD_ALBUM_URL = "https://music.163.com/musician/artist/manage/album/nalbum/songupload"
MANAGE_ALBUM_URL = "https://music.163.com/musician/artist/manage/album"

# 共享模式定义（GUI 与 CLI 必须共用同一份）
MODE_SPEC: dict[str, dict[str, Any]] = {
    "draft": {
        "label": "存草稿箱（推荐）",
        "description": "自动上传封面与音频、填写专辑与宣传文案，点击「保存至草稿箱」并核验结果",
        "requires_headed": False,
        "safe_default": True,
    },
    "stage": {
        "label": "半自动预填（停在签约前）",
        "description": "有头浏览器上传文件并填好全部字段后暂停，由你亲自核对 AI 声明与授权条款并提交",
        "requires_headed": True,
        "safe_default": True,
    },
    "publish": {
        "label": "直达非独家签约页（需短信验证）",
        "description": "自动创建新专辑、填齐标签与 AI 工具声明、推进到第3步并切换「非独家永久授权」，停在手机验证码前供你亲自确认提交",
        "requires_headed": True,
        "safe_default": False,
    },
}

# 默认配置项
DEFAULT_CONFIG: dict[str, Any] = {
    "delay_between_albums": 3,
    "headless": False,
    "max_retries": 2,
    "default_mode": "draft",
    "browser_timeout": 20000,
    "music_dir": "../首批试水作品",
    "use_ai": True,
    "ai_disclosure_text": "（本作品含 AI 辅助创作并经过人工筛选整理）",
    "auto_fill_promo": True,
    "default_release_date": "",
}

# 共享约束常量（2026-12-27 实测网易云普通专辑上传页提示）
SUPPORTED_AUDIO_EXTS = {".wav", ".mp3"}
SUPPORTED_IMAGE_EXTS = {".jpg", ".jpeg", ".png"}
MAX_AUDIO_BYTES = 200 * 1024 * 1024  # 平台限制：< 200MB
MIN_SAMPLE_RATE_HZ = 44100           # 平台要求：采样率 >= 44.1kHz
MIN_COVER_SIZE_PX = 640              # 平台要求：图片尺寸 >= 640x640
MAX_ALBUM_NAME_LEN = 50              # 平台输入框 placeholder 提示：50字以内
MIN_ALBUM_DESC_LEN = 10              # 平台输入框 placeholder 提示：10-2000字
MAX_ALBUM_DESC_LEN = 2000
MAX_AUDIO_FILES_PER_BATCH = 5        # 多曲目单批上传上限，实测每批 5 首最稳定

# Windows 下原子替换重试参数（规避杀毒/索引锁导致的 WinError 5/32）
RENAME_RETRIES = 6
RENAME_BACKOFF_S = (0.05, 0.1, 0.2, 0.4, 0.8, 1.2)

# 单张上传重试退避秒数
RETRY_BACKOFF_S = (2.0, 5.0, 10.0)

# 共享提示措辞（GUI 与 CLI 统一引用）
WORDING = {
    "no_albums": "未扫描到可上传的专辑或音频文件，请检查目录结构与扩展名（.wav / .mp3）。",
    "login_expired": "检测到会话已过期或被跳转回登录页，请先重新执行扫码登录。",
    "captcha_detected": "检测到安全验证/滑块弹窗，工具已按安全规范暂停，请手动完成后继续。",
    "ai_disclosure_added": "已自动追加 AI 辅助创作说明。",
    "audit_clean": "对账一致：本地所有待核对专辑均已在平台找到。",
}

# 封面匹配关键字
_COVER_KEYWORDS = ("封面", "cover", "folder", "front", "album")

# 匹配扁平命名格式：01_歌名_专辑名.wav 或 01_歌名.wav 或 01_歌名_封面.jpg
_FLAT_AUDIO_RE = re.compile(r"^(\d+)[_\-\s]+(.+)$")
_FLAT_COVER_RE = re.compile(r"^(\d+)[_\-\s]+.*(?:封面|cover)", re.IGNORECASE)
_INDEX_PREFIX_RE = re.compile(r"^(\d+)")

# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class AudioCheckResult:
    """单个音频文件的本地质检结果。"""

    path: Path
    ok: bool
    ext: str
    size_bytes: int
    sample_rate: int | None = None
    channels: int | None = None
    duration_sec: float | None = None
    issues: list[str] = dataclasses.field(default_factory=list)

    def summary_text(self) -> str:
        """返回适合 CLI/GUI 表格展示的简短摘要。"""
        size_mb = self.size_bytes / (1024 * 1024)
        ext_upper = self.ext.lstrip(".").upper()
        parts: list[str] = []
        if self.sample_rate:
            khz = self.sample_rate / 1000.0
            if khz.is_integer():
                parts.append(str(int(khz)) + "kHz")
            else:
                parts.append(f"{khz:.1f}kHz")
        parts.append(ext_upper)
        parts.append(f"{size_mb:.1f}MB")
        if self.duration_sec is not None:
            mins = int(self.duration_sec // 60)
            secs = int(round(self.duration_sec % 60))
            parts.append(f"{mins}:{secs:02d}")
        mark = "✓" if self.ok else "✗"
        return " ".join(parts) + " " + mark


@dataclasses.dataclass
class ImageCheckResult:
    """单张封面图片的本地质检结果。"""

    path: Path
    ok: bool
    ext: str
    size_bytes: int
    width: int | None = None
    height: int | None = None
    issues: list[str] = dataclasses.field(default_factory=list)

    def summary_text(self) -> str:
        """返回适合 CLI/GUI 表格展示的简短摘要。"""
        mark = "✓" if self.ok else "✗"
        if self.width and self.height:
            return f"{self.width}×{self.height} {mark}"
        return self.ext.lstrip(".").upper() + " " + mark


@dataclasses.dataclass
class TrackItem:
    """单曲轨道条目。"""

    title: str
    audio_path: Path
    audio_check: AudioCheckResult
    meta: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class AlbumItem:
    """待上传专辑条目（支持单曲专辑与多曲 EP）。"""

    index: int
    album_name: str
    tracks: list[TrackItem]
    cover_path: Path | None = None
    cover_check: ImageCheckResult | None = None
    description: str = ""
    release_date: str = ""
    promo_dm: str = ""
    promo_note: str = ""
    genre: str = ""
    source_dir: Path | None = None
    extra_meta: dict[str, Any] = dataclasses.field(default_factory=dict)

    @property
    def ok(self) -> bool:
        """判断是否全部通过本地发前预检。"""
        if not self.tracks:
            return False
        if not all(t.audio_check.ok for t in self.tracks):
            return False
        if self.cover_check is not None and not self.cover_check.ok:
            return False
        if not self.album_name or len(self.album_name) > MAX_ALBUM_NAME_LEN:
            return False
        return True

    def issues(self) -> list[str]:
        """汇总专辑级与所有轨/封面的预检问题。"""
        found: list[str] = []
        if not self.album_name:
            found.append("缺少专辑名称")
        elif len(self.album_name) > MAX_ALBUM_NAME_LEN:
            found.append(f"专辑名超过 {MAX_ALBUM_NAME_LEN} 字上限")
        if self.cover_path is None:
            found.append("缺少封面图（建议提供 >= 640×640 的 1:1 封面）")
        elif self.cover_check and not self.cover_check.ok:
            for item in self.cover_check.issues:
                found.append("封面：" + item)
        if not self.tracks:
            found.append("没有可用音轨")
        for track in self.tracks:
            if not track.audio_check.ok:
                for item in track.audio_check.issues:
                    found.append(f"音频[{track.audio_path.name}]：" + item)
        return found


# ---------------------------------------------------------------------------
# 原子文件读写、配置与多账号会话管理
# ---------------------------------------------------------------------------


def atomic_write_json(path: Path, data: Any) -> None:
    """原子写入 JSON 文件（带 Windows 文件锁指数退避重试）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp_path.write_text(payload, encoding="utf-8")

    last_err: Exception | None = None
    for attempt in range(RENAME_RETRIES):
        try:
            os.replace(str(tmp_path), str(path))
            return
        except PermissionError as exc:
            last_err = exc
            delay = RENAME_BACKOFF_S[min(attempt, len(RENAME_BACKOFF_S) - 1)]
            time.sleep(delay)
    # 若最终仍失败，清理残留 tmp 后抛出原异常
    if tmp_path.exists():
        try:
            tmp_path.unlink()
        except OSError:
            pass
    if last_err is not None:
        raise last_err


def read_json_safe(path: Path, default: Any) -> Any:
    """安全读取 JSON 文件，文件不存在或损坏时回退默认值。"""
    path = Path(path)
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def normalize_account_name(name: str) -> str:
    """规范化本地账号别名，避免非法文件名字符。"""
    cleaned = re.sub(r"[\\/:*?\"<>|\s]+", "_", name.strip()).strip("_.")
    return cleaned or DEFAULT_ACCOUNT


def auth_path_for(account: str, base_dir: Path | None = None) -> Path:
    """返回指定账号别名对应的 Playwright storage_state 文件路径。"""
    target_dir = base_dir if base_dir is not None else ROOT_DIR
    safe_name = normalize_account_name(account)
    return target_dir / (AUTH_FILE_PREFIX + safe_name + AUTH_FILE_SUFFIX)


def list_accounts(base_dir: Path | None = None) -> list[str]:
    """列出本地已保存会话的所有账号别名。"""
    target_dir = base_dir if base_dir is not None else ROOT_DIR
    if not target_dir.is_dir():
        return []
    names: list[str] = []
    for entry in sorted(target_dir.glob(AUTH_FILE_PREFIX + "*" + AUTH_FILE_SUFFIX)):
        stem = entry.name
        if stem.startswith(AUTH_FILE_PREFIX) and stem.endswith(AUTH_FILE_SUFFIX):
            acc = stem[len(AUTH_FILE_PREFIX) : -len(AUTH_FILE_SUFFIX)]
            if acc:
                names.append(acc)
    return names


def load_config(path: Path | None = None) -> dict[str, Any]:
    """加载配置文件并补齐默认字段。"""
    cfg_path = path if path is not None else CONFIG_FILE
    merged = dict(DEFAULT_CONFIG)
    raw = read_json_safe(cfg_path, {})
    if isinstance(raw, dict):
        for key, value in raw.items():
            merged[key] = value
    # 校验浏览器超时下限，防止误把秒当毫秒填入
    timeout_val = merged.get("browser_timeout", DEFAULT_CONFIG["browser_timeout"])
    if not isinstance(timeout_val, (int, float)) or timeout_val < 1000:
        merged["browser_timeout"] = DEFAULT_CONFIG["browser_timeout"]
    if merged.get("default_mode") not in MODE_SPEC:
        merged["default_mode"] = DEFAULT_CONFIG["default_mode"]
    return merged


def save_config(cfg: dict[str, Any], path: Path | None = None) -> None:
    """保存配置文件（原子写入）。"""
    cfg_path = path if path is not None else CONFIG_FILE
    atomic_write_json(cfg_path, cfg)


def load_gui_state(path: Path | None = None) -> dict[str, Any]:
    """加载 GUI 上次运行状态。"""
    st_path = path if path is not None else GUI_STATE_FILE
    raw = read_json_safe(st_path, {})
    return raw if isinstance(raw, dict) else {}


def save_gui_state(state: dict[str, Any], path: Path | None = None) -> None:
    """保存 GUI 上次运行状态。"""
    st_path = path if path is not None else GUI_STATE_FILE
    atomic_write_json(st_path, state)


def ensure_ai_disclosure(description: str, use_ai: bool, disclosure_text: str) -> str:
    """若启用 AI 申报，在描述中防重复追加合规披露语。"""
    desc = (description or "").strip()
    if not use_ai:
        return desc
    marker = (disclosure_text or "").strip()
    if not marker:
        return desc
    # 若已包含明确 AI 创作字样，则不重复叠加
    if "AI" in desc or "人工智能" in desc:
        return desc
    if not desc:
        return marker
    return desc + marker


# ---------------------------------------------------------------------------
# 媒体文件二进制头解析与合规预检（纯标准库）
# ---------------------------------------------------------------------------


def _read_png_dimensions(data: bytes) -> tuple[int, int] | None:
    """解析 PNG 文件头 IHDR 获取真实宽高。"""
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    if data[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", data[16:24])
    return int(width), int(height)


def _read_jpeg_dimensions(path: Path) -> tuple[int, int] | None:
    """流式扫描 JPEG 段标记（SOF0/SOF1/SOF2）获取真实宽高。"""
    sof_markers = {
        0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
        0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
    }
    try:
        with path.open("rb") as fp:
            if fp.read(2) != b"\xff\xd8":
                return None
            while True:
                byte = fp.read(1)
                if not byte:
                    return None
                if byte != b"\xff":
                    continue
                # 跳过连续填充 0xFF
                marker = fp.read(1)
                while marker == b"\xff":
                    marker = fp.read(1)
                if not marker:
                    return None
                code = marker[0]
                if code in (0xD8, 0xD9) or (0xD0 <= code <= 0xD7) or code == 0x01:
                    continue
                length_bytes = fp.read(2)
                if len(length_bytes) != 2:
                    return None
                seg_len = struct.unpack(">H", length_bytes)[0]
                if seg_len < 2:
                    return None
                if code in sof_markers:
                    payload = fp.read(5)
                    if len(payload) != 5:
                        return None
                    height, width = struct.unpack(">HH", payload[1:5])
                    return int(width), int(height)
                fp.seek(seg_len - 2, os.SEEK_CUR)
    except OSError:
        return None


def inspect_image_file(path: Path) -> ImageCheckResult:
    """检查封面图格式、体积及像素尺寸是否符合网易云要求。"""
    p = Path(path)
    ext = p.suffix.lower()
    issues: list[str] = []
    if not p.is_file():
        return ImageCheckResult(path=p, ok=False, ext=ext, size_bytes=0, issues=["文件不存在"])
    size_bytes = p.stat().st_size
    if size_bytes <= 0:
        return ImageCheckResult(path=p, ok=False, ext=ext, size_bytes=0, issues=["文件为空"])
    if ext not in SUPPORTED_IMAGE_EXTS:
        issues.append(f"不支持的图片格式 {ext}（需为 jpg/jpeg/png）")

    dims: tuple[int, int] | None = None
    if ext == ".png":
        with p.open("rb") as fp:
            dims = _read_png_dimensions(fp.read(32))
    elif ext in (".jpg", ".jpeg"):
        dims = _read_jpeg_dimensions(p)

    width: int | None = None
    height: int | None = None
    if dims is None:
        issues.append("无法解析图片像素尺寸（文件可能已损坏）")
    else:
        width, height = dims
        if width < MIN_COVER_SIZE_PX or height < MIN_COVER_SIZE_PX:
            issues.append(
                f"尺寸过小 ({width}×{height})，平台要求至少 {MIN_COVER_SIZE_PX}×{MIN_COVER_SIZE_PX}"
            )

    return ImageCheckResult(
        path=p,
        ok=(len(issues) == 0),
        ext=ext,
        size_bytes=size_bytes,
        width=width,
        height=height,
        issues=issues,
    )


def inspect_audio_file(path: Path) -> AudioCheckResult:
    """检查音频文件格式、体积及 WAV 采样率/时长是否符合网易云要求。"""
    p = Path(path)
    ext = p.suffix.lower()
    issues: list[str] = []
    if not p.is_file():
        return AudioCheckResult(path=p, ok=False, ext=ext, size_bytes=0, issues=["文件不存在"])
    size_bytes = p.stat().st_size
    if size_bytes <= 0:
        return AudioCheckResult(path=p, ok=False, ext=ext, size_bytes=0, issues=["文件为空"])
    if ext not in SUPPORTED_AUDIO_EXTS:
        issues.append(f"不支持的音频格式 {ext}（需为 .wav 或 .mp3）")
    if size_bytes >= MAX_AUDIO_BYTES:
        mb = size_bytes / (1024 * 1024)
        issues.append(f"文件体积过大 ({mb:.1f}MB)，平台限制 < 200MB")

    sample_rate: int | None = None
    channels: int | None = None
    duration_sec: float | None = None
    if ext == ".wav":
        try:
            with wave.open(str(p), "rb") as wf:
                sample_rate = wf.getframerate()
                channels = wf.getnchannels()
                n_frames = wf.getnframes()
                if sample_rate > 0:
                    duration_sec = n_frames / float(sample_rate)
            if sample_rate < MIN_SAMPLE_RATE_HZ:
                issues.append(
                    f"采样率过低 ({sample_rate}Hz)，平台要求 >= {MIN_SAMPLE_RATE_HZ}Hz"
                )
        except (wave.Error, EOFError, OSError) as exc:
            issues.append("WAV 文件头解析失败：" + str(exc))

    return AudioCheckResult(
        path=p,
        ok=(len(issues) == 0),
        ext=ext,
        size_bytes=size_bytes,
        sample_rate=sample_rate,
        channels=channels,
        duration_sec=duration_sec,
        issues=issues,
    )


# ---------------------------------------------------------------------------
# 目录扫描、自然排序与筛选器（兼容子目录专辑模式 + 扁平编号配对模式）
# ---------------------------------------------------------------------------


def natural_sort_key(text: str) -> list[Any]:
    """自然排序键：把连续数字转为整数比较，避免 10 排在 2 前面。"""
    parts = re.split(r"(\d+)", text)
    return [int(part) if part.isdigit() else part.lower() for part in parts]


def parse_index_filter(spec: str) -> set[int] | None:
    """解析序号筛选器，支持与 fanqie-publisher 同款语法。

    示例：
    - "" / "all" -> None（不过滤）
    - "1" -> {1}
    - "1-3" -> {1, 2, 3}
    - "1,3,5-7" -> {1, 3, 5, 6, 7}
    - "<=2" -> 表示 {1, 2}（若需要支持上限，直接展开 1..2）
    """
    raw = (spec or "").strip()
    if not raw or raw.lower() == "all":
        return None
    normalized = raw.replace("，", ",").replace("～", "-").replace("~", "-")
    selected: set[int] = set()
    for token in normalized.split(","):
        tok = token.strip()
        if not tok:
            continue
        if tok.startswith("<="):
            num_str = tok[2:].strip()
            if not num_str.isdigit():
                raise ValueError("无法解析筛选表达式：" + tok)
            upper = int(num_str)
            if upper < 1:
                raise ValueError("上限必须 >= 1：" + tok)
            selected.update(range(1, upper + 1))
        elif "-" in tok:
            pieces = tok.split("-", 1)
            if len(pieces) != 2 or not pieces[0].strip().isdigit() or not pieces[1].strip().isdigit():
                raise ValueError("无法解析区间：" + tok)
            start = int(pieces[0].strip())
            end = int(pieces[1].strip())
            if start > end:
                start, end = end, start
            selected.update(range(start, end + 1))
        elif tok.isdigit():
            selected.add(int(tok))
        else:
            raise ValueError("无法解析筛选表达式：" + tok)
    return selected


def _build_default_copy(album_name: str, track_title: str) -> tuple[str, str, str]:
    """为未提供 album.json 的作品生成场景化默认描述与宣传文案。"""
    desc = (
        f"《{album_name}》收录静谧治愈氛围纯音乐《{track_title}》。"
        "适合学习、办公、阅读、深夜独处或安静放空时循环播放。"
    )
    dm = f"新作品《{track_title}》已收录在专辑《{album_name}》，戴上耳机安静听一会儿吧。"
    note = (
        f"#治愈系纯音乐# #{album_name}# 新作品《{track_title}》上线，"
        "愿这首安静的旋律陪你度过松弛的片刻。"
    )
    return desc, dm, note


def _find_best_cover(image_files: list[Path]) -> Path | None:
    """从图片列表中优先挑选名称含封面关键词的图片。"""
    if not image_files:
        return None
    for img in image_files:
        low = img.stem.lower()
        if any(kw in low for kw in _COVER_KEYWORDS):
            return img
    return image_files[0]


def _scan_subfolder_album(sub_dir: Path, fallback_index: int) -> AlbumItem | None:
    """扫描单个子文件夹作为一张专辑（支持可选 album.json）。"""
    files = [p for p in sub_dir.iterdir() if p.is_file()]
    audios = sorted(
        [p for p in files if p.suffix.lower() in SUPPORTED_AUDIO_EXTS],
        key=lambda p: natural_sort_key(p.name),
    )
    if not audios:
        return None

    meta_path = sub_dir / "album.json"
    meta = read_json_safe(meta_path, {})
    if not isinstance(meta, dict):
        meta = {}

    images = sorted(
        [p for p in files if p.suffix.lower() in SUPPORTED_IMAGE_EXTS],
        key=lambda p: natural_sort_key(p.name),
    )
    cover_path: Path | None = None
    if meta.get("cover"):
        candidate = sub_dir / str(meta["cover"])
        if candidate.is_file():
            cover_path = candidate
    if cover_path is None:
        cover_path = _find_best_cover(images)

    cover_check = inspect_image_file(cover_path) if cover_path else None
    tracks_meta_raw = meta.get("tracks_meta", [])
    meta_by_file: dict[str, dict[str, Any]] = {}
    meta_list: list[dict[str, Any]] = []
    if isinstance(tracks_meta_raw, list):
        for entry in tracks_meta_raw:
            if isinstance(entry, dict):
                meta_list.append(entry)
                if entry.get("file"):
                    meta_by_file[str(entry["file"])] = entry

    tracks: list[TrackItem] = []
    for idx, audio in enumerate(audios):
        t_meta = meta_by_file.get(audio.name)
        if t_meta is None and idx < len(meta_list):
            t_meta = meta_list[idx]
        t_meta = t_meta or {}
        stem = re.sub(r"^\d+[_\-\s]+", "", audio.stem).strip() or audio.stem
        final_title = str(t_meta.get("title") or stem).strip()
        tracks.append(
            TrackItem(
                title=final_title,
                audio_path=audio,
                audio_check=inspect_audio_file(audio),
                meta=t_meta,
            )
        )

    album_name = str(meta.get("album_name") or sub_dir.name).strip()
    default_desc, default_dm, default_note = _build_default_copy(album_name, tracks[0].title)
    idx_match = _INDEX_PREFIX_RE.match(sub_dir.name)
    album_idx = int(meta["index"]) if str(meta.get("index", "")).isdigit() else (
        int(idx_match.group(1)) if idx_match else fallback_index
    )

    return AlbumItem(
        index=album_idx,
        album_name=album_name,
        tracks=tracks,
        cover_path=cover_path,
        cover_check=cover_check,
        description=str(meta.get("description") or default_desc),
        release_date=str(meta.get("release_date") or ""),
        promo_dm=str(meta.get("promo_dm") or default_dm),
        promo_note=str(meta.get("promo_note") or default_note),
        genre=str(meta.get("genre") or ""),
        source_dir=sub_dir,
        extra_meta=meta,
    )


def _scan_flat_albums(root_dir: Path, start_index: int) -> list[AlbumItem]:
    """扫描根目录下的扁平音频文件并按数字前缀自动配对封面。

    开箱兼容如：
    - 01_檐下雨落茶烟起_雨夜茶室.wav + 01_檐下雨落茶烟起_封面.jpg
    """
    files = [p for p in root_dir.iterdir() if p.is_file()]
    audios = sorted(
        [p for p in files if p.suffix.lower() in SUPPORTED_AUDIO_EXTS],
        key=lambda p: natural_sort_key(p.name),
    )
    if not audios:
        return []

    images = sorted(
        [p for p in files if p.suffix.lower() in SUPPORTED_IMAGE_EXTS],
        key=lambda p: natural_sort_key(p.name),
    )

    # 支持可选 tracks.json 覆盖元数据（按文件名或序号键匹配）
    meta_map = read_json_safe(root_dir / "tracks.json", {})
    if not isinstance(meta_map, dict):
        meta_map = {}

    # 建立编号前缀 -> 封面图映射
    cover_by_prefix: dict[str, Path] = {}
    for img in images:
        m_cover = _FLAT_COVER_RE.match(img.stem)
        if m_cover:
            cover_by_prefix.setdefault(m_cover.group(1), img)
        else:
            m_any = _INDEX_PREFIX_RE.match(img.stem)
            if m_any:
                cover_by_prefix.setdefault(m_any.group(1), img)

    items: list[AlbumItem] = []
    next_idx = start_index
    for audio in audios:
        stem = audio.stem
        m = _FLAT_AUDIO_RE.match(stem)
        prefix = ""
        if m:
            prefix = m.group(1)
            body = m.group(2)
            album_idx = int(prefix)
        else:
            body = stem
            album_idx = next_idx
            next_idx += 1

        # 拆解 歌名_专辑名
        if "_" in body:
            parts = [pt.strip() for pt in body.split("_") if pt.strip()]
            track_title = parts[0]
            album_name = parts[-1] if len(parts) >= 2 else parts[0]
        else:
            track_title = body.strip()
            album_name = track_title

        override: dict[str, Any] = {}
        for key in (audio.name, stem, prefix, str(album_idx)):
            if key and isinstance(meta_map.get(key), dict):
                override = meta_map[key]
                break

        cover_path = cover_by_prefix.get(prefix) if prefix else None
        if override.get("cover"):
            cand = root_dir / str(override["cover"])
            if cand.is_file():
                cover_path = cand
        if cover_path is None and len(audios) == 1:
            cover_path = _find_best_cover(images)

        final_album_name = str(override.get("album_name") or album_name).strip()
        final_track_title = str(override.get("title") or track_title).strip()
        default_desc, default_dm, default_note = _build_default_copy(
            final_album_name, final_track_title
        )

        track_item = TrackItem(
            title=final_track_title,
            audio_path=audio,
            audio_check=inspect_audio_file(audio),
        )
        items.append(
            AlbumItem(
                index=album_idx,
                album_name=final_album_name,
                tracks=[track_item],
                cover_path=cover_path,
                cover_check=inspect_image_file(cover_path) if cover_path else None,
                description=str(override.get("description") or default_desc),
                release_date=str(override.get("release_date") or ""),
                promo_dm=str(override.get("promo_dm") or default_dm),
                promo_note=str(override.get("promo_note") or default_note),
                genre=str(override.get("genre") or ""),
                source_dir=root_dir,
                extra_meta=override,
            )
        )
    return items


def scan_music_dir(root_dir: Path | str, index_filter: set[int] | None = None) -> list[AlbumItem]:
    """扫描音乐目录并完成自动配对与本地预检。

    顺序规则：本级扁平文件在前，子文件夹专辑按自然顺序在后；支持按序号集合过滤。
    """
    target = Path(root_dir).expanduser().resolve()
    if not target.is_dir():
        raise FileNotFoundError("音乐目录不存在：" + str(target))

    albums: list[AlbumItem] = []
    albums.extend(_scan_flat_albums(target, start_index=1))

    sub_dirs = sorted(
        [p for p in target.iterdir() if p.is_dir() and not p.name.startswith(".")],
        key=lambda p: natural_sort_key(p.name),
    )
    next_idx = max((a.index for a in albums), default=0) + 1
    for sub in sub_dirs:
        item = _scan_subfolder_album(sub, fallback_index=next_idx)
        if item is not None:
            albums.append(item)
            next_idx = max(next_idx, item.index) + 1

    albums.sort(key=lambda a: (a.index, natural_sort_key(a.album_name)))
    if index_filter is not None:
        albums = [a for a in albums if a.index in index_filter]
    return albums


# ---------------------------------------------------------------------------
# 平台对账逻辑（纯函数，便于单元测试）
# ---------------------------------------------------------------------------


def reconcile_albums(
    local_albums: list[AlbumItem], remote_names: list[str]
) -> tuple[list[AlbumItem], list[AlbumItem]]:
    """比对本地专辑列表与平台已存在专辑名列表，返回 (已找到, 缺失)。"""
    norm_remote = {re.sub(r"\s+", "", name).lower() for name in remote_names if name}
    matched: list[AlbumItem] = []
    missing: list[AlbumItem] = []
    for album in local_albums:
        key = re.sub(r"\s+", "", album.album_name).lower()
        if key in norm_remote:
            matched.append(album)
        else:
            missing.append(album)
    return matched, missing


# ---------------------------------------------------------------------------
# Playwright 浏览器自动化引擎
# ---------------------------------------------------------------------------


def _import_playwright() -> Any:
    """延迟导入 Playwright，使离线 scan/tests 无须启动浏览器环境。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "未安装 playwright，请先执行：python -m pip install -r requirements.txt "
            "&& python -m playwright install chromium"
        ) from exc
    return sync_playwright


def _is_login_page(url: str) -> bool:
    """判断当前 URL 是否跳转到网易云登录页。"""
    low = (url or "").lower()
    return "/login" in low or "login?targeturl=" in low


def has_netease_login_cookie(cookies: list[dict[str, Any]]) -> bool:
    """检查 Cookie 列表中是否存在网易云核心登录凭证 MUSIC_U。"""
    for item in cookies:
        if not isinstance(item, dict):
            continue
        if item.get("name") != "MUSIC_U":
            continue
        val = str(item.get("value") or "").strip()
        if not val:
            continue
        domain = str(item.get("domain") or "").lower()
        if not domain or "163.com" in domain:
            return True
    return False


def is_context_logged_in(context: Any) -> tuple[bool, str]:
    """综合判断 Playwright 浏览器上下文是否已完成网易云音乐人登录。

    优先检查 MUSIC_U 登录 Cookie（兼容 SPA Hash 路由未跳转、微信扫码新开标签页等情况），
    再检查所有未关闭标签页 URL；前两项均未命中时主动探访一次音乐人首页复核。
    """
    try:
        if has_netease_login_cookie(context.cookies()):
            return True, "检测到 MUSIC_U 登录凭证"
    except Exception:
        pass

    pages = []
    try:
        pages = [pg for pg in context.pages if not pg.is_closed()]
    except Exception:
        pages = []

    for pg in pages:
        try:
            url = str(pg.url or "")
        except Exception:
            continue
        low = url.lower()
        if ("/st/musician" in low or "/musician/" in low) and not _is_login_page(low):
            return True, "检测到音乐人后台页面"

    cur_url = ""
    if pages:
        probe = pages[0]
        try:
            cur_url = str(probe.url or "")
            probe.goto(MUSICIAN_HOME_URL, wait_until="domcontentloaded", timeout=15000)
            time.sleep(2.0)
            cur_url = str(probe.url or "")
            if has_netease_login_cookie(context.cookies()):
                return True, "复核后检测到 MUSIC_U 登录凭证"
            low = cur_url.lower()
            if ("/st/musician" in low or "/musician/" in low) and not _is_login_page(low):
                return True, "复核后已进入音乐人后台"
        except Exception:
            pass

    return False, f"未检测到 MUSIC_U 登录凭证，当前页面：{cur_url or '未知'}"


def _has_captcha_modal(page: Any) -> bool:
    """粗略检测页面是否弹出可见的验证码/滑块安全框。"""
    try:
        return bool(
            page.evaluate(
                """() => {
                    const els = document.querySelectorAll(
                        '.yidun_popup, .yidun_modal, iframe[src*="captcha"], [class*="captcha-modal"]'
                    );
                    for (const el of els) {
                        const st = window.getComputedStyle(el);
                        if (st.display !== 'none' && st.visibility !== 'hidden' && el.offsetHeight > 40) {
                            return true;
                        }
                    }
                    return false;
                }"""
            )
        )
    except Exception:
        return False


def _fill_react_input(page: Any, selector: str, value: str) -> bool:
    """兼容 React 受控组件的输入赋值方式。"""
    return bool(
        page.evaluate(
            """([sel, val]) => {
                const el = document.querySelector(sel);
                if (!el) return false;
                const proto = el.tagName === 'TEXTAREA'
                    ? window.HTMLTextAreaElement.prototype
                    : window.HTMLInputElement.prototype;
                const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
                setter.call(el, val);
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
                return true;
            }""",
            [selector, value],
        )
    )


def login_account(
    account: str = DEFAULT_ACCOUNT,
    log_fn: Callable[[str], None] = print,
    wait_callback: Callable[[], bool | None] | None = None,
) -> Path | None:
    """打开有头浏览器让用户扫码登录网易云音乐人并原子保存会话。

    wait_callback 返回 False 表示用户主动取消登录，此时安全关闭浏览器不保存会话。
    """
    sync_playwright = _import_playwright()
    auth_path = auth_path_for(account)
    log_fn(f"正在打开浏览器，请用网易云 APP 或微信扫码登录账号 [{account}] ...")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=30000)
        # 确保弹出的扫码登录浏览器窗口置顶显示，避免被其他窗口遮挡
        try:
            page.bring_to_front()
        except Exception:
            pass

        if wait_callback is not None:
            proceed = wait_callback()
            if proceed is False:
                browser.close()
                log_fn("已取消登录，未保存会话。")
                return None
        else:
            log_fn("请在弹出的浏览器中完成扫码登录，进入音乐人后台后回到此处按 Enter 保存会话...")
            try:
                input()
            except EOFError:
                # 无交互终端时自动轮询等待最多 180 秒，以 MUSIC_U Cookie 为准
                deadline = time.time() + 180
                while time.time() < deadline:
                    try:
                        if has_netease_login_cookie(context.cookies()):
                            break
                    except Exception:
                        pass
                    time.sleep(2)

        logged_in, reason = is_context_logged_in(context)
        if not logged_in:
            browser.close()
            raise RuntimeError(reason + "；未保存会话，请确认登录成功后再试。")

        log_fn(f"登录态核验通过：{reason}")
        state = context.storage_state()
        atomic_write_json(auth_path, state)
        browser.close()

    log_fn(f"登录会话已保存：{auth_path}")
    return auth_path


def _wait_upload_idle(page: Any, timeout_sec: float = 180.0) -> None:
    """等待页面上传进度条/loading 图标及「正在上传XX%」文案结束。

    2026-12-27 实测确认：网易云普通专辑页上传 40.9MB WAV 时会显示「正在上传29%」，
    且无 .ant-progress-active 类名，因此必须同时检查页面文本中的「正在上传」。
    """
    deadline = time.time() + timeout_sec
    time.sleep(2.0)
    while time.time() < deadline:
        busy = False
        try:
            busy = bool(
                page.evaluate(
                    """() => {
                        const bars = document.querySelectorAll('.ant-progress-active, .uploading, [aria-label*="loading"]');
                        for (const el of bars) {
                            const r = el.getBoundingClientRect();
                            if (r.width > 0 && r.height > 0) return true;
                        }
                        const body = document.body ? (document.body.innerText || '') : '';
                        if (/正在上传\\s*\\d*%?/.test(body)) return true;
                        return false;
                    }"""
                )
            )
        except Exception:
            busy = False
        if not busy:
            return
        time.sleep(2.0)


def _confirm_cover_crop_modal(page: Any, timeout_sec: float = 15.0) -> bool:
    """自动确认封面上传后弹出的「编辑封面」裁剪弹窗。

    2026-12-27 实测确认：上传 1:1 封面图后会弹出标题为「编辑封面」的模态框，
    必须点击其中的「保 存」按钮才能生效并关闭弹窗。
    """
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        try:
            clicked = bool(
                page.evaluate(
                    """() => {
                        const modals = Array.from(document.querySelectorAll('.ant-modal, [role=dialog]'));
                        for (const m of modals) {
                            const txt = m.innerText || '';
                            if (!txt.includes('编辑封面')) continue;
                            const st = window.getComputedStyle(m);
                            if (st.display === 'none' || st.visibility === 'hidden') continue;
                            const btn = Array.from(m.querySelectorAll('button')).find(
                                b => b.innerText.replace(/\\s+/g, '') === '保存'
                            );
                            if (btn && !btn.disabled) {
                                btn.click();
                                return true;
                            }
                        }
                        return false;
                    }"""
                )
            )
            if clicked:
                time.sleep(2.0)
                return True
        except Exception:
            pass
        time.sleep(0.8)
    return False


def activate_new_album_form(page: Any) -> bool:
    """触发「选择专辑 → 创建新专辑」进入新建专辑编辑态。

    2026-12-27 实测确认：li[value='create'] 的 React onClick 依赖 nativeEvent.stopPropagation，
    直接通过 __reactEventHandlers 传入完整事件对象可稳定展开 .albumform。
    """
    sel = page.locator("input[placeholder='选择专辑']")
    if sel.count() == 0:
        return False
    sel.click()
    time.sleep(0.8)
    triggered = bool(
        page.evaluate(
            """() => {
                const li = document.querySelector("li[value='create']");
                if (!li) return false;
                const lk = Object.keys(li).find(x => x.startsWith('__reactEventHandlers'));
                if (!lk || typeof li[lk].onClick !== 'function') return false;
                li[lk].onClick({
                    preventDefault(){}, stopPropagation(){},
                    nativeEvent: { preventDefault(){}, stopPropagation(){}, stopImmediatePropagation(){} },
                    target: li, currentTarget: li
                });
                return true;
            }"""
        )
    )
    if not triggered:
        return False
    time.sleep(1.0)
    disp = str(
        page.evaluate(
            "() => { const f = document.querySelector('.albumform'); return f ? getComputedStyle(f).display : 'none'; }"
        )
    )
    return disp != "none"


def _close_all_dropdowns(page: Any) -> None:
    """失焦并点击空白标题处，确保 AntD v3 多选下拉框收起不遮挡后续字段。"""
    try:
        page.evaluate(
            """() => {
                if (document.activeElement) document.activeElement.blur();
                const h4 = document.querySelector('h4');
                if (h4) h4.click();
                else document.body.click();
            }"""
        )
    except Exception:
        pass
    time.sleep(0.3)


def _select_language_tag(page: Any, lang_label: str) -> bool:
    """通过 aria-controls 精确选中语种下拉选项（如「纯音乐」）。

    2026-12-27 实测确认：语种框为 AntD v3 多选下拉，选完不会自动收起，必须手动关闭。
    """
    combo = page.locator("[data-schemaform-field='language'] [role='combobox']").first
    if combo.count() == 0:
        return False
    combo.scroll_into_view_if_needed()
    combo.click()
    time.sleep(0.5)
    ctrl_id = combo.get_attribute("aria-controls")
    ok = bool(
        page.evaluate(
            """([cid, tgt]) => {
                const c = cid ? document.getElementById(cid) : null;
                if (!c) return false;
                const li = Array.from(c.querySelectorAll('li')).find(e => (e.innerText || '').trim() === tgt);
                if (!li) return false;
                if (li.getAttribute('aria-selected') !== 'true') li.click();
                return true;
            }""",
            [ctrl_id, lang_label],
        )
    )
    time.sleep(0.3)
    _close_all_dropdowns(page)
    return ok


def _select_custom_tag_field(page: Any, field_name: str, targets: list[str]) -> list[str]:
    """选择网易云自定义标签下拉项（曲风/情绪/场景）。

    2026-12-27 实测确认：这些下拉面板没有挂载 aria-controls ID，需取最后一个可见 .ant-select-dropdown。
    """
    if not targets:
        return []
    combo = page.locator(f"[data-schemaform-field='{field_name}'] [role='combobox']").first
    if combo.count() == 0:
        return []
    _close_all_dropdowns(page)
    combo.scroll_into_view_if_needed()
    combo.click(force=True)
    time.sleep(0.5)
    picked: list[str] = []
    for tgt in targets:
        hit = page.evaluate(
            """(t) => {
                const dds = Array.from(document.querySelectorAll('.ant-select-dropdown'))
                    .filter(d => !d.classList.contains('ant-select-dropdown-hidden')
                        && window.getComputedStyle(d).display !== 'none'
                        && d.getBoundingClientRect().height > 20);
                const dd = dds.length ? dds[dds.length - 1] : null;
                if (!dd) return null;
                const nodes = Array.from(dd.querySelectorAll('li, div, span, p'))
                    .filter(el => el.children.length === 0 && el.getBoundingClientRect().height > 0);
                const item = nodes.find(el => (el.innerText || '').trim() === t);
                if (item) {
                    item.scrollIntoView({block: 'nearest'});
                    item.click();
                    return t;
                }
                return null;
            }""",
            tgt,
        )
        if hit:
            picked.append(str(hit))
        time.sleep(0.3)
    _close_all_dropdowns(page)
    return picked


def select_existing_album(page: Any, album_name: str) -> bool:
    """在普通专辑上传页选中已有专辑（用于向已上架专辑批量追加新曲目）。

    2026-12-27 实测确认：下拉框中的专辑项为 <li value="<album_id>">，
    排除 value="create" 项后触发完整 React onClick 合成事件即可稳定选中。
    """
    sel = page.locator("input[placeholder='选择专辑']")
    if sel.count() == 0:
        return False
    sel.click()
    time.sleep(1.0)
    picked = bool(
        page.evaluate(
            """(tgtName) => {
                const items = Array.from(document.querySelectorAll('.albuminfobar-selector-list li'))
                    .filter(li => li.getAttribute('value') && li.getAttribute('value') !== 'create');
                const hit = items.find(li => (li.innerText || '').includes(tgtName));
                if (!hit) return false;
                const lk = Object.keys(hit).find(x => x.startsWith('__reactEventHandlers'));
                if (lk && typeof hit[lk].onClick === 'function') {
                    hit[lk].onClick({
                        preventDefault(){}, stopPropagation(){},
                        nativeEvent: { preventDefault(){}, stopPropagation(){}, stopImmediatePropagation(){} },
                        target: hit, currentTarget: hit
                    });
                    return true;
                }
                hit.click();
                return true;
            }""",
            album_name,
        )
    )
    time.sleep(1.2)
    return picked


def _select_ai_tool_other(page: Any, tool_name: str = "Google Lyria 4") -> None:
    """选择 AI 生成工具为「其他」并填入实际模型名称。"""
    ai_sel = page.locator("[data-schemaform-field='aiTag'] .ant-select").first
    if ai_sel.count() > 0:
        ai_sel.scroll_into_view_if_needed()
        ai_sel.click()
        time.sleep(0.4)
        page.evaluate(
            """() => {
                const li = Array.from(document.querySelectorAll('.ant-select-dropdown li')).find(
                    e => (e.innerText || '').trim() === '其他' && e.getBoundingClientRect().height > 0
                );
                if (li) li.click();
            }"""
        )
        time.sleep(0.4)
    _fill_react_input(page, "input[placeholder*='其他AI工具']", tool_name)


def _load_song_from_draft(page: Any, title_keyword: str) -> bool:
    """从草稿箱弹窗中按歌名关键词勾选并加载已有音轨。"""
    link = page.get_by_text("从草稿箱选择").first
    if link.count() == 0:
        return False
    link.click()
    time.sleep(1.5)
    ok = bool(
        page.evaluate(
            """(kw) => {
                const modal = Array.from(document.querySelectorAll('.ant-modal')).find(
                    m => (m.innerText || '').includes('从草稿箱中选择歌曲')
                );
                if (!modal) return false;
                const target = Array.from(modal.querySelectorAll('tr')).find(
                    r => (r.innerText || '').includes(kw)
                );
                if (!target) return false;
                const cb = target.querySelector('input[type=checkbox]');
                if (cb && !cb.checked) cb.click();
                const btn = Array.from(modal.querySelectorAll('button')).find(
                    b => b.innerText.replace(/\\s+/g, '') === '确定'
                );
                if (!btn || btn.disabled) return false;
                btn.click();
                return true;
            }""",
            title_keyword,
        )
    )
    if ok:
        time.sleep(2.5)
    return ok


def _select_non_exclusive_authorization(page: Any) -> bool:
    """在第 3 步签约授权页中主动切换为「非独家永久授权」（避免默认落入独家3年）。"""
    return bool(
        page.evaluate(
            """() => {
                const cards = Array.from(document.querySelectorAll('div')).filter(
                    d => (d.innerText || '').includes('非独家永久授权')
                      && !(d.innerText || '').includes('独家3年')
                      && d.getBoundingClientRect().width > 120
                      && d.getBoundingClientRect().height > 60
                );
                if (!cards.length) return false;
                const card = cards[cards.length - 1];
                card.scrollIntoView({block: 'center'});
                card.click();
                return true;
            }"""
        )
    )


def chunk_audio_paths(paths: list[str], batch_size: int = MAX_AUDIO_FILES_PER_BATCH) -> list[list[str]]:
    """将待上传音频路径列表按固定批大小切分，避免单批过大触发前端超时。"""
    step = max(1, int(batch_size))
    return [paths[i : i + step] for i in range(0, len(paths), step)]


def match_track_meta(
    raw_name: str,
    head_text: str,
    tracks: list[TrackItem],
    fallback_idx: int,
) -> TrackItem:
    """按卡片内原歌名/文件名反推匹配 TrackItem，规避多文件并发上传完成先后乱序。"""
    raw = str(raw_name or "")
    head = str(head_text or "")
    for track in tracks:
        stem = track.audio_path.stem
        if (track.title and track.title in raw) or (stem and (stem in raw or stem in head)):
            return track
    safe_idx = max(0, min(fallback_idx, len(tracks) - 1))
    return tracks[safe_idx]


def tag_song_cards(page: Any) -> list[dict[str, Any]]:
    """定位页面内全部独立歌曲卡片并标记 data-nm-card-idx。

    2026-12-27 实测确认：多曲目上传后各歌曲卡片均在列表容器（CSS Module 哈希类名）下
    同时展开并独立持有 [data-schemaform-field="name"] 等字段。通过向上回溯包含单个
    name 字段的最高层节点可规避哈希类名变动。
    """
    return list(
        page.evaluate(
            """() => {
                for (const el of document.querySelectorAll('[data-nm-card-idx]')) {
                    el.removeAttribute('data-nm-card-idx');
                }
                const nameFields = Array.from(document.querySelectorAll('[data-schemaform-field="name"]'))
                    .filter(el => !el.closest('.albumform'));
                const cards = [];
                nameFields.forEach((nf, idx) => {
                    let card = nf;
                    while (card.parentElement) {
                        const parent = card.parentElement;
                        const parentCount = Array.from(parent.querySelectorAll('[data-schemaform-field="name"]'))
                            .filter(el => !el.closest('.albumform')).length;
                        if (parentCount > 1) break;
                        const cls = String(parent.className || '');
                        if (cls.includes('songList') || cls.includes('ant-spin-container')) break;
                        card = parent;
                    }
                    card.setAttribute('data-nm-card-idx', String(idx));
                    const inp = nf.querySelector('input');
                    const head = card.innerText ? card.innerText.replace(/\\s+/g, ' ').slice(0, 80) : '';
                    cards.push({
                        idx,
                        raw_name: inp ? String(inp.value || '') : '',
                        head,
                    });
                });
                return cards;
            }"""
        )
    )


def _close_card_dropdowns(page: Any, card_idx: int) -> None:
    """收起当前歌曲卡片内展开的 AntD v3 多选下拉框，防止遮挡下方输入项或页面跳动。"""
    try:
        page.evaluate(
            """(idx) => {
                if (document.activeElement && typeof document.activeElement.blur === 'function') {
                    document.activeElement.blur();
                }
                const card = document.querySelector(`[data-nm-card-idx="${idx}"]`);
                if (card) {
                    const label = Array.from(card.querySelectorAll('div, span, label'))
                        .find(el => el.children.length === 0 && (el.innerText || '').trim() === '歌曲类型');
                    if (label) { label.click(); return; }
                }
                document.body.click();
            }""",
            card_idx,
        )
    except Exception:
        pass
    time.sleep(0.25)


def _fill_song_card(
    page: Any,
    card_idx: int,
    track: TrackItem,
    album_meta: dict[str, Any],
    album_genre: str,
    use_ai: bool,
    fill_rich_tags: bool,
) -> dict[str, Any]:
    """在 [data-nm-card-idx] 作用域内填齐单首歌曲卡片的全部字段并返回核对摘要。

    2026-12-27 实测确认：语种下拉通过 aria-controls 定位；曲风/情绪/场景与 AI 工具下拉
    无挂载 aria-controls，需选取最后一个可见 .ant-select-dropdown。
    """
    card_sel = f"[data-nm-card-idx='{card_idx}']"
    card = page.locator(card_sel).first

    # 若卡片处于折叠态，先点击该卡片内的「详情」按钮展开
    is_expanded = bool(
        page.evaluate(
            """(sel) => {
                const c = document.querySelector(sel);
                if (!c) return false;
                const lf = c.querySelector('[data-schemaform-field="language"]');
                return lf ? lf.getBoundingClientRect().height > 0 : false;
            }""",
            card_sel,
        )
    )
    if not is_expanded:
        page.evaluate(
            """(sel) => {
                const c = document.querySelector(sel);
                if (!c) return;
                const btn = Array.from(c.querySelectorAll('a, button, span'))
                    .find(el => (el.innerText || '').trim() === '详情' && el.getBoundingClientRect().height > 0);
                if (btn) { btn.scrollIntoView({block: 'center'}); btn.click(); }
            }""",
            card_sel,
        )
        time.sleep(0.5)

    t_meta = track.meta or {}
    title = str(track.title)
    lang = str(t_meta.get("language") or album_meta.get("language") or "纯音乐")
    genres = [str(x) for x in (t_meta.get("genres") or album_meta.get("genres") or [])]
    if not genres:
        genres = [album_genre] if album_genre else ["轻音乐"]
    moods = [str(x) for x in (t_meta.get("moods") or album_meta.get("moods") or [])]
    scenes = [str(x) for x in (t_meta.get("scenes") or album_meta.get("scenes") or [])]
    ai_tool = str(t_meta.get("ai_tool") or album_meta.get("ai_tool") or "Google Lyria 4")
    creator_note = str(t_meta.get("creator_note") or album_meta.get("creator_note") or "")

    # 1. 歌曲名与是否 AI 作品单选（如实申报）
    page.evaluate(
        """([sel, songTitle, isAi]) => {
            const c = document.querySelector(sel);
            if (!c) return;
            const nf = c.querySelector('[data-schemaform-field="name"]');
            if (nf) {
                const inp = nf.querySelector('input[type="text"], input:not([type])');
                if (inp) {
                    const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
                    setter.call(inp, songTitle);
                    inp.dispatchEvent(new Event('input', { bubbles: true }));
                    inp.dispatchEvent(new Event('change', { bubbles: true }));
                }
            }
            if (isAi) {
                const aiField = c.querySelector('[data-schemaform-field="aiTag"]');
                if (aiField) {
                    const yesLbl = Array.from(aiField.querySelectorAll('label.ant-radio-wrapper, label'))
                        .find(l => (l.innerText || '').trim() === '是');
                    if (yesLbl) yesLbl.click();
                }
            }
        }""",
        [card_sel, title, use_ai],
    )
    time.sleep(0.35)

    if fill_rich_tags:
        # 2. 语种下拉
        lang_combo = card.locator("[data-schemaform-field='language'] [role='combobox']").first
        if lang_combo.count() > 0:
            lang_combo.scroll_into_view_if_needed()
            lang_combo.click()
            time.sleep(0.35)
            ctrl_id = lang_combo.get_attribute("aria-controls")
            page.evaluate(
                """([cid, tgt]) => {
                    const c = cid ? document.getElementById(cid) : null;
                    if (!c) return;
                    const li = Array.from(c.querySelectorAll('li'))
                        .find(e => (e.innerText || '').trim() === tgt);
                    if (li && li.getAttribute('aria-selected') !== 'true') li.click();
                }""",
                [ctrl_id, lang],
            )
            time.sleep(0.2)
            _close_card_dropdowns(page, card_idx)

        # 3. 曲风 / 情绪 / 场景标签下拉
        for field_name, targets in (("genre", genres), ("tagInfoEmotion", moods), ("tagInfoScene", scenes)):
            if not targets:
                continue
            combo = card.locator(f"[data-schemaform-field='{field_name}'] [role='combobox']").first
            if combo.count() == 0:
                continue
            _close_card_dropdowns(page, card_idx)
            combo.scroll_into_view_if_needed()
            combo.click(force=True)
            time.sleep(0.4)
            for tgt in targets:
                page.evaluate(
                    """(t) => {
                        const dds = Array.from(document.querySelectorAll('.ant-select-dropdown'))
                            .filter(d => !d.classList.contains('ant-select-dropdown-hidden')
                                && getComputedStyle(d).display !== 'none'
                                && d.getBoundingClientRect().height > 20);
                        const dd = dds.length ? dds[dds.length - 1] : null;
                        if (!dd) return false;
                        const nodes = Array.from(dd.querySelectorAll('li, div, span, p'))
                            .filter(el => el.children.length === 0 && el.getBoundingClientRect().height > 0);
                        const item = nodes.find(el => (el.innerText || '').trim() === t);
                        if (item) { item.scrollIntoView({block: 'nearest'}); item.click(); return true; }
                        return false;
                    }""",
                    tgt,
                )
                time.sleep(0.22)
            _close_card_dropdowns(page, card_idx)

        # 4. AI 生成工具 = 其他 -> 指定模型名
        if use_ai:
            ai_sel = card.locator("[data-schemaform-field='aiTag'] .ant-select").first
            if ai_sel.count() > 0:
                ai_sel.scroll_into_view_if_needed()
                ai_sel.click()
                time.sleep(0.35)
                page.evaluate(
                    """() => {
                        const dds = Array.from(document.querySelectorAll('.ant-select-dropdown'))
                            .filter(d => !d.classList.contains('ant-select-dropdown-hidden')
                                && getComputedStyle(d).display !== 'none'
                                && d.getBoundingClientRect().height > 20);
                        const dd = dds.length ? dds[dds.length - 1] : document;
                        const li = Array.from(dd.querySelectorAll('li')).find(
                            e => (e.innerText || '').trim() === '其他' && e.getBoundingClientRect().height > 0
                        );
                        if (li) li.click();
                    }"""
                )
                time.sleep(0.35)
            page.evaluate(
                """([sel, toolName]) => {
                    const c = document.querySelector(sel);
                    if (!c) return;
                    const inp = c.querySelector("input[placeholder*='其他AI工具']");
                    if (inp) {
                        const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
                        setter.call(inp, toolName);
                        inp.dispatchEvent(new Event('input', { bubbles: true }));
                        inp.dispatchEvent(new Event('change', { bubbles: true }));
                    }
                }""",
                [card_sel, ai_tool],
            )

        # 5. 主创说
        if creator_note:
            page.evaluate(
                """([sel, val]) => {
                    const c = document.querySelector(sel);
                    if (!c) return;
                    const ta = c.querySelector("textarea[placeholder*='主创说']");
                    if (ta) {
                        const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set;
                        setter.call(ta, val);
                        ta.dispatchEvent(new Event('input', { bubbles: true }));
                        ta.dispatchEvent(new Event('change', { bubbles: true }));
                    }
                }""",
                [card_sel, creator_note],
            )

    summary = page.evaluate(
        """(sel) => {
            const c = document.querySelector(sel);
            if (!c) return {};
            const nameInp = c.querySelector('[data-schemaform-field="name"] input');
            const getTags = (f) => {
                const box = c.querySelector(`[data-schemaform-field="${f}"]`);
                if (!box) return [];
                return Array.from(box.querySelectorAll('.ant-select-selection__choice__content, .ant-select-selection-selected-value'))
                    .map(e => (e.innerText || '').trim()).filter(Boolean);
            };
            const aiToolInp = c.querySelector("input[placeholder*='其他AI工具']");
            return {
                name: nameInp ? nameInp.value : '',
                language: getTags('language'),
                genre: getTags('genre'),
                moods: getTags('tagInfoEmotion'),
                scenes: getTags('tagInfoScene'),
                ai_tool: aiToolInp ? aiToolInp.value : '',
            };
        }""",
        card_sel,
    )
    return dict(summary) if isinstance(summary, dict) else {}


def _fill_song_basic_fields(page: Any, track: TrackItem, use_ai: bool) -> None:
    """填写单曲详情里的歌曲名与 AI 作品如实申报项。

    2026-12-27 实测确认：网易云上传表单含「歌曲名」和「是否AI作品（是/否）」单选。
    """
    page.evaluate(
        """([songTitle, isAi]) => {
            const setInput = (el, val) => {
                if (!el) return false;
                const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
                setter.call(el, val);
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
                return true;
            };
            // 按行文本匹配「歌曲名」输入栏，避免误伤「专辑名称」
            const labels = Array.from(document.querySelectorAll('div, label, span'));
            for (const lbl of labels) {
                const t = (lbl.innerText || '').trim();
                if (t === '歌曲名') {
                    const row = lbl.closest('.ant-form-item, .ant-row, div');
                    const parent = row ? (row.parentElement || row) : null;
                    const inp = parent ? parent.querySelector('input[type="text"], input:not([type])') : null;
                    if (inp) {
                        setInput(inp, songTitle);
                        break;
                    }
                }
            }
            if (isAi) {
                const aiLabels = Array.from(document.querySelectorAll('div, label, span'));
                for (const lbl of aiLabels) {
                    const t = (lbl.innerText || '').trim();
                    if (t === '是否AI作品') {
                        const row = lbl.closest('.ant-form-item, .ant-row') || lbl.parentElement;
                        const scope = row ? (row.parentElement || row) : null;
                        if (!scope) continue;
                        const radios = Array.from(scope.querySelectorAll('label.ant-radio-wrapper, label'));
                        const yesOpt = radios.find(r => (r.innerText || '').trim() === '是');
                        if (yesOpt) {
                            yesOpt.click();
                            break;
                        }
                    }
                }
            }
        }""",
        [track.title, use_ai],
    )


def upload_album_item(
    page: Any,
    album: AlbumItem,
    config: dict[str, Any],
    mode: str,
    log_fn: Callable[[str], None] = print,
    target_album: str = "",
) -> tuple[bool, str]:
    """上传单张专辑到网易云音乐人普通专辑表单。

    重要安全边界：
    - draft 模式：上传文件并填完文案后点击「保存至草稿箱」；
    - stage 模式：上传并填好字段后暂停，等待用户亲自核对 AI 声明与授权条款。
    """
    timeout_ms = int(config.get("browser_timeout", DEFAULT_CONFIG["browser_timeout"]))
    use_ai = bool(config.get("use_ai", True))
    ai_text = str(config.get("ai_disclosure_text", DEFAULT_CONFIG["ai_disclosure_text"]))
    auto_promo = bool(config.get("auto_fill_promo", True))

    log_fn(f"→ 正在打开上传页：[{album.index}] 《{album.album_name}》")
    page.goto(UPLOAD_ALBUM_URL, wait_until="domcontentloaded", timeout=timeout_ms)
    time.sleep(2.5)

    if _is_login_page(page.url):
        return False, WORDING["login_expired"]
    if _has_captcha_modal(page):
        return False, WORDING["captcha_detected"]

    # 判断是向已有专辑追加曲目，还是创建新专辑
    effective_target = (target_album or str(album.extra_meta.get("target_album") or "")).strip()
    using_existing = False
    if effective_target and mode in ("publish", "stage"):
        if select_existing_album(page, effective_target):
            using_existing = True
            log_fn(f"  已选中已有专辑：《{effective_target}》（准备追加 {len(album.tracks)} 首曲目）。")
        else:
            return False, f"未在「选择专辑」列表中找到已有专辑《{effective_target}》"
    elif mode in ("publish", "stage"):
        if activate_new_album_form(page):
            log_fn("  已进入「创建新专辑」表单。")

    if not using_existing:
        # 1. 上传专辑封面（2026-12-27 实测表单首个 image/* file input 即封面，上传后会弹出裁剪确认框）
        if album.cover_path is not None and album.cover_path.is_file():
            cover_input = page.locator("input[type='file'][accept*='image']").first
            if cover_input.count() > 0:
                cover_input.set_input_files(str(album.cover_path))
                log_fn(f"  已提交封面：{album.cover_path.name}")
                if _confirm_cover_crop_modal(page, timeout_sec=15.0):
                    log_fn("  已自动确认「编辑封面」弹窗。")
                _wait_upload_idle(page, timeout_sec=60)
            else:
                log_fn("  [提示] 未找到封面上传框，已跳过封面上传。")

        # 2. 填写专辑名称、发行日期与描述
        name_ok = _fill_react_input(
            page, "input[placeholder*='专辑名称']", album.album_name[:MAX_ALBUM_NAME_LEN]
        )
        if not name_ok:
            return False, "未找到「专辑名称」输入框，页面结构可能已变更"

        release_date = album.release_date or str(config.get("default_release_date") or "")
        if release_date:
            _fill_react_input(page, "input[placeholder*='发行日期']", release_date)

        final_desc = ensure_ai_disclosure(album.description, use_ai=use_ai, disclosure_text=ai_text)
        if len(final_desc) < MIN_ALBUM_DESC_LEN:
            final_desc = final_desc + "（安静治愈氛围纯音乐）"
        _fill_react_input(page, "textarea[placeholder*='专辑描述']", final_desc[:MAX_ALBUM_DESC_LEN])

    # 3. 音频：仅单曲新建专辑且 publish 模式才尝试从草稿箱秒加载已有音轨，避免干扰多曲目批量追加
    loaded_from_draft = False
    if mode == "publish" and len(album.tracks) == 1 and not using_existing:
        short_kw = album.tracks[0].title.split("(")[0].split("（")[0].strip()
        if short_kw and _load_song_from_draft(page, short_kw):
            loaded_from_draft = True
            log_fn(f"  已从草稿箱秒加载音轨：{album.tracks[0].title}")
            # 2026-12-27 实测确认：若专辑表单展开，详情区可能默认折叠导致 language 不可见
            lang_vis = False
            try:
                lang_vis = page.locator("[data-schemaform-field='language']").first.is_visible()
            except Exception:
                lang_vis = False
            if not lang_vis:
                page.evaluate(
                    """() => {
                        const cands = Array.from(document.querySelectorAll('span,a,div,button'))
                            .filter(e => (e.innerText || '').trim() === '详情'
                                && e.getBoundingClientRect().height > 0
                                && !e.closest('#albuminfobar'));
                        if (cands.length) cands[cands.length - 1].click();
                    }"""
                )
                time.sleep(0.8)

    if not loaded_from_draft:
        audio_files = [str(t.audio_path) for t in album.tracks]
        batches = chunk_audio_paths(audio_files, batch_size=MAX_AUDIO_FILES_PER_BATCH)
        # 2026-12-27 实测确认：上传第 1 批后每个歌曲卡片都会出现单曲「替换」input（无 multiple），
        # 因此每批必须重新精准定位带 [multiple] 属性的底部批量上传框（无则回退普通 audio input）。
        for b_idx, batch in enumerate(batches, start=1):
            multi_input = page.locator("input[type='file'][accept*='audio'][multiple]").first
            if multi_input.count() > 0:
                target_input = multi_input
            else:
                target_input = page.locator("input[type='file'][accept*='audio']").first
            if target_input.count() == 0:
                return False, "未找到音频文件上传框（input[accept*='audio']）"
            target_input.set_input_files(batch)
            log_fn(
                f"  已提交第 {b_idx}/{len(batches)} 批音频（{len(batch)} 首）："
                + ", ".join(Path(fp).name for fp in batch)
            )
            _wait_upload_idle(page, timeout_sec=360)
            time.sleep(2.0)

    # 逐首定位歌曲卡片并填写全部必填/标签/AI 声明/主创说（支持单曲与多曲目扩充）
    if album.tracks:
        meta = album.extra_meta or {}
        fill_rich_tags = mode in ("publish", "stage")
        cards = tag_song_cards(page)
        if cards:
            for card_info in cards:
                idx = int(card_info["idx"])
                matched_track = match_track_meta(
                    str(card_info.get("raw_name") or ""),
                    str(card_info.get("head") or ""),
                    album.tracks,
                    fallback_idx=idx,
                )
                summary = _fill_song_card(
                    page=page,
                    card_idx=idx,
                    track=matched_track,
                    album_meta=meta,
                    album_genre=album.genre,
                    use_ai=use_ai,
                    fill_rich_tags=fill_rich_tags,
                )
                if fill_rich_tags:
                    log_fn(
                        f"  ✓ 歌曲[{idx + 1}/{len(cards)}] 《{summary.get('name')}》"
                        f" | 语种={summary.get('language')} | 曲风={summary.get('genre')}"
                        f" | AI工具={summary.get('ai_tool')}"
                    )
        else:
            # 极端兜底：页面未渲染出 schemaform 卡片容器时沿用旧单曲填写逻辑
            _fill_song_basic_fields(page, album.tracks[0], use_ai=use_ai)
            if fill_rich_tags:
                lang = str(meta.get("language") or "纯音乐")
                _select_language_tag(page, lang)
                genres = [str(x) for x in meta.get("genres", [])] or ([album.genre] if album.genre else ["轻音乐"])
                _select_custom_tag_field(page, "genre", genres)
                moods = [str(x) for x in meta.get("moods", [])]
                if moods:
                    _select_custom_tag_field(page, "tagInfoEmotion", moods)
                scenes = [str(x) for x in meta.get("scenes", [])]
                if scenes:
                    _select_custom_tag_field(page, "tagInfoScene", scenes)
                if use_ai:
                    _select_ai_tool_other(page, str(meta.get("ai_tool") or "Google Lyria 4"))
                creator_note = str(meta.get("creator_note") or "")
                if creator_note:
                    _fill_react_input(page, "textarea[placeholder*='主创说']", creator_note)

    if _has_captcha_modal(page):
        return False, WORDING["captcha_detected"]

    # 4. 填写宣传文案（私信通知粉丝 + 站内笔记）
    if auto_promo:
        if album.promo_dm:
            _fill_react_input(page, "textarea[placeholder*='新歌动态']", album.promo_dm)
        if album.promo_note:
            _fill_react_input(page, "textarea[placeholder*='#话题#']", album.promo_note)

    if mode == "stage":
        log_fn(
            f"  [半自动预填完成] 《{album.album_name}》已填好文件与文案。"
            "请在弹出的浏览器中核对音质、AI 属性申报与签约授权，并亲自点击下一步/发布。"
        )
        return True, "已预填完成，等待人工核对"

    if mode == "publish":
        next_btn = page.locator("[data-ne2e-name='nalbum-songupload-submit']").first
        if next_btn.count() == 0 or next_btn.is_disabled():
            return False, "「下一步」按钮不可点击，请检查必填字段"
        next_btn.scroll_into_view_if_needed()
        next_btn.click()
        # 2026-12-27 实测确认：歌名含括号修饰词时可能弹出「歌名规范建议」弹窗，需点击「接受建议」
        for _ in range(4):
            time.sleep(1.0)
            if "incomeconfig" in str(page.url or ""):
                break
            accepted = bool(
                page.evaluate(
                    """() => {
                        const modals = Array.from(document.querySelectorAll('.ant-modal'));
                        for (const m of modals) {
                            const txt = m.innerText || '';
                            if (!txt.includes('歌名规范建议')) continue;
                            const st = window.getComputedStyle(m);
                            if (st.display === 'none' || st.visibility === 'hidden') continue;
                            const btn = Array.from(m.querySelectorAll('button')).find(
                                b => b.innerText.replace(/\\s+/g, '') === '接受建议'
                            );
                            if (btn && !btn.disabled) {
                                btn.click();
                                return true;
                            }
                        }
                        return false;
                    }"""
                )
            )
            if accepted:
                log_fn("  已自动接受平台「歌名规范建议」弹窗。")
                break
        try:
            page.wait_for_url("**/incomeconfig**", timeout=20000)
        except Exception:
            return False, "点击「下一步」后未进入收益设置页，请检查页面提示"
        time.sleep(1.5)
        page.get_by_role("button", name="下一步").first.click()
        try:
            page.wait_for_url("**/authorization**", timeout=20000)
        except Exception:
            return False, "未能进入第 3 步签约授权页，请查看浏览器页面"
        time.sleep(2.0)
        if _select_non_exclusive_authorization(page):
            log_fn("  已自动切换为「非独家永久授权」（避开默认独家 3 年）。")
        log_fn(
            f"  [已就绪等待短信验证] 《{album.album_name}》已停在签约授权页。"
            "请在浏览器中阅读协议、勾选同意、获取手机验证码并点击「签约授权」完成发布。"
        )
        return True, "已直达非独家签约授权页，等待人工短信验证提交"

    # draft 模式：点击「保存至草稿箱」并在二次确认弹窗中勾选歌曲点「确 定」
    # 2026-12-27 实测确认：点击后会弹出「将歌曲保存至草稿箱(可用草稿箱容量:10)」模态框
    saved = bool(
        page.evaluate(
            """() => {
                const btns = Array.from(document.querySelectorAll('button'));
                const target = btns.find(b => b.innerText.replace(/\\s+/g, '') === '保存至草稿箱');
                if (!target) return false;
                target.click();
                return true;
            }"""
        )
    )
    if not saved:
        return False, "未找到「保存至草稿箱」按钮，无法自动暂存"

    time.sleep(2.0)
    if _has_captcha_modal(page):
        return False, WORDING["captcha_detected"]

    confirm_res = page.evaluate(
        """() => {
            const modals = Array.from(document.querySelectorAll('.ant-modal, [role=dialog]'));
            for (const m of modals) {
                const txt = m.innerText || '';
                if (!txt.includes('将歌曲保存至草稿箱')) continue;
                const st = window.getComputedStyle(m);
                if (st.display === 'none' || st.visibility === 'hidden') continue;
                if (txt.includes('暂无数据')) {
                    return { ok: false, reason: '草稿箱弹窗暂无可选歌曲（音频可能仍在上传或未完成解析）' };
                }
                // 勾选弹窗内所有未选中的复选框（表头全选或单曲勾选）
                const cbs = Array.from(m.querySelectorAll('input[type="checkbox"]'));
                let checkedCount = 0;
                for (const cb of cbs) {
                    if (!cb.checked && !cb.disabled) {
                        cb.click();
                        checkedCount += 1;
                    }
                }
                const okBtn = Array.from(m.querySelectorAll('button')).find(
                    b => b.innerText.replace(/\\s+/g, '') === '确定'
                );
                if (okBtn && !okBtn.disabled) {
                    okBtn.click();
                    return { ok: true, checked: checkedCount };
                }
                return { ok: false, reason: '未找到可用的「确定」按钮' };
            }
            return { ok: false, reason: '未检测到「将歌曲保存至草稿箱」确认弹窗' };
        }"""
    )
    if not confirm_res.get("ok"):
        return False, str(confirm_res.get("reason") or "草稿箱确认失败")

    time.sleep(3.0)
    if _has_captcha_modal(page):
        return False, WORDING["captcha_detected"]

    body_text = ""
    try:
        body_text = str(page.evaluate("() => document.body.innerText || ''"))
    except Exception:
        body_text = ""
    if "草稿" in body_text and ("成功" in body_text or "已保存" in body_text):
        return True, "已保存至草稿箱"
    return True, "已确认保存至草稿箱（请配合对账核验）"


def fetch_platform_albums(page: Any, timeout_ms: int = 20000) -> list[str]:
    """拉取网易云音乐人后台专辑管理页中可见的专辑名称列表（用于发后对账）。"""
    page.goto(MANAGE_ALBUM_URL, wait_until="domcontentloaded", timeout=timeout_ms)
    time.sleep(3.0)
    if _is_login_page(page.url):
        raise RuntimeError(WORDING["login_expired"])
    names = page.evaluate(
        """() => {
            const out = new Set();
            const rows = document.querySelectorAll('table tbody tr, [class*="album-item"], [class*="albumName"]');
            for (const row of rows) {
                const text = (row.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
                if (text.length > 0 && text[0].length <= 60) {
                    out.add(text[0]);
                }
            }
            return Array.from(out);
        }"""
    )
    return [str(n) for n in (names or [])]


def run_upload_batch(
    music_dir: Path | str,
    account: str = DEFAULT_ACCOUNT,
    mode: str = "draft",
    index_filter: set[int] | None = None,
    headless_override: bool | None = None,
    dry_run: bool = False,
    log_fn: Callable[[str], None] = print,
    progress_fn: Callable[[int, int, str], None] | None = None,
    stop_flag: Callable[[], bool] | None = None,
    config: dict[str, Any] | None = None,
    target_album: str = "",
) -> dict[str, Any]:
    """执行批量上传任务（供 GUI 后台线程与 CLI 共用）。"""
    cfg = config if config is not None else load_config()
    if mode not in MODE_SPEC:
        raise ValueError("不支持的运行模式：" + mode)

    albums = scan_music_dir(music_dir, index_filter=index_filter)
    if not albums:
        log_fn(WORDING["no_albums"])
        return {"total": 0, "succeeded": [], "failed": [], "dry_run": dry_run}

    # 发前预检：列出所有不合规项
    bad_albums = [a for a in albums if not a.ok]
    log_fn(f"共扫描到 {len(albums)} 张专辑（通过预检 {len(albums) - len(bad_albums)} 张）。")
    for album in bad_albums:
        log_fn(f"  [预检未通过] [{album.index}] 《{album.album_name}》：" + "；".join(album.issues()))

    if dry_run:
        log_fn("[演练模式 --dry-run] 仅展示将要执行的操作，不会启动浏览器或上传文件：")
        use_ai = bool(cfg.get("use_ai", True))
        ai_text = str(cfg.get("ai_disclosure_text", DEFAULT_CONFIG["ai_disclosure_text"]))
        for idx, album in enumerate(albums, start=1):
            desc = ensure_ai_disclosure(album.description, use_ai=use_ai, disclosure_text=ai_text)
            cover_info = album.cover_check.summary_text() if album.cover_check else "缺失"
            audio_info = ", ".join(t.audio_check.summary_text() for t in album.tracks)
            log_fn(
                f"  {idx}. [{album.index}] 《{album.album_name}》 | 音轨：{audio_info} | "
                f"封面：{cover_info} | 描述字数：{len(desc)} | 模式：{mode}"
            )
        return {
            "total": len(albums),
            "succeeded": [a.album_name for a in albums if a.ok],
            "failed": [a.album_name for a in bad_albums],
            "dry_run": True,
        }

    if bad_albums:
        raise RuntimeError(
            f"存在 {len(bad_albums)} 张专辑未通过本地预检，已中止上传（请先修复音频/封面问题或用筛选跳过）。"
        )

    auth_path = auth_path_for(account)
    if not auth_path.is_file():
        raise RuntimeError(
            f"未找到账号 [{account}] 的登录会话文件（{auth_path.name}），请先执行 login 登录。"
        )

    use_headless = bool(cfg.get("headless", False))
    if headless_override is not None:
        use_headless = headless_override
    if MODE_SPEC[mode]["requires_headed"]:
        use_headless = False

    sync_playwright = _import_playwright()
    succeeded: list[str] = []
    failed: list[tuple[str, str]] = []
    delay_s = max(0, int(cfg.get("delay_between_albums", 3)))

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=use_headless)
        context = browser.new_context(
            storage_state=str(auth_path),
            viewport={"width": 1280, "height": 800},
        )
        page = context.new_page()
        total = len(albums)

        for i, album in enumerate(albums, start=1):
            if stop_flag is not None and stop_flag():
                log_fn("收到停止指令，提前结束批量上传。")
                break
            if progress_fn is not None:
                progress_fn(i - 1, total, album.album_name)

            ok, msg = upload_album_item(
                page, album, cfg, mode=mode, log_fn=log_fn, target_album=target_album
            )
            if ok:
                succeeded.append(album.album_name)
                log_fn(f"  ✓ [{album.index}] 《{album.album_name}》：{msg}")
            else:
                failed.append((album.album_name, msg))
                log_fn(f"  ✗ [{album.index}] 《{album.album_name}》：{msg}")
                if msg in (WORDING["login_expired"], WORDING["captcha_detected"]):
                    break

            if progress_fn is not None:
                progress_fn(i, total, album.album_name)

            if mode in ("stage", "publish"):
                # 半自动/非独家签约模式打开一页后停留等待用户完成确认与验证码
                log_fn("已停在浏览器当前页，完成短信验证与确认后请关闭浏览器窗口结束。")
                try:
                    page.wait_for_event("close", timeout=0)
                except Exception:
                    pass
                break

            if i < total and delay_s > 0:
                time.sleep(delay_s)

        # 草稿箱模式下做一次批末对账
        if mode == "draft" and succeeded and not use_headless:
            try:
                remote = fetch_platform_albums(
                    page, timeout_ms=int(cfg.get("browser_timeout", 20000))
                )
                matched, missing = reconcile_albums(
                    [a for a in albums if a.album_name in succeeded], remote
                )
                if missing:
                    log_fn(
                        "⚠ 对账提示：以下专辑在专辑管理列表中暂未显示（可能仍在草稿箱独立页）："
                        + "、".join(m.album_name for m in missing)
                    )
                else:
                    log_fn(f"✓ 平台对账通过，共确认 {len(matched)} 张专辑。")
            except Exception as exc:
                log_fn(f"[提示] 发后对账跳过：{exc}")

        if mode not in ("stage", "publish"):
            browser.close()

    log_fn(f"执行完成！成功: {len(succeeded)}  失败: {len(failed)}")
    return {"total": len(albums), "succeeded": succeeded, "failed": failed, "dry_run": False}


# ---------------------------------------------------------------------------
# CLI 入口
# ---------------------------------------------------------------------------


def _print_scan_table(albums: list[AlbumItem]) -> None:
    """以清晰对齐文本打印本地扫描与质检结果。"""
    if not albums:
        print(WORDING["no_albums"])
        return
    print(f"扫描完成，共 {len(albums)} 张专辑：")
    print("-" * 86)
    print(f"{'序号':<4} {'专辑名':<16} {'首曲目':<18} {'音频质检':<24} {'封面质检':<14} {'状态'}")
    print("-" * 86)
    for album in albums:
        first_title = album.tracks[0].title if album.tracks else "-"
        audio_text = album.tracks[0].audio_check.summary_text() if album.tracks else "-"
        cover_text = album.cover_check.summary_text() if album.cover_check else "缺失 ✗"
        status = "通过" if album.ok else "未通过"
        print(
            f"{album.index:<4} {album.album_name:<16} {first_title:<18} "
            f"{audio_text:<24} {cover_text:<14} {status}"
        )
        if not album.ok:
            for issue in album.issues():
                print("     └─ 问题：" + issue)
    print("-" * 86)


def _cmd_login(args: argparse.Namespace) -> int:
    login_account(account=args.account)
    return 0


def _cmd_scan(args: argparse.Namespace) -> int:
    cfg = load_config()
    target_dir = args.dir or str((ROOT_DIR / cfg["music_dir"]).resolve())
    idx_filter = parse_index_filter(args.filter)
    albums = scan_music_dir(target_dir, index_filter=idx_filter)
    _print_scan_table(albums)
    return 0 if all(a.ok for a in albums) else 1


def _cmd_upload(args: argparse.Namespace) -> int:
    cfg = load_config()
    target_dir = args.dir or str((ROOT_DIR / cfg["music_dir"]).resolve())
    idx_filter = parse_index_filter(args.filter)
    headless_override: bool | None = None
    if args.headless:
        headless_override = True
    elif args.show_browser:
        headless_override = False
    result = run_upload_batch(
        music_dir=target_dir,
        account=args.account,
        mode=args.mode,
        index_filter=idx_filter,
        headless_override=headless_override,
        dry_run=args.dry_run,
        config=cfg,
        target_album=getattr(args, "target_album", ""),
    )
    return 0 if not result["failed"] or args.dry_run else 1


def _cmd_audit(args: argparse.Namespace) -> int:
    cfg = load_config()
    target_dir = args.dir or str((ROOT_DIR / cfg["music_dir"]).resolve())
    albums = scan_music_dir(target_dir)
    auth_path = auth_path_for(args.account)
    if not auth_path.is_file():
        print(f"未找到账号 [{args.account}] 的会话文件，请先执行 login。")
        return 1
    sync_playwright = _import_playwright()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(storage_state=str(auth_path))
        page = context.new_page()
        remote = fetch_platform_albums(page, timeout_ms=int(cfg.get("browser_timeout", 20000)))
        browser.close()
    matched, missing = reconcile_albums(albums, remote)
    print(f"平台对账结果：已找到 {len(matched)} 张，未找到 {len(missing)} 张。")
    if missing:
        for album in missing:
            print(f"  - 缺失：[{album.index}] 《{album.album_name}》")
    else:
        print(WORDING["audit_clean"])
    return 0


def build_parser() -> argparse.ArgumentParser:
    """构建 CLI 参数解析器。"""
    parser = argparse.ArgumentParser(
        prog="netease_upload.py",
        description="网易云音乐人批量上传与预检工具（参照 fanqie-publisher 架构）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_login = sub.add_parser("login", help="打开浏览器扫码登录并保存会话")
    p_login.add_argument("--account", default=DEFAULT_ACCOUNT, help="本地账号别名（默认 default）")
    p_login.set_defaults(func=_cmd_login)

    p_scan = sub.add_parser("scan", help="离线扫描音乐目录并做音频/封面质量预检")
    p_scan.add_argument("dir", nargs="?", help="音乐目录路径（默认读取 config.json）")
    p_scan.add_argument("--filter", default="", help="序号筛选，如 1-3、1,3、<=2")
    p_scan.set_defaults(func=_cmd_scan)

    p_upload = sub.add_parser("upload", help="批量上传专辑到网易云音乐人后台")
    p_upload.add_argument("dir", nargs="?", help="音乐目录路径（默认读取 config.json）")
    p_upload.add_argument("--account", default=DEFAULT_ACCOUNT, help="本地账号别名（默认 default）")
    p_upload.add_argument(
        "--mode",
        choices=list(MODE_SPEC.keys()),
        default="draft",
        help="运行模式：draft=存草稿箱（默认），stage=半自动预填停在签约前",
    )
    p_upload.add_argument("--filter", default="", help="序号筛选，如 1-3、1,3、<=2")
    p_upload.add_argument("--target-album", default="", help="向指定已有专辑追加曲目（留空则按专辑名新建）")
    p_upload.add_argument("--headless", action="store_true", help="强制无头后台运行（stage 模式自动忽略）")
    p_upload.add_argument("--show-browser", action="store_true", help="强制显示浏览器窗口")
    p_upload.add_argument("--dry-run", action="store_true", help="仅演练预检，不启动浏览器也不上传")
    p_upload.set_defaults(func=_cmd_upload)

    p_audit = sub.add_parser("audit", help="拉取平台专辑管理列表并与本地目录对账")
    p_audit.add_argument("dir", nargs="?", help="音乐目录路径（默认读取 config.json）")
    p_audit.add_argument("--account", default=DEFAULT_ACCOUNT, help="本地账号别名（默认 default）")
    p_audit.set_defaults(func=_cmd_audit)

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 主入口。"""
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
