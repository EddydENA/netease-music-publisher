# -*- coding: utf-8 -*-
"""媒体头解析、目录配对扫描与筛选器单元测试。"""

from __future__ import annotations

import json
import struct
import sys
import tempfile
import unittest
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import netease_upload as core  # noqa: E402


def _make_wav(path: Path, sample_rate: int = 48000, channels: int = 2, frames: int = 4800) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * channels * frames)


def _make_png(path: Path, width: int = 1024, height: int = 1024) -> None:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    header = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr + b"\x00\x00\x00\x00"
    path.write_bytes(header)


def _make_minimal_jpeg(path: Path, width: int = 1024, height: int = 1024) -> None:
    # 构造合法的 SOI + SOF0 段 + EOI 最小 JPEG 文件头
    sof0_payload = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    seg = b"\xff\xc0" + struct.pack(">H", len(sof0_payload) + 2) + sof0_payload
    path.write_bytes(b"\xff\xd8" + seg + b"\xff\xd9")


class TestMediaValidation(unittest.TestCase):
    def test_wav_sample_rate_checks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            good = Path(td) / "good.wav"
            bad = Path(td) / "bad.wav"
            _make_wav(good, sample_rate=48000)
            _make_wav(bad, sample_rate=22050)
            r_good = core.inspect_audio_file(good)
            r_bad = core.inspect_audio_file(bad)
            self.assertTrue(r_good.ok)
            self.assertEqual(r_good.sample_rate, 48000)
            self.assertFalse(r_bad.ok)
            self.assertTrue(any("采样率" in msg for msg in r_bad.issues))

    def test_image_dimension_checks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            png_ok = Path(td) / "ok.png"
            png_small = Path(td) / "small.png"
            jpg_ok = Path(td) / "ok.jpg"
            _make_png(png_ok, 1024, 1024)
            _make_png(png_small, 320, 320)
            _make_minimal_jpeg(jpg_ok, 1000, 1000)

            self.assertTrue(core.inspect_image_file(png_ok).ok)
            self.assertEqual((core.inspect_image_file(png_ok).width, core.inspect_image_file(png_ok).height), (1024, 1024))
            self.assertFalse(core.inspect_image_file(png_small).ok)
            r_jpg = core.inspect_image_file(jpg_ok)
            self.assertTrue(r_jpg.ok)
            self.assertEqual((r_jpg.width, r_jpg.height), (1000, 1000))

    def test_flat_and_subfolder_scanning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _make_wav(root / "01_檐下雨落茶烟起_雨夜茶室.wav", 48000)
            _make_minimal_jpeg(root / "01_檐下雨落茶烟起_封面.jpg", 1024, 1024)

            sub = root / "02_凌晨两点的书桌"
            sub.mkdir()
            _make_wav(sub / "01_台灯下的最后两页.wav", 48000)
            _make_png(sub / "cover.png", 1024, 1024)
            (sub / "album.json").write_text(
                json.dumps({"album_name": "凌晨两点的书桌", "description": "专注学习 Lo-Fi 氛围音乐"}, ensure_ascii=False),
                encoding="utf-8",
            )

            albums = core.scan_music_dir(root)
            self.assertEqual(len(albums), 2)
            self.assertEqual(albums[0].album_name, "雨夜茶室")
            self.assertEqual(albums[0].tracks[0].title, "檐下雨落茶烟起")
            self.assertIsNotNone(albums[0].cover_path)
            self.assertTrue(albums[0].ok)
            self.assertEqual(albums[1].album_name, "凌晨两点的书桌")
            self.assertTrue(albums[1].ok)

    def test_filter_syntax(self) -> None:
        self.assertIsNone(core.parse_index_filter(""))
        self.assertEqual(core.parse_index_filter("1"), {1})
        self.assertEqual(core.parse_index_filter("1-3"), {1, 2, 3})
        self.assertEqual(core.parse_index_filter("1,3,5-6"), {1, 3, 5, 6})
        self.assertEqual(core.parse_index_filter("<=2"), {1, 2})
        with self.assertRaises(ValueError):
            core.parse_index_filter("abc")

    def test_real_trial_directory_if_present(self) -> None:
        trial_dir = Path(__file__).resolve().parent.parent.parent / "首批试水作品"
        if not trial_dir.is_dir():
            self.skipTest("本地试水目录不存在")
        albums = core.scan_music_dir(trial_dir)
        self.assertEqual(len(albums), 3)
        self.assertEqual([a.album_name for a in albums], ["雨夜茶室", "凌晨两点的书桌", "慢下来入睡"])
        for album in albums:
            self.assertTrue(album.ok, msg="预检未通过：" + "；".join(album.issues()))

    def test_subfolder_tracks_meta_and_target_album(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sub = root / "expand_pack"
            sub.mkdir()
            _make_wav(sub / "01_青瓦听雨.wav", 48000)
            _make_wav(sub / "02_竹影烹茶.wav", 48000)
            (sub / "album.json").write_text(
                json.dumps(
                    {
                        "album_name": "雨夜茶室",
                        "target_album": "雨夜茶室",
                        "tracks_meta": [
                            {"file": "01_青瓦听雨.wav", "title": "青瓦听雨", "scenes": ["夜晚", "学习"]},
                            {"file": "02_竹影烹茶.wav", "title": "竹影烹茶", "scenes": ["夜晚", "助眠"]},
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            albums = core.scan_music_dir(root)
            self.assertEqual(len(albums), 1)
            self.assertEqual(len(albums[0].tracks), 2)
            self.assertEqual(albums[0].tracks[0].meta.get("scenes"), ["夜晚", "学习"])
            self.assertEqual(albums[0].tracks[1].meta.get("scenes"), ["夜晚", "助眠"])
            self.assertEqual(albums[0].extra_meta.get("target_album"), "雨夜茶室")

        parser = core.build_parser()
        args = parser.parse_args(["upload", ".", "--target-album", "雨夜茶室", "--mode", "publish"])
        self.assertEqual(args.target_album, "雨夜茶室")
        self.assertEqual(args.mode, "publish")

    def test_chunk_audio_paths(self) -> None:
        items = [f"track_{i:02d}.wav" for i in range(1, 11)]
        batches = core.chunk_audio_paths(items, batch_size=5)
        self.assertEqual([len(b) for b in batches], [5, 5])
        self.assertEqual(batches[0][0], "track_01.wav")
        self.assertEqual(batches[1][-1], "track_10.wav")
        self.assertEqual(core.chunk_audio_paths(items[:3], batch_size=5), [items[:3]])
        self.assertEqual(core.chunk_audio_paths([], batch_size=5), [])

    def test_match_track_meta_out_of_order_and_fallback(self) -> None:
        dummy_check = core.AudioCheckResult(path=Path("a.wav"), ok=True, ext=".wav", size_bytes=100)
        tracks = [
            core.TrackItem(title="青瓦听雨", audio_path=Path("01_青瓦听雨.wav"), audio_check=dummy_check),
            core.TrackItem(title="竹影烹茶", audio_path=Path("02_竹影烹茶.wav"), audio_check=dummy_check),
            core.TrackItem(title="半盏清欢", audio_path=Path("03_半盏清欢.wav"), audio_check=dummy_check),
        ]
        # 模拟并发上传乱序：索引 0 却先完成了第 3 首
        hit = core.match_track_meta("03_半盏清欢", "1 03_半盏清欢 0:00/3:22", tracks, fallback_idx=0)
        self.assertEqual(hit.title, "半盏清欢")
        # 仅在头部文本出现文件名时也可命中
        hit_head = core.match_track_meta("未知歌曲", "2 02_竹影烹茶 替换 删除", tracks, fallback_idx=0)
        self.assertEqual(hit_head.title, "竹影烹茶")
        # 均未命中时按索引安全回退
        hit_fallback = core.match_track_meta("foo", "bar", tracks, fallback_idx=1)
        self.assertEqual(hit_fallback.title, "竹影烹茶")


if __name__ == "__main__":
    unittest.main()
