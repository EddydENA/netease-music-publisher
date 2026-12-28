# -*- coding: utf-8 -*-
"""守卫 GUI 与 CLI 共用同一套核心函数，避免重复实现与入口漂移。"""

from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import netease_gui  # noqa: E402
import netease_upload  # noqa: E402


class TestCliGuiParity(unittest.TestCase):
    def test_gui_reuses_core_constants_and_functions(self) -> None:
        self.assertIs(netease_gui.core.MODE_SPEC, netease_upload.MODE_SPEC)
        self.assertIs(netease_gui.core.scan_music_dir, netease_upload.scan_music_dir)
        self.assertIs(netease_gui.core.parse_index_filter, netease_upload.parse_index_filter)
        self.assertIs(netease_gui.core.run_upload_batch, netease_upload.run_upload_batch)

    def test_no_duplicate_core_defs_in_gui(self) -> None:
        gui_path = Path(__file__).resolve().parent.parent / "netease_gui.py"
        tree = ast.parse(gui_path.read_text(encoding="utf-8"))
        forbidden = {
            "scan_music_dir",
            "inspect_audio_file",
            "inspect_image_file",
            "parse_index_filter",
            "upload_album_item",
            "atomic_write_json",
        }
        defined = {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}
        overlap = forbidden.intersection(defined)
        self.assertEqual(overlap, set(), msg=f"GUI 不应重复实现核心函数：{overlap}")


if __name__ == "__main__":
    unittest.main()
