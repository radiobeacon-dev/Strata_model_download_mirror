#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
strata_hfmirror_gui.py -- Strata HF 镜像下载工具（图形界面）

这是 strata_hfmirror_patch.py 的 GUI 外壳：所有补丁 / 校验 / 还原 / 环境变量逻辑
都直接复用那个脚本（import 为模块），本文件只负责：
  * tkinter 界面
  * 在后台线程调用 core.main([...]) 执行操作
  * 把脚本的 print 输出实时重定向到日志框
  * 按钮到命令行参数的一一映射

双击运行 -> 图形界面；带参数运行 -> 等价于原命令行脚本（CLI 透传）。
"""

from __future__ import annotations

import os
import queue
import sys
import threading
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

# 复用现有补丁逻辑：不重写，只调用。
import strata_hfmirror_patch as core


APP_TITLE = "Strata HF 镜像下载工具"
DEFAULT_MIRROR = core.DEFAULT_MIRROR

# ---- 配色（深色主题，贴合 IDE 环境）----
BG = "#1e1e2e"
BG_PANEL = "#27273a"
BG_FIELD = "#313148"
FG = "#e4e4ef"
FG_DIM = "#9a9ab0"
ACCENT = "#7aa2f7"
ACCENT_HOVER = "#89b4fa"
GREEN = "#9ece6a"
YELLOW = "#e0af68"
RED = "#f7768e"
BORDER = "#3b3b54"

FONT_UI = ("Microsoft YaHei UI", 10)
FONT_UI_B = ("Microsoft YaHei UI", 10, "bold")
FONT_TITLE = ("Microsoft YaHei UI", 14, "bold")
FONT_LOG = ("Consolas", 9)


class _Redirector:
    """把 print 到 stdout/stderr 的内容塞进线程安全队列，由主线程轮询取出去写日志框。"""

    def __init__(self, q: "queue.Queue[str]"):
        self._q = q

    def write(self, s: str) -> int:
        if s:
            self._q.put(s)
        return len(s)

    def flush(self) -> None:
        pass


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.out_q: "queue.Queue[str]" = queue.Queue()
        self.busy = False
        self._build()
        self._poll_queue()
        # 启动时做一次只读检查，给用户一个初始状态
        self.root.after(200, self._initial_probe)

    # ---------------- UI 构建 ----------------
    def _build(self) -> None:
        self._all_buttons: list[tk.Button] = []
        self.root.title(APP_TITLE)
        self.root.configure(bg=BG)

        pad = {"padx": 12, "pady": 6}

        # 顶部标题栏 + 状态灯
        top = tk.Frame(self.root, bg=BG)
        top.pack(fill="x", **pad)
        tk.Label(top, text=APP_TITLE, font=FONT_TITLE, bg=BG, fg=FG).pack(side="left")
        self.status_dot = tk.Label(top, text="●", font=("Arial", 16), bg=BG, fg=FG_DIM)
        self.status_dot.pack(side="right", padx=(8, 0))
        self.status_text = tk.Label(top, text="就绪", font=FONT_UI, bg=BG, fg=FG_DIM)
        self.status_text.pack(side="right")

        tk.Label(
            self.root,
            text="把 Strata 的模型下载重定向到 Hugging Face 镜像站。升级 Strata 后，点「打补丁」即可恢复。",
            font=FONT_UI, bg=BG, fg=FG_DIM, justify="left",
        ).pack(fill="x", padx=12)

        # 配置区
        cfg = tk.LabelFrame(self.root, text=" 配置 ", font=FONT_UI_B, bg=BG_PANEL, fg=FG,
                            bd=1, relief="solid", padx=10, pady=8)
        cfg.pack(fill="x", padx=12, pady=8)
        cfg.columnconfigure(1, weight=1)

        tk.Label(cfg, text="镜像地址", font=FONT_UI, bg=BG_PANEL, fg=FG).grid(row=0, column=0, sticky="w", pady=4)
        self.mirror_var = tk.StringVar(value=DEFAULT_MIRROR)
        mirror_entry = tk.Entry(cfg, textvariable=self.mirror_var, font=FONT_UI,
                                bg=BG_FIELD, fg=FG, insertbackground=FG, relief="flat", bd=0)
        mirror_entry.grid(row=0, column=1, columnspan=3, sticky="ew", padx=(10, 0), pady=4, ipady=4)

        tk.Label(cfg, text="Control 目录", font=FONT_UI, bg=BG_PANEL, fg=FG).grid(row=1, column=0, sticky="w", pady=4)
        tk.Label(cfg, text="(留空自动定位)", font=("Microsoft YaHei UI", 8), bg=BG_PANEL, fg=FG_DIM)\
            .grid(row=2, column=0, sticky="nw")
        self.root_var = tk.StringVar(value="")
        root_entry = tk.Entry(cfg, textvariable=self.root_var, font=FONT_UI,
                              bg=BG_FIELD, fg=FG, insertbackground=FG, relief="flat", bd=0)
        root_entry.grid(row=1, column=1, columnspan=2, sticky="ew", padx=(10, 6), pady=4, ipady=4)
        self._mk_button(cfg, "浏览…", self._browse_root, width=8).grid(row=1, column=3, sticky="e", pady=4)

        # 高级选项
        opts = tk.Frame(cfg, bg=BG_PANEL)
        opts.grid(row=3, column=0, columnspan=4, sticky="w", pady=(8, 0))
        self.allver_var = tk.BooleanVar(value=False)
        self.noverify_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(opts, text="处理所有版本 (--all-versions)", variable=self.allver_var)\
            .pack(side="left", padx=(0, 16))
        ttk.Checkbutton(opts, text="跳过导入校验 (--no-verify)", variable=self.noverify_var)\
            .pack(side="left")

        # 操作按钮区
        act = tk.LabelFrame(self.root, text=" 常用操作 ", font=FONT_UI_B, bg=BG_PANEL, fg=FG,
                            bd=1, relief="solid", padx=10, pady=10)
        act.pack(fill="x", padx=12, pady=6)

        row1 = tk.Frame(act, bg=BG_PANEL)
        row1.pack(fill="x")
        self._mk_button(row1, "① 检查状态", lambda: self.run(["--check"]), accent=True).pack(side="left", padx=(0, 8))
        self._mk_button(row1, "② 打补丁", lambda: self.run([])).pack(side="left", padx=(0, 8))
        self._mk_button(row1, "③ 打补丁 + 写环境变量", lambda: self.run(["--set-env"]), accent=True).pack(side="left", padx=(0, 8))
        self._mk_button(row1, "预览 (dry-run)", lambda: self.run(["--dry-run"])).pack(side="left")

        tk.Label(act, text="推荐首次使用：先「③ 打补丁 + 写环境变量」，一步到位。升级 Strata 后：点「② 打补丁」。",
                 font=("Microsoft YaHei UI", 8), bg=BG_PANEL, fg=FG_DIM).pack(anchor="w", pady=(8, 0))

        # 还原区
        rst = tk.LabelFrame(self.root, text=" 还原 ", font=FONT_UI_B, bg=BG_PANEL, fg=FG,
                            bd=1, relief="solid", padx=10, pady=10)
        rst.pack(fill="x", padx=12, pady=6)
        row2 = tk.Frame(rst, bg=BG_PANEL)
        row2.pack(fill="x")
        self._mk_button(row2, "还原代码补丁", lambda: self.confirm_run(
            "还原代码补丁 (--restore)",
            "将从备份还原被修改的 3 个 .py 文件。\n\n注意：8 个环境变量仍在，Strata 依然会走镜像。\n要彻底还原请用「彻底还原」。",
            ["--restore"])).pack(side="left", padx=(0, 8))
        self._mk_button(row2, "删除环境变量", lambda: self.confirm_run(
            "删除环境变量 (--unset-env)",
            "将删除本方案写入的 8 个用户级环境变量（HF_ENDPOINT 等）。\n\n代码补丁不受影响。",
            ["--unset-env"])).pack(side="left", padx=(0, 8))
        self._mk_button(row2, "彻底还原（两层）", lambda: self.confirm_run(
            "彻底还原 (--restore --unset-env)",
            "将同时还原代码补丁并删除全部环境变量，回到完全未修改的官方状态。",
            ["--restore", "--unset-env"]), danger=True).pack(side="left")

        # 日志区
        logf = tk.LabelFrame(self.root, text=" 输出日志 ", font=FONT_UI_B, bg=BG_PANEL, fg=FG,
                             bd=1, relief="solid", padx=6, pady=6)
        logf.pack(fill="both", expand=True, padx=12, pady=6)

        logbar = tk.Frame(logf, bg=BG_PANEL)
        logbar.pack(fill="x", pady=(0, 4))
        self._mk_button(logbar, "清空", self._clear_log, width=8).pack(side="right")

        self.log = tk.Text(logf, font=FONT_LOG, bg="#1a1a28", fg="#cdd6f4",
                           insertbackground=FG, relief="flat", bd=0, wrap="word",
                           state="disabled", height=12)
        self.log.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(logf, command=self.log.yview)
        sb.pack(side="right", fill="y")
        self.log.configure(yscrollcommand=sb.set)

        self.log.tag_configure("ok", foreground=GREEN)
        self.log.tag_configure("fail", foreground=RED)
        self.log.tag_configure("warn", foreground=YELLOW)
        self.log.tag_configure("info", foreground=ACCENT)
        self.log.tag_configure("dim", foreground=FG_DIM)
        self.log.tag_configure("hdr", foreground="#cdd6f4", font=("Consolas", 9, "bold"))

        # 底部状态条
        self.footer = tk.Label(self.root, text="", font=("Microsoft YaHei UI", 9),
                               bg=BG, fg=FG_DIM, anchor="w")
        self.footer.pack(fill="x", padx=12, pady=(0, 8))

    def _mk_button(self, parent, text, cmd, width=None, accent=False, danger=False) -> tk.Button:
        bg = ACCENT if accent else BG_FIELD
        fg = "#1e1e2e" if accent else FG
        hover = ACCENT_HOVER if accent else BORDER
        b = tk.Button(parent, text=text, command=cmd, font=FONT_UI, width=width,
                      bg=bg, fg=fg, activebackground=hover, activeforeground=fg,
                      relief="flat", bd=0, padx=12, pady=5, cursor="hand2",
                      highlightthickness=0)
        if not accent and not danger:
            b.bind("<Enter>", lambda e, bb=b, h=hover: bb.config(bg=h))
            b.bind("<Leave>", lambda e, bb=b: bb.config(bg=BG_FIELD))
        if danger:
            b.config(bg=BG_FIELD, fg=RED)
            b.bind("<Enter>", lambda e, bb=b: bb.config(bg="#4a2b33"))
            b.bind("<Leave>", lambda e, bb=b: bb.config(bg=BG_FIELD))
        self._all_buttons.append(b)
        return b

    # ---------------- 交互 ----------------
    def _browse_root(self) -> None:
        d = filedialog.askdirectory(title="选择 Control 根目录（含 strata.py 与 strata_control/）")
        if d:
            self.root_var.set(d)

    def _clear_log(self) -> None:
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")

    def _append_log(self, text: str) -> None:
        self.log.configure(state="normal")
        for line in text.split("\n"):
            tag = self._tag_for(line)
            self.log.insert("end", line + "\n", tag)
        self.log.configure(state="disabled")
        self.log.see("end")

    @staticmethod
    def _tag_for(line: str) -> str:
        if "[OK]" in line or line.startswith("PASS"):
            return "ok"
        if "[FAIL]" in line or line.startswith("FAIL"):
            return "fail"
        if "[WARN]" in line:
            return "warn"
        if "[....]" in line or line.startswith("=="):
            return "info"
        if line.startswith("---"):
            return "hdr"
        return ""

    def _set_status(self, text: str, color: str) -> None:
        self.status_text.config(text=text, fg=color)
        self.status_dot.config(fg=color)

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        state = "disabled" if busy else "normal"
        for b in self._all_buttons:
            try:
                b.config(state=state)
            except tk.TclError:
                pass

    def confirm_run(self, title: str, msg: str, argv: list[str]) -> None:
        if self.busy:
            return
        if messagebox.askyesno(title, msg + "\n\n确定继续？", icon="warning"):
            self.run(argv)

    def run(self, argv: list[str]) -> None:
        """在后台线程执行 core.main(argv)，输出重定向到日志框。"""
        if self.busy:
            messagebox.showinfo("请稍候", "上一个操作还在进行中。")
            return

        mirror = self.mirror_var.get().strip() or DEFAULT_MIRROR
        full = ["--mirror", mirror] + argv
        custom_root = self.root_var.get().strip()
        if custom_root:
            full += ["--root", custom_root]
        if self.allver_var.get():
            full.append("--all-versions")
        if self.noverify_var.get():
            full.append("--no-verify")

        # dry-run 不写盘，其余操作前给出 Strata 运行提示
        self._clear_log()
        self._append_log("$ strata_hfmirror_patch " + " ".join(full) + "\n")
        self._set_busy(True)
        self._set_status("执行中…", YELLOW)
        self.footer.config(text="正在运行，请勿关闭窗口…")

        t = threading.Thread(target=self._worker, args=(full,), daemon=True)
        t.start()

    def _worker(self, argv: list[str]) -> None:
        old_out, old_err = sys.stdout, sys.stderr
        redir = _Redirector(self.out_q)
        sys.stdout = redir
        sys.stderr = redir
        code = 0
        try:
            code = core.main(argv)
        except SystemExit as e:  # argparse 可能 sys.exit
            code = e.code if isinstance(e.code, int) else 1
        except Exception as exc:  # noqa: BLE001
            print("  [FAIL] 未预期的错误：%s" % exc)
            code = 1
        finally:
            sys.stdout, sys.stderr = old_out, old_err
            self.out_q.put(("__DONE__", code))

    def _poll_queue(self) -> None:
        try:
            while True:
                item = self.out_q.get_nowait()
                if isinstance(item, tuple) and item and item[0] == "__DONE__":
                    self._on_done(item[1])
                else:
                    self._append_log(item)
        except queue.Empty:
            pass
        self.root.after(60, self._poll_queue)

    def _on_done(self, code: int) -> None:
        self._set_busy(False)
        if code == 0:
            self._set_status("完成 · 全部通过", GREEN)
            self.footer.config(text="✔ 操作成功完成。若 Strata 正在运行，请重启它以加载新配置。")
        elif code == 2:
            self._set_status("完成 · 有环境/路径问题", RED)
            self.footer.config(text="✘ 退出码 2：环境或路径问题（见日志）。")
        else:
            self._set_status("完成 · 有失败/警告项", YELLOW)
            self.footer.config(text="⚠ 退出码 1：有失败或警告项，请查看日志。")

    # ---------------- 启动时只读探测 ----------------
    def _initial_probe(self) -> None:
        roots = []
        try:
            roots = core.default_roots()
        except Exception:
            roots = []
        if not roots:
            self.footer.config(text="未自动定位到 Strata Control 目录，可在上方手动指定。")
            self._set_status("未检测到 Strata", YELLOW)
            return
        # 统计补丁状态（只读）
        patched = total = 0
        for r in roots:
            for rel in core.TARGETS:
                p = r / rel.replace("/", os.sep)
                if p.is_file():
                    total += 1
                    try:
                        if core.PATCH_MARKERS[rel] in core.read_text(p):
                            patched += 1
                    except Exception:
                        pass
        env_set = sum(1 for n in core.OWNED_ENV_VARS if core._user_env(n) is not None)
        running = False
        try:
            running = core.strata_running()
        except Exception:
            running = False
        self.footer.config(
            text="定位到 %d 个 Control 副本 · 补丁 %d/%d · 环境变量 %d/%d · Strata %s"
            % (len(roots), patched, total, env_set, len(core.OWNED_ENV_VARS),
               "运行中" if running else "未运行"))
        if patched == total and env_set == len(core.OWNED_ENV_VARS):
            self._set_status("已配置镜像", GREEN)
        elif patched == 0 and env_set == 0:
            self._set_status("未配置", FG_DIM)
        else:
            self._set_status("部分配置", YELLOW)


def _dpi_scale() -> float:
    """让窗口跟随系统 DPI 缩放：4K/高缩放下 tkinter 默认按 96dpi 画，窗口会偏小。"""
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)  # SYSTEM_DPI_AWARE
        except Exception:  # noqa: BLE001
            ctypes.windll.user32.SetProcessDPIAware()
        dpi = ctypes.windll.user32.GetDpiForSystem()
        return max(1.0, dpi / 96.0)
    except Exception:  # noqa: BLE001
        return 1.0


def run_gui() -> int:
    # 必须在创建任何窗口之前声明 DPI 感知，否则调用会静默失败、窗口按 96dpi 画（4K 下偏小）
    scale = _dpi_scale()
    root = tk.Tk()
    w, h = int(860 * scale), int(720 * scale)
    root.geometry("%dx%d" % (w, h))
    root.minsize(int(760 * scale), int(620 * scale))
    # 居中
    root.update_idletasks()
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    root.geometry("+%d+%d" % (max(0, (sw - w) // 2), max(0, (sh - h) // 2)))
    # ttk 样式微调
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    style.configure("TCheckbutton", background=BG_PANEL, foreground=FG, font=FONT_UI,
                    indicatorcolor=BG_FIELD, indicatorsize=15)
    style.map("TCheckbutton",
              background=[("active", BG_PANEL)], foreground=[("active", FG)],
              indicatorcolor=[("selected", ACCENT), ("active", BORDER)])
    style.configure("Vertical.TScrollbar", background=BG_FIELD, troughcolor=BG_PANEL,
                    bordercolor=BG_PANEL, arrowcolor=FG_DIM)
    App(root)
    root.mainloop()
    return 0


def _app_dir() -> str:
    """exe（或脚本）所在目录。PyInstaller onefile 下取 sys.executable 的目录。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def resource_path(rel: str) -> str:
    """解析随包资源路径：PyInstaller onefile 解压到 sys._MEIPASS。"""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        p = os.path.join(base, rel)
        if os.path.exists(p):
            return p
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), rel)


def main() -> int:
    # 带参数 -> CLI 透传（等价于原脚本）；无参数 -> GUI
    if len(sys.argv) > 1:
        # windowed 打包时 stdout/stderr 为 None，重定向到 exe 同目录日志文件，避免 print 崩溃
        if sys.stdout is None or sys.stderr is None:
            try:
                fh = open(os.path.join(_app_dir(), "strata_hfmirror_cli.log"), "a", encoding="utf-8")
                sys.stdout = fh
                sys.stderr = fh
            except OSError:
                pass
        return core.main(sys.argv[1:])
    return run_gui()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
