# -*- coding: utf-8 -*-
"""配置、多账号会话、AI 披露语、CLI 演练与 Python 3.10 兼容性测试。"""

from __future__ import annotations

import ast
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import netease_upload as core  # noqa: E402


class TestConfigAndAuth(unittest.TestCase):
    def test_atomic_write_and_config_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            core.atomic_write_json(cfg_path, {"browser_timeout": 5, "default_mode": "invalid"})
            loaded = core.load_config(cfg_path)
            self.assertEqual(loaded["browser_timeout"], core.DEFAULT_CONFIG["browser_timeout"])
            self.assertEqual(loaded["default_mode"], "draft")
            self.assertTrue(loaded["use_ai"])

    def test_account_normalization_and_listing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            self.assertEqual(core.normalize_account_name("主号/测试:1"), "主号_测试_1")
            p = core.auth_path_for("main", base_dir=base)
            core.atomic_write_json(p, {"cookies": []})
            self.assertEqual(core.list_accounts(base_dir=base), ["main"])

    def test_ai_disclosure_no_duplicate(self) -> None:
        marker = "（本作品含 AI 辅助创作并经过人工筛选整理）"
        out1 = core.ensure_ai_disclosure("雨夜听茶。", True, marker)
        self.assertIn("AI", out1)
        out2 = core.ensure_ai_disclosure(out1, True, marker)
        self.assertEqual(out1, out2)
        out3 = core.ensure_ai_disclosure("已有人工智能参与说明。", True, marker)
        self.assertEqual(out3, "已有人工智能参与说明。")
        self.assertEqual(core.ensure_ai_disclosure("纯手工。", False, marker), "纯手工。")

    def test_reconcile_albums(self) -> None:
        dummy = [
            core.AlbumItem(index=1, album_name="雨夜茶室", tracks=[]),
            core.AlbumItem(index=2, album_name="凌晨两点的书桌", tracks=[]),
        ]
        matched, missing = core.reconcile_albums(dummy, ["雨夜 茶室"])
        self.assertEqual([a.album_name for a in matched], ["雨夜茶室"])
        self.assertEqual([a.album_name for a in missing], ["凌晨两点的书桌"])

    def test_cli_dry_run_contract(self) -> None:
        trial_dir = Path(__file__).resolve().parent.parent.parent / "首批试水作品"
        if not trial_dir.is_dir():
            self.skipTest("本地试水目录不存在")
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = core.main(["upload", str(trial_dir), "--dry-run", "--filter", "1"])
        self.assertEqual(code, 0)
        output = buf.getvalue()
        self.assertIn("雨夜茶室", output)
        self.assertIn("演练模式", output)

    def test_py310_ast_syntax_compat(self) -> None:
        project_dir = Path(__file__).resolve().parent.parent
        for py_file in project_dir.rglob("*.py"):
            source = py_file.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(py_file), feature_version=(3, 10))
            self.assertIsNotNone(tree)

    def test_run_bat_is_pure_ascii(self) -> None:
        bat_path = Path(__file__).resolve().parent.parent / "run.bat"
        raw = bat_path.read_bytes()
        # 确保 Windows GBK/CP936 的 cmd.exe 下不会因 UTF-8 中文解析报错闪退
        raw.decode("ascii")

    def test_login_cookie_detection(self) -> None:
        self.assertTrue(
            core.has_netease_login_cookie(
                [{"name": "MUSIC_U", "value": "abc123", "domain": ".music.163.com"}]
            )
        )
        self.assertTrue(
            core.has_netease_login_cookie(
                [{"name": "MUSIC_U", "value": "abc123", "domain": ""}]
            )
        )
        self.assertFalse(
            core.has_netease_login_cookie(
                [{"name": "MUSIC_U", "value": "", "domain": ".music.163.com"}]
            )
        )
        self.assertFalse(
            core.has_netease_login_cookie(
                [{"name": "OTHER", "value": "xyz", "domain": ".music.163.com"}]
            )
        )
        self.assertFalse(
            core.has_netease_login_cookie(
                [{"name": "MUSIC_U", "value": "abc123", "domain": ".example.com"}]
            )
        )


if __name__ == "__main__":
    unittest.main()
