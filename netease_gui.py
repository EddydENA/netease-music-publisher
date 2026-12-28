#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""网易云音乐人批量上传工具桌面 GUI（Tkinter）。

与 netease_upload.py 共用同一套 MODE_SPEC、扫描预检、配置、会话与批量上传核心，
不重复实现任何业务逻辑。
"""

from __future__ import annotations

import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, simpledialog, ttk
from typing import Any

import netease_upload as core

# 引导步骤定义（高亮当前进度）
GUIDE_STEPS = (
    "① 登录账号",
    "② 选择音乐目录",
    "③ 预检核对",
    "④ 上传至草稿/预填",
)


class NeteaseMusicPublisherGUI:
    """网易云音乐人批量上传与预检主窗口。"""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("网易云音乐人批量上传工具")
        self.root.geometry("980x680")
        self.root.minsize(860, 560)

        self.cfg: dict[str, Any] = core.load_config()
        self.state: dict[str, Any] = core.load_gui_state()
        self.albums: list[core.AlbumItem] = []

        self._msg_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._worker: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._login_done_event = threading.Event()
        self._login_cancelled = False
        self._login_bar: tk.Toplevel | None = None

        # 绑定界面变量
        accounts = core.list_accounts()
        last_acc = str(self.state.get("account") or (accounts[0] if accounts else core.DEFAULT_ACCOUNT))
        self.account_var = tk.StringVar(value=last_acc)

        default_dir = str(
            self.state.get("music_dir")
            or (core.ROOT_DIR / str(self.cfg.get("music_dir", "../首批试水作品"))).resolve()
        )
        self.dir_var = tk.StringVar(value=default_dir)
        self.filter_var = tk.StringVar(value="")

        default_mode = str(self.cfg.get("default_mode", "draft"))
        if default_mode not in core.MODE_SPEC:
            default_mode = "draft"
        self.mode_var = tk.StringVar(value=default_mode)
        self.use_ai_var = tk.BooleanVar(value=bool(self.cfg.get("use_ai", True)))
        self.promo_var = tk.BooleanVar(value=bool(self.cfg.get("auto_fill_promo", True)))
        self.headless_var = tk.BooleanVar(value=bool(self.cfg.get("headless", False)))
        self.delay_var = tk.StringVar(value=str(self.cfg.get("delay_between_albums", 3)))
        self.guide_expanded = True

        self._build_ui()
        self._refresh_accounts()
        self._update_guide()
        self._scan_preview()
        self._poll_queue()

    # ------------------------------------------------------------------
    # 界面布局
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        pad = {"padx": 10, "pady": 6}

        # 1. 顶部账号栏
        top_frame = ttk.LabelFrame(self.root, text="账号与会话（多账号独立 auth_*.json）")
        top_frame.pack(fill=tk.X, **pad)

        ttk.Label(top_frame, text="当前账号：").pack(side=tk.LEFT, padx=(8, 4), pady=6)
        self.account_combo = ttk.Combobox(
            top_frame, textvariable=self.account_var, state="readonly", width=18
        )
        self.account_combo.pack(side=tk.LEFT, padx=4, pady=6)
        self.account_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_account_changed())

        self.login_status_lbl = ttk.Label(top_frame, text="未检测到会话", foreground="#b45309")
        self.login_status_lbl.pack(side=tk.LEFT, padx=8)

        ttk.Button(top_frame, text="登录 / 新建", command=self._start_login).pack(side=tk.RIGHT, padx=8)
        ttk.Button(top_frame, text="刷新状态", command=self._refresh_accounts).pack(side=tk.RIGHT, padx=2)

        # 2. 引导栏（可收起，展开态与收起态均保留“下一步”快捷按钮）
        guide_box = ttk.Frame(self.root)
        guide_box.pack(fill=tk.X, padx=10, pady=(0, 4))

        header_row = ttk.Frame(guide_box)
        header_row.pack(fill=tk.X)
        self.guide_toggle_btn = ttk.Button(
            header_row, text="▾ 操作引导", width=12, command=self._toggle_guide
        )
        self.guide_toggle_btn.pack(side=tk.LEFT)
        self.guide_stub_cta = ttk.Button(
            header_row, text="下一步", command=self._run_next_guide_action
        )
        self.guide_stub_cta.pack(side=tk.RIGHT)

        self.guide_body = ttk.Frame(guide_box, relief=tk.GROOVE, padding=6)
        self.guide_body.pack(fill=tk.X, pady=(4, 0))
        self.guide_step_labels: list[ttk.Label] = []
        for step_text in GUIDE_STEPS:
            lbl = ttk.Label(self.guide_body, text=step_text, padding=(8, 2))
            lbl.pack(side=tk.LEFT, padx=4)
            self.guide_step_labels.append(lbl)
        self.guide_body_cta = ttk.Button(
            self.guide_body, text="下一步", command=self._run_next_guide_action
        )
        self.guide_body_cta.pack(side=tk.RIGHT, padx=4)

        # 3. 目录与筛选
        dir_frame = ttk.LabelFrame(self.root, text="音乐目录与筛选")
        dir_frame.pack(fill=tk.X, **pad)

        ttk.Entry(dir_frame, textvariable=self.dir_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 4), pady=6
        )
        ttk.Button(dir_frame, text="选择目录", command=self._choose_dir).pack(side=tk.LEFT, padx=2)
        ttk.Label(dir_frame, text="序号筛选：").pack(side=tk.LEFT, padx=(8, 2))
        ttk.Entry(dir_frame, textvariable=self.filter_var, width=10).pack(side=tk.LEFT, padx=2)
        ttk.Button(dir_frame, text="重新预检", command=self._scan_preview).pack(
            side=tk.LEFT, padx=(4, 8)
        )

        # 4. 专辑与曲目预检表格
        table_frame = ttk.LabelFrame(self.root, text="扫描与合规预检列表")
        table_frame.pack(fill=tk.BOTH, expand=True, **pad)

        cols = ("index", "album", "track", "audio", "cover", "status")
        self.tree = ttk.Treeview(table_frame, columns=cols, show="headings", height=9)
        self.tree.heading("index", text="序号")
        self.tree.heading("album", text="专辑名")
        self.tree.heading("track", text="首曲目")
        self.tree.heading("audio", text="音频质检")
        self.tree.heading("cover", text="封面质检")
        self.tree.heading("status", text="状态")
        self.tree.column("index", width=55, anchor=tk.CENTER)
        self.tree.column("album", width=155)
        self.tree.column("track", width=175)
        self.tree.column("audio", width=215)
        self.tree.column("cover", width=130, anchor=tk.CENTER)
        self.tree.column("status", width=110, anchor=tk.CENTER)

        scroll_y = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll_y.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(6, 0), pady=6)
        scroll_y.pack(side=tk.RIGHT, fill=tk.Y, padx=(0, 6), pady=6)

        # 5. 模式与合规选项
        opt_frame = ttk.LabelFrame(self.root, text="上传模式与合规设置")
        opt_frame.pack(fill=tk.X, **pad)

        mode_row = ttk.Frame(opt_frame)
        mode_row.pack(fill=tk.X, padx=8, pady=(6, 2))
        for mode_key, spec in core.MODE_SPEC.items():
            ttk.Radiobutton(
                mode_row,
                text=str(spec["label"]),
                value=mode_key,
                variable=self.mode_var,
                command=self._on_mode_changed,
            ).pack(side=tk.LEFT, padx=(0, 16))

        check_row = ttk.Frame(opt_frame)
        check_row.pack(fill=tk.X, padx=8, pady=(2, 6))
        ttk.Checkbutton(
            check_row, text="如实追加 AI 辅助创作说明", variable=self.use_ai_var
        ).pack(side=tk.LEFT, padx=(0, 12))
        ttk.Checkbutton(
            check_row, text="自动填写私信与站内笔记", variable=self.promo_var
        ).pack(side=tk.LEFT, padx=(0, 12))
        self.headless_cb = ttk.Checkbutton(
            check_row, text="后台静默运行", variable=self.headless_var
        )
        self.headless_cb.pack(side=tk.LEFT, padx=(0, 12))
        ttk.Label(check_row, text="专辑间隔(秒)：").pack(side=tk.LEFT)
        ttk.Entry(check_row, textvariable=self.delay_var, width=5).pack(side=tk.LEFT)

        # 6. 操作按钮与进度条
        action_row = ttk.Frame(self.root)
        action_row.pack(fill=tk.X, padx=10, pady=4)

        self.start_btn = ttk.Button(action_row, text="开始上传", command=self._start_upload)
        self.start_btn.pack(side=tk.LEFT, padx=(0, 6))
        self.stop_btn = ttk.Button(
            action_row, text="停止", command=self._request_stop, state=tk.DISABLED
        )
        self.stop_btn.pack(side=tk.LEFT, padx=4)
        ttk.Button(action_row, text="演练预检", command=self._run_dry_run).pack(side=tk.LEFT, padx=4)
        ttk.Button(action_row, text="平台对账", command=self._start_audit).pack(side=tk.LEFT, padx=4)

        self.progress = ttk.Progressbar(action_row, mode="determinate", length=220)
        self.progress.pack(side=tk.RIGHT, fill=tk.X, expand=True, padx=(12, 0))

        # 7. 日志区
        log_frame = ttk.LabelFrame(self.root, text="运行日志")
        log_frame.pack(fill=tk.BOTH, expand=True, **pad)
        self.log_text = scrolledtext.ScrolledText(log_frame, height=9, state=tk.DISABLED)
        self.log_text.pack(fill=tk.BOTH, expand=True, padx=6, pady=6)

        self._on_mode_changed()

    # ------------------------------------------------------------------
    # 状态与引导逻辑
    # ------------------------------------------------------------------

    def _log(self, message: str) -> None:
        self._msg_queue.put(("log", message))

    def _poll_queue(self) -> None:
        while True:
            try:
                kind, payload = self._msg_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self.log_text.configure(state=tk.NORMAL)
                self.log_text.insert(tk.END, str(payload) + "\n")
                self.log_text.see(tk.END)
                self.log_text.configure(state=tk.DISABLED)
            elif kind == "progress":
                done, total, _name = payload
                self.progress["maximum"] = max(1, total)
                self.progress["value"] = done
            elif kind == "worker_done":
                self._close_login_bar()
                self._restore_main_window()
                self._set_busy(False)
                self._refresh_accounts()
                self._update_guide()
            elif kind == "login_prompt":
                self._show_login_floating_bar()
            elif kind == "error":
                messagebox.showerror("执行失败", str(payload))
        self.root.after(120, self._poll_queue)

    def _set_busy(self, busy: bool) -> None:
        self.start_btn.configure(state=tk.DISABLED if busy else tk.NORMAL)
        self.stop_btn.configure(state=tk.NORMAL if busy else tk.DISABLED)

    def _refresh_accounts(self) -> None:
        accounts = core.list_accounts()
        if not accounts:
            accounts = [core.DEFAULT_ACCOUNT]
        self.account_combo["values"] = accounts
        cur = self.account_var.get().strip() or accounts[0]
        self.account_var.set(cur)
        auth_file = core.auth_path_for(cur)
        if auth_file.is_file():
            self.login_status_lbl.configure(
                text=f"已保存会话（{auth_file.name}）", foreground="#15803d"
            )
        else:
            self.login_status_lbl.configure(text="未登录（请先扫码）", foreground="#b45309")
        self._update_guide()

    def _on_account_changed(self) -> None:
        self.state["account"] = self.account_var.get().strip()
        core.save_gui_state(self.state)
        self._refresh_accounts()

    def _on_mode_changed(self) -> None:
        mode = self.mode_var.get()
        spec = core.MODE_SPEC.get(mode, {})
        if spec.get("requires_headed"):
            self.headless_var.set(False)
            self.headless_cb.configure(state=tk.DISABLED)
        else:
            self.headless_cb.configure(state=tk.NORMAL)

    def _toggle_guide(self) -> None:
        self.guide_expanded = not self.guide_expanded
        if self.guide_expanded:
            self.guide_body.pack(fill=tk.X, pady=(4, 0))
            self.guide_toggle_btn.configure(text="▾ 操作引导")
        else:
            self.guide_body.pack_forget()
            self.guide_toggle_btn.configure(text="▸ 操作引导")

    def _current_guide_step(self) -> int:
        if not core.auth_path_for(self.account_var.get()).is_file():
            return 0
        if not Path(self.dir_var.get()).is_dir():
            return 1
        if not self.albums or any(not a.ok for a in self.albums):
            return 2
        return 3

    def _update_guide(self) -> None:
        step = self._current_guide_step()
        cta_texts = ("去登录账号", "选择音乐目录", "重新预检", "开始上传")
        for idx, lbl in enumerate(self.guide_step_labels):
            if idx < step:
                lbl.configure(foreground="#15803d")
            elif idx == step:
                lbl.configure(foreground="#1d4ed8")
            else:
                lbl.configure(foreground="#64748b")
        for btn in (self.guide_body_cta, self.guide_stub_cta):
            btn.configure(text=cta_texts[step])

    def _run_next_guide_action(self) -> None:
        step = self._current_guide_step()
        if step == 0:
            self._start_login()
        elif step == 1:
            self._choose_dir()
        elif step == 2:
            self._scan_preview()
        else:
            self._start_upload()

    # ------------------------------------------------------------------
    # 目录扫描与配置文件持久化
    # ------------------------------------------------------------------

    def _choose_dir(self) -> None:
        selected = filedialog.askdirectory(initialdir=self.dir_var.get() or str(core.ROOT_DIR))
        if selected:
            self.dir_var.set(selected)
            self.state["music_dir"] = selected
            core.save_gui_state(self.state)
            self._scan_preview()

    def _persist_options(self) -> dict[str, Any]:
        try:
            delay_val = max(0, int(self.delay_var.get().strip() or "3"))
        except ValueError:
            delay_val = 3
            self.delay_var.set("3")
        self.cfg["default_mode"] = self.mode_var.get()
        self.cfg["use_ai"] = bool(self.use_ai_var.get())
        self.cfg["auto_fill_promo"] = bool(self.promo_var.get())
        self.cfg["headless"] = bool(self.headless_var.get())
        self.cfg["delay_between_albums"] = delay_val
        core.save_config(self.cfg)
        self.state["account"] = self.account_var.get().strip()
        self.state["music_dir"] = self.dir_var.get().strip()
        core.save_gui_state(self.state)
        return self.cfg

    def _scan_preview(self) -> None:
        for item_id in self.tree.get_children():
            self.tree.delete(item_id)
        try:
            idx_filter = core.parse_index_filter(self.filter_var.get())
            self.albums = core.scan_music_dir(self.dir_var.get(), index_filter=idx_filter)
        except Exception as exc:
            self.albums = []
            self._log(f"[扫描失败] {exc}")
            self._update_guide()
            return

        if not self.albums:
            self._log(core.WORDING["no_albums"])
        for album in self.albums:
            first_title = album.tracks[0].title if album.tracks else "-"
            audio_text = album.tracks[0].audio_check.summary_text() if album.tracks else "-"
            cover_text = album.cover_check.summary_text() if album.cover_check else "缺失 ✗"
            status_text = "通过 ✓" if album.ok else "未通过 ✗"
            self.tree.insert(
                "", tk.END,
                values=(album.index, album.album_name, first_title, audio_text, cover_text, status_text),
            )
            if not album.ok:
                self._log(f"  [预检未通过] 《{album.album_name}》：" + "；".join(album.issues()))
        self._log(f"预检完成：共 {len(self.albums)} 张专辑。")
        self._update_guide()

    # ------------------------------------------------------------------
    # 异步任务（登录 / 演练 / 上传 / 对账）
    # ------------------------------------------------------------------

    def _is_busy(self) -> bool:
        return self._worker is not None and self._worker.is_alive()

    def _start_login(self) -> None:
        if self._is_busy():
            messagebox.showinfo("提示", "当前有任务正在执行，请稍候。")
            return
        acc = simpledialog.askstring(
            "登录 / 新建账号",
            "输入本地账号别名（仅用于区分多个登录会话）：",
            initialvalue=self.account_var.get().strip() or core.DEFAULT_ACCOUNT,
            parent=self.root,
        )
        if not acc:
            return
        acc_clean = core.normalize_account_name(acc)
        self.account_var.set(acc_clean)
        self._login_done_event.clear()
        self._login_cancelled = False
        self._set_busy(True)

        def _job() -> None:
            try:
                def _wait() -> bool:
                    self._msg_queue.put(("login_prompt", None))
                    self._login_done_event.wait()
                    return not self._login_cancelled

                core.login_account(account=acc_clean, log_fn=self._log, wait_callback=_wait)
            except Exception as exc:
                self._log(f"[登录失败] {exc}")
                self._msg_queue.put(("error", exc))
            finally:
                self._msg_queue.put(("worker_done", None))

        self._worker = threading.Thread(target=_job, daemon=True)
        self._worker.start()

    def _close_login_bar(self) -> None:
        """销毁右下角登录提示浮动窗。"""
        if self._login_bar is not None:
            try:
                self._login_bar.destroy()
            except Exception:
                pass
            self._login_bar = None

    def _restore_main_window(self) -> None:
        """将主窗口从最小化状态恢复至前台。"""
        try:
            self.root.deiconify()
            self.root.lift()
        except Exception:
            pass

    def _finish_login_bar(self, cancelled: bool) -> None:
        """处理登录浮动窗上的确认/取消操作。"""
        self._login_cancelled = cancelled
        self._close_login_bar()
        self._login_done_event.set()

    def _show_login_floating_bar(self) -> None:
        """最小化主窗口避让扫码浏览器，并在屏幕右下角显示置顶操作浮条。"""
        self._close_login_bar()
        try:
            self.root.iconify()
        except Exception:
            pass

        bar = tk.Toplevel(self.root)
        bar.title("登录网易云音乐人")
        bar.attributes("-topmost", True)
        bar.resizable(False, False)
        bar.protocol("WM_DELETE_WINDOW", lambda: self._finish_login_bar(cancelled=True))

        frame = ttk.Frame(bar, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(
            frame,
            text="请在弹出的浏览器中扫码登录网易云音乐人。\n进入音乐人后台后点击下方绿色按钮保存会话：",
            justify=tk.LEFT,
        ).pack(anchor=tk.W, pady=(0, 8))

        btn_row = ttk.Frame(frame)
        btn_row.pack(fill=tk.X)
        save_btn = tk.Button(
            btn_row,
            text="登录完成，保存会话",
            bg="#16a34a",
            fg="#ffffff",
            activebackground="#15803d",
            activeforeground="#ffffff",
            padx=12,
            pady=5,
            relief=tk.FLAT,
            command=lambda: self._finish_login_bar(cancelled=False),
        )
        save_btn.pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(
            btn_row,
            text="取消",
            command=lambda: self._finish_login_bar(cancelled=True),
        ).pack(side=tk.LEFT)

        bar.update_idletasks()
        w = max(340, bar.winfo_reqwidth())
        h = max(120, bar.winfo_reqheight())
        sw = bar.winfo_screenwidth()
        sh = bar.winfo_screenheight()
        bar.geometry(f"{w}x{h}+{sw - w - 24}+{sh - h - 72}")
        bar.lift()
        self._login_bar = bar

    def _run_dry_run(self) -> None:
        cfg = self._persist_options()
        try:
            idx_filter = core.parse_index_filter(self.filter_var.get())
            core.run_upload_batch(
                music_dir=self.dir_var.get(),
                account=self.account_var.get(),
                mode=self.mode_var.get(),
                index_filter=idx_filter,
                dry_run=True,
                log_fn=self._log,
                config=cfg,
            )
        except Exception as exc:
            self._log(f"[演练失败] {exc}")

    def _start_upload(self) -> None:
        if self._is_busy():
            return
        cfg = self._persist_options()
        self._stop_event.clear()
        self.progress["value"] = 0
        self._set_busy(True)

        def _job() -> None:
            try:
                idx_filter = core.parse_index_filter(self.filter_var.get())
                core.run_upload_batch(
                    music_dir=self.dir_var.get(),
                    account=self.account_var.get(),
                    mode=self.mode_var.get(),
                    index_filter=idx_filter,
                    dry_run=False,
                    log_fn=self._log,
                    progress_fn=lambda d, t, n: self._msg_queue.put(("progress", (d, t, n))),
                    stop_flag=self._stop_event.is_set,
                    config=cfg,
                )
            except Exception as exc:
                self._log(f"[上传中止] {exc}")
                self._msg_queue.put(("error", exc))
            finally:
                self._msg_queue.put(("worker_done", None))

        self._worker = threading.Thread(target=_job, daemon=True)
        self._worker.start()

    def _request_stop(self) -> None:
        self._stop_event.set()
        self._log("已发送停止信号，将在当前专辑步骤完成后停止。")

    def _start_audit(self) -> None:
        if self._is_busy():
            return
        cfg = self._persist_options()
        self._set_busy(True)

        def _job() -> None:
            try:
                code = core._cmd_audit(
                    type(
                        "AuditArgs",
                        (),
                        {"dir": self.dir_var.get(), "account": self.account_var.get()},
                    )()
                )
                self._log(f"平台对账完成（退出码 {code}）。")
            except Exception as exc:
                self._log(f"[对账失败] {exc}")
                self._msg_queue.put(("error", exc))
            finally:
                self._msg_queue.put(("worker_done", None))

        self._worker = threading.Thread(target=_job, daemon=True)
        self._worker.start()


def main() -> int:
    """GUI 主入口。"""
    root = tk.Tk()
    NeteaseMusicPublisherGUI(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
