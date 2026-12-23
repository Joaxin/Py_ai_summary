#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AI Project Summary - 图形界面启动器（.pyw）

设计目标：
  · 零第三方依赖：只用标准库 tkinter，双击即可打开，不弹控制台窗口。
  · 复用 summarize_text_forAI.py 的全部逻辑：GUI 只负责收集参数、后台运行、展示日志。
  · 长任务不卡界面：扫描/读取/相似度在后台线程执行，stdout/stderr 实时回显到日志框。
  · 不改变命令行工具：所有参数仍可通过 summarize_text_forAI.py 使用。

界面特性：
  · 去掉大标题，直接进入项目目录与核心操作；卡片 + 标签页的现代扁平布局。
  · 扫描设置 / 选项分区可折叠与展开。
  · 文件结构预览：复用核心扫描逻辑，支持节点展开/折叠、按层级展开、
    全部展开/折叠，以及“仅看纳入”。
  · 仅复制到剪贴板（不写文件）模式与浅色运行日志标签页。

说明：
  · Windows 上直接双击本文件即可；Linux/macOS 需要系统安装 tkinter
    （Debian/Ubuntu: sudo apt install python3-tk）。
  · 日志区会自动去掉 ANSI 转义；运行期间可以继续滚动查看。
"""

import contextlib
import importlib.util
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import traceback
from collections import deque
from pathlib import Path

import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk

APP_DIR = Path(__file__).resolve().parent
CORE_PATH = APP_DIR / "summarize_text_forAI.py"
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
MAX_RECENT_DIRECTORIES = 12
MAX_LOG_LINES = 4000
_HISTORY_BASE = os.environ.get("APPDATA") or os.path.join(
    os.path.expanduser("~"), ".config"
)
HISTORY_DIR = Path(_HISTORY_BASE) / "AIProjectSummary"
HISTORY_FILE = HISTORY_DIR / "recent_directories.json"

# 「预设…」可一键追加的常见 AI Agent **全局**配置目录（主目录下，仅扫描主目录时用）。
# 全部以 "/" 开头做根锚定：只匹配扫描根目录下的这些目录，不会误伤子项目里的同名目录。
# 不进入默认排除值；`.agents` 等跨工具共享/项目上下文目录不纳入此预设。
AGENT_EXCLUDE_PRESET = (
    "/.claude/",
    "/.config/opencode/",
    "/.qoder/",
    "/.qoder-cn/",
    "/.workbuddy/",
    "/.workbuddy-ai/",
    "/.zcode/",
    "/.codex/",
    "/.gemini/",
    "/.qwen/",
    "/.codebuddy/",
    "/.trae/",
    "/.trae-cn/",
    "/.cursor/",
    "/.codeium/",
    "/.cline/",
    "/.roo/",
    "/.kiro/",
    "/.dsh/",
    "/.pi/",
    "/.copilot/",
    "/.continue/",
    "/.augment/",
    "/.kilocode/",
    "/.openclaw/",
    "/.config/goose/",
    "/.vibe/",
    "/.config/amp/",
    "/.factory/",
    "/.openhands/",
)

# 智能配置仅在项目内“实际存在”时才建议追加这些高噪音项，不往排除框塞无关规则
SMART_NOISE_DIRS = (
    ".venv",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "htmlcov",
    ".next",
    ".nuxt",
    ".turbo",
    ".parcel-cache",
    "coverage",
    "target",
    "vendor",
    ".gradle",
    "out",
    ".cache",
)
SMART_NOISE_FILES = (
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "bun.lockb",
    "poetry.lock",
    "uv.lock",
    "Cargo.lock",
    "composer.lock",
    "Gemfile.lock",
    "Pipfile.lock",
    "go.sum",
)
SMART_AGENT_DIR_NAMES = {
    token.strip("/") for token in AGENT_EXCLUDE_PRESET
}
SMART_AGENT_TOP_NAMES = {
    name for name in SMART_AGENT_DIR_NAMES if "/" not in name
}
SMART_SCAN_PRUNE = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", "venv", ".venv",
    "dist", "build", "target", ".next", ".nuxt",
} | set(SMART_NOISE_DIRS) | SMART_AGENT_TOP_NAMES

# 智能配置/撤销会修改的界面变量；恢复默认与撤销都基于这份列表
SMART_SETTING_ATTRS = (
    "var_extensions", "var_exclude", "var_templates", "var_simplify",
    "var_threshold", "var_max_read", "var_max_sim", "var_format",
    "var_token_budget", "var_token_encoding", "var_split_size",
    "var_content_rules", "var_max_files", "var_max_total_size", "var_max_depth",
    "var_secret_action", "var_changed_base", "var_include_log",
    "var_metadata", "var_no_gitignore", "var_no_ai_summaryignore",
    "var_no_clipboard", "var_clipboard_only", "var_verbose",
    "var_secret_scan", "var_line_numbers", "var_changed_only", "var_include_diff",
)

SMART_FIELD_LABELS = {
    "var_extensions": "扩展名",
    "var_exclude": "排除项",
    "var_templates": "模板目录",
    "var_simplify": "精简模式",
    "var_threshold": "相似度阈值",
    "var_max_read": "单文件读取上限",
    "var_max_sim": "相似度文件上限",
    "var_format": "输出格式",
    "var_token_budget": "Token 预算",
    "var_token_encoding": "Token 编码",
    "var_split_size": "分卷大小",
    "var_content_rules": "内容规则",
    "var_max_files": "最多文件数",
    "var_max_total_size": "正文总大小上限",
    "var_max_depth": "目录层级上限",
    "var_secret_action": "敏感信息动作",
    "var_changed_base": "Git 基准 ref",
    "var_include_log": "git log 条数",
    "var_metadata": "写入元数据",
    "var_no_gitignore": "忽略 .gitignore",
    "var_no_ai_summaryignore": "忽略 .ai-summaryignore",
    "var_no_clipboard": "不写剪贴板",
    "var_clipboard_only": "仅复制到剪贴板",
    "var_verbose": "详细日志",
    "var_secret_scan": "敏感信息扫描",
    "var_line_numbers": "正文加行号",
    "var_changed_only": "仅变更文件",
    "var_include_diff": "包含 git diff",
}


def load_recent_directories():
    """读取最近项目目录；文件损坏/无权限时静默返回空列表。"""
    try:
        data = json.loads(HISTORY_FILE.read_text(encoding="utf-8-sig"))
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    result = []
    seen = set()
    for item in data:
        if not isinstance(item, str) or not item.strip():
            continue
        path = os.path.abspath(os.path.expanduser(item.strip()))
        key = os.path.normcase(path)
        if key in seen:
            continue
        seen.add(key)
        result.append(path)
        if len(result) >= MAX_RECENT_DIRECTORIES:
            break
    return result


def save_recent_directories(paths):
    """原子写入最近项目目录；GUI 配置写失败不应影响主流程。"""
    try:
        HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        tmp_path = HISTORY_FILE.with_suffix(".tmp")
        tmp_path.write_text(
            json.dumps(list(paths), ensure_ascii=False, indent=2),
            encoding="utf-8",
            newline="\n",
        )
        os.replace(tmp_path, HISTORY_FILE)
    except Exception:
        pass

# ---- 配色（固定浅色）----
# 视觉参照 GPUI / Zed：浅色外壳 + 细分隔线 + 克制的单一强调色 + 高信息密度，
# 不做 Fluent 那种大圆角与亚克力。Tkinter 画不了真圆角，所以"卡片感"一律靠
# 1px 分隔线与色差表达，不靠阴影。
# 下面的模块级名字是当前主题的快照，由 apply_theme() 在模块导入期注入一次：
# 控件颜色与函数默认参数都在它之后才求值，晚一步就会 NameError。
THEMES = {
    # 浅色主题（唯一主题）：沿用原有取值，保证老用户看到的还是熟悉的那套
    "light": {
        "THEME_NAME": "light",
        "BG": "#eef2f7",
        "CARD": "#ffffff",
        "BORDER": "#dbe2ea",
        "TEXT": "#1e293b",
        "MUTED": "#475569",            # 原 #64748b 在 #eef2f7 上对比度偏低，压深达 AA
        "ACCENT": "#2563eb",
        "ACCENT_HOVER": "#1d4ed8",
        "ACCENT_PRESSED": "#1e40af",
        "ACCENT_SOFT": "#eaf1ff",
        "SUCCESS": "#15803d",
        "WARN": "#a14b07",
        "DANGER": "#dc2626",
        "LOG_BG": "#f4f6f9",
        "LOG_FG": "#334155",
        "ROW_ALT": "#f5f8fc",
        "FIELD_BG": "#f8fafc",
        # 浅色下这些值就是改造前散落在样式块里的字面量，取回来是为了让浅色主题
        # 与改造前逐像素一致——重构不该顺带改变已有观感。
        "INPUT_BG": "#ffffff",
        "INPUT_DISABLED_BG": "#f1f5f9",
        "DISABLED_FG": "#94a3b8",
        "HAIRLINE": "#94a3b8",
        "ON_ACCENT": "#ffffff",
        "ON_ACCENT_SOFT": "#bfdbfe",
        "BTN_SOFT_HOVER": "#f8fafc",
        "BTN_SOFT_PRESS": "#eef2f7",
        "BTN_SOFT_TEXT": "#334155",
        "PROGRESS_TROUGH": "#e2e8f0",
        # 逐位取改造前写在样式调用里的原始字面量，保证浅色观感不变
        "PRIMARY_DISABLED_BG": "#cbd5e1",
        "PRIMARY_DISABLED_FG": "#475569",
        "SOFT_DISABLED_BG": "#e2e8f0",
        "SOFT_DISABLED_FG": "#94a3b8",
        "TOOL_HOVER": "#f1f5f9",
        "TOOL_PRESS": "#e2e8f0",
        "TOOL_DISABLED_BG": "#f8fafc",
        "TOOL_DISABLED_FG": "#94a3b8",
        "HEADING_BG": "#f1f5f9",
        "HEADING_ACTIVE": "#e2e8f0",
        "SCROLL_TROUGH": "#f1f5f9",
        "SCROLL_THUMB": "#cbd5e1",
        "SCROLL_ARROW": "#64748b",
        "SEPARATOR": "#e2e8f0",
        # 取改造前的原始字面量，浅色标签页观感保持不变
        "TAB_BG": "#e2e8f0",
        "TAB_ACTIVE_BG": "#ffffff",
        "TAB_HOVER": "#eef2f7",
        "LOG_SCROLL_THUMB": "#cbd5e1",
        "LOG_SCROLL_ARROW": "#64748b",
        "LOG_SELECT_BG": "#dbeafe",
        "LOG_SELECT_FG": "#1e293b",
        "LOG_ERROR": "#b91c1c",
        "LOG_WARN": "#a14b07",
        "LOG_OK": "#15803d",
    },
}
DEFAULT_THEME = "light"


def apply_theme():
    """把（唯一的）浅色主题写进模块级全局名（BG / CARD / MUTED / ACCENT ...）。

    必须在模块导入期调用一次：颜色名会被大量函数默认参数引用（如 `color=MUTED`），
    这些默认值在 def 执行时（模块导入期）就求值，晚一步就 NameError、GUI 起不来。
    """
    palette = THEMES[DEFAULT_THEME]
    globals().update(palette)
    return palette["THEME_NAME"]


# 模块导入期就注入颜色名：晚一步，下方任何类的 def 行默认参数都会 NameError。
apply_theme()


_FONT_FAMILIES_CACHE = None


def pick_font(candidates):
    """按顺序挑选系统已安装的字体（缓存枚举结果），找不到则回落到 Tk 默认字体族。"""
    global _FONT_FAMILIES_CACHE
    try:
        if _FONT_FAMILIES_CACHE is None:
            _FONT_FAMILIES_CACHE = set(tkfont.families())
        for name in candidates:
            if name in _FONT_FAMILIES_CACHE:
                return name
        return tkfont.nametofont("TkDefaultFont").actual("family")
    except Exception:
        return candidates[0]


class _ToolTip:
    """悬停提示：把低频说明从界面上挪走，换回纵向空间。零第三方依赖。

    颜色在 `_show()` 里读全局名，所以调整配色后新弹出的提示会自动跟随。
    """

    _current = None

    def __init__(self, widget, text, font_ui="Segoe UI", delay=420):
        self.widget = widget
        self.text = text
        self.font_ui = font_ui
        self.delay = delay
        self._job = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<Button-1>", self._hide, add="+")
        widget.bind("<Unmap>", self._on_leave_or_gone, add="+")
        widget.bind("<Destroy>", self._on_leave_or_gone, add="+")

    def _on_leave_or_gone(self, _event=None):
        self._cancel()
        self._hide()

    def _schedule(self, _event=None):
        self._cancel()
        try:
            self._job = self.widget.after(self.delay, self._show)
        except Exception:
            pass

    def _cancel(self):
        if self._job is not None:
            try:
                self.widget.after_cancel(self._job)
            except Exception:
                pass
            self._job = None

    def _show(self):
        self._job = None
        self._hide()
        try:
            tip = tk.Toplevel(self.widget)
            tip.wm_overrideredirect(True)
            try:
                tip.wm_attributes("-topmost", True)
            except tk.TclError:
                pass
            tk.Label(
                tip,
                text=self.text,
                justify="left",
                wraplength=360,
                bg=BG,
                fg=TEXT,
                font=(self.font_ui, 8),
                padx=9,
                pady=6,
                highlightthickness=1,
                highlightbackground=BORDER,
                bd=0,
            ).pack()
            tip.update_idletasks()
            tw = tip.winfo_reqwidth()
            th = tip.winfo_reqheight()
            sw = self.widget.winfo_screenwidth()
            sh = self.widget.winfo_screenheight()
            x = self.widget.winfo_rootx() + 14
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
            if x + tw + 8 > sw:
                x = max(8, sw - tw - 8)
            if y + th + 8 > sh:
                y = max(8, self.widget.winfo_rooty() - th - 4)
            tip.wm_geometry("+{}+{}".format(x, y))
            tip.wm_deiconify()
            _ToolTip._current = tip
        except Exception:
            _ToolTip._current = None

    @classmethod
    def _hide(cls, _event=None):
        # 带 _event 是因为它同时被绑到 <Leave> / <Button-1> 上：Tk 回调一定会传 event。
        # 之前写成无参 classmethod，点击时直接 TypeError（截图测试实测抓到）。
        tip = _ToolTip._current
        _ToolTip._current = None
        if tip is not None:
            try:
                tip.destroy()
            except Exception:
                pass


class CollapsibleSection(tk.Frame):
    """带 ▸/▾ 箭头的可折叠卡片分区；点击标题栏展开或收起 body。"""

    def __init__(
        self, parent, title, subtitle="", expanded=False, font_ui="Segoe UI", on_toggle=None
    ):
        super().__init__(
            parent,
            bg=CARD,
            highlightthickness=1,
            highlightbackground=BORDER,
            highlightcolor=BORDER,
            bd=0,
        )
        self._expanded = False
        self._on_toggle = on_toggle
        self.header = tk.Frame(self, bg=CARD, cursor="hand2", takefocus=1)
        self.header.pack(fill="x")
        self.header.bind("<Return>", self._on_click)
        self.header.bind("<space>", self._on_click)
        self.arrow = tk.Label(
            self.header, text="▸", bg=CARD, fg=ACCENT, font=(font_ui, 10, "bold"), width=2
        )
        self.arrow.pack(side="left", padx=(10, 0), pady=8)
        self.title_label = tk.Label(
            self.header, text=title, bg=CARD, fg=TEXT, font=(font_ui, 10, "bold")
        )
        self.title_label.pack(side="left")
        self.subtitle_label = tk.Label(
            self.header, text=subtitle, bg=CARD, fg=MUTED, font=(font_ui, 9)
        )
        self.subtitle_label.pack(side="left", padx=(10, 0))
        for widget in (self.header, self.arrow, self.title_label, self.subtitle_label):
            widget.bind("<Button-1>", self._on_click)
            widget.bind("<Enter>", self._on_enter)
            widget.bind("<Leave>", self._on_leave)
        self.body = tk.Frame(self, bg=CARD)
        if expanded:
            self.expand()

    def set_subtitle(self, text):
        try:
            self.subtitle_label.configure(text=text)
        except tk.TclError:
            pass

    def _paint_header(self, color):
        for widget in (self.header, self.arrow, self.title_label, self.subtitle_label):
            widget.configure(bg=color)

    def _on_enter(self, _event=None):
        # 悬停反馈用 HEADING_BG，比近白的 BTN_SOFT_HOVER 更明显。
        self._paint_header(HEADING_BG)

    def _on_leave(self, event=None):
        if event is not None:
            try:
                under = self.winfo_containing(event.x_root, event.y_root)
                if under in (self.header, self.arrow, self.title_label, self.subtitle_label):
                    return
            except tk.TclError:
                pass
        self._paint_header(CARD)

    def _on_click(self, _event=None):
        self.toggle()

    def toggle(self):
        if self._expanded:
            self.collapse()
        else:
            self.expand()

    def expand(self):
        if self._expanded:
            return
        self.body.pack(fill="x", padx=14, pady=(0, 12))
        self.arrow.configure(text="▾")
        self._expanded = True
        if self._on_toggle is not None:
            self._on_toggle(self, True)

    def collapse(self):
        if not self._expanded:
            return
        self.body.pack_forget()
        self.arrow.configure(text="▸")
        self._expanded = False
        if self._on_toggle is not None:
            self._on_toggle(self, False)


def bind_wrap(label, host, pad=24):
    """让长文案随容器宽度自动换行，防止撑宽或截断。"""
    def _update(event):
        width = max(160, int(event.width) - pad)
        try:
            label.configure(wraplength=width)
        except tk.TclError:
            pass

    host.bind("<Configure>", _update, add="+")


def load_core():
    """按绝对路径加载同目录的 summarize_text_forAI.py（不依赖 CWD）。"""
    spec = importlib.util.spec_from_file_location("summarize_text_forAI", str(CORE_PATH))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载核心脚本：{CORE_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def enable_dpi_awareness():
    """Windows 高分屏下避免界面发虚；其它平台直接跳过。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def open_path(path):
    """用系统默认程序打开文件或目录。"""
    if not path:
        return
    if sys.platform == "win32":
        os.startfile(path)  # type: ignore[attr-defined]
    else:
        cmd = "open" if sys.platform == "darwin" else "xdg-open"
        subprocess.Popen(
            [cmd, path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )


class QueueWriter:
    """把 print()/进度输出转发到 GUI 队列；非 tty，因此核心脚本自动退化为行日志。"""

    def __init__(self, target_queue, kind="out"):
        self.queue = target_queue
        self.kind = kind
        self._buf = []

    def write(self, text):
        if not text:
            return 0
        if "\n" not in text:
            self._buf.append(text)
            return len(text)
        self._buf.append(text)
        joined = "".join(self._buf)
        self._buf.clear()
        if joined.endswith("\n"):
            self.queue.put((self.kind, joined))
        else:
            head, tail = joined.rsplit("\n", 1)
            self.queue.put((self.kind, head + "\n"))
            if tail:
                self._buf.append(tail)
        return len(text)

    def flush(self):
        if self._buf:
            self.queue.put((self.kind, "".join(self._buf)))
            self._buf.clear()

    def isatty(self):
        return False

    def reconfigure(self, **kwargs):
        # 核心脚本会尝试 sys.stdout.reconfigure(...)，这里静默接受
        pass


# ---------------------------------------------------------------------------
# 排除目录点选（「排除目录」标签页）：扫描子目录 + 统计 → 点击勾选 → 重写排除项
# ---------------------------------------------------------------------------

EXCLUDE_PICK_MAX_DIRS = 5000
_SCAN_PRUNE_INNER = {".git", ".hg", ".svn"}
EXCLUDE_TAB_HINT = (
    "点击目录勾选 / 取消排除（☑ 已排除 · ☐ 未排除 · ⊟ 部分子目录被排除）；"
    "本表只管排除规则，不代表文件会不会进正文（那由扩展名、大小与上限决定），"
    "也不会删除任何文件。"
)


class ScanCancelled(Exception):
    pass


def _entry_is_nonlink(entry):
    """跳过符号链接 / Windows junction，避免扫描成环。"""
    try:
        if entry.is_symlink():
            return False
        is_junction = getattr(entry, "is_junction", None)
        if is_junction is not None and is_junction():
            return False
        return True
    except OSError:
        return False


def _entry_is_real_dir(entry):
    """只接受真正的目录：跳过符号链接 / Windows junction，避免扫描成环。"""
    try:
        return _entry_is_nonlink(entry) and entry.is_dir(follow_symlinks=False)
    except OSError:
        return False


def scan_project_directories(
    core,
    root_dir,
    exclude_text,
    limit=EXCLUDE_PICK_MAX_DIRS,
    cancel_check=None,
    progress_cb=None,
):
    """
    单遍 BFS 列出 root_dir 下的子目录并同时统计文件数 / 子目录数。

    返回 (dirs, counts, truncated)：
      · dirs      可供点选的目录相对路径（正斜杠，不含根目录，父先于子）
      · counts    rel -> (文件数, 子目录数)，包含根目录 ""；
                  被排除目录 / VCS 目录只统计其浅层直接文件，不深入其内部
                  （其子目录数记 0），避免对 node_modules 等大目录做全树遍历
      · truncated 目录数超过 limit
    """
    if cancel_check is None:
        cancel_check = lambda: False

    def check_cancel():
        if cancel_check():
            raise ScanCancelled()

    exclude_dirs, _, _ = core.parse_exclude(exclude_text)
    root_dir = os.path.abspath(root_dir)
    dirs = []
    direct_files = {}
    pending = deque()

    root_files = 0
    top = []
    with os.scandir(root_dir) as it:
        for entry in it:
            try:
                if not _entry_is_nonlink(entry):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    top.append(entry.name)
                elif entry.is_file(follow_symlinks=False):
                    root_files += 1
            except OSError:
                continue
    direct_files[""] = root_files
    for name in sorted(top, key=str.casefold):
        pending.append((name, os.path.join(root_dir, name)))

    # 单遍 BFS：同时收集目录、统计直接文件、并按排除规则/VCS 剪枝
    while pending:
        check_cancel()
        if len(dirs) >= limit:
            return dirs, {}, True
        name, abs_path = pending.popleft()
        rel = os.path.relpath(abs_path, root_dir).replace(os.sep, "/")
        dirs.append(rel)
        if progress_cb is not None and len(dirs) % 100 == 0:
            progress_cb(len(dirs))
        prune_inner = name in _SCAN_PRUNE_INNER or (
            bool(exclude_dirs)
            and core.is_excluded(
                abs_path, True, root_dir, exclude_dirs, set(), set()
            )
        )
        files = 0
        child_names = []
        try:
            with os.scandir(abs_path) as it:
                for entry in it:
                    try:
                        if not _entry_is_nonlink(entry):
                            continue
                        if entry.is_file(follow_symlinks=False):
                            files += 1
                        elif not prune_inner and entry.is_dir(follow_symlinks=False):
                            child_names.append(entry.name)
                    except OSError:
                        continue
        except OSError:
            pass
        direct_files[rel] = files
        if child_names:
            for child in sorted(child_names, key=str.casefold):
                pending.append((child, os.path.join(abs_path, child)))

    # dirs 为严格父先于子顺序，逆序即可完成自底向上累加
    counts = {rel: [direct_files.get(rel, 0), 0] for rel in [""] + dirs}
    for rel in reversed(dirs):
        parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
        if parent in counts:
            counts[parent][0] += counts[rel][0]
            counts[parent][1] += counts[rel][1] + 1
    return dirs, {rel: (pair[0], pair[1]) for rel, pair in counts.items()}, False


def split_exclude_tokens(exclude_text):
    return [token.strip() for token in str(exclude_text or "").split(",") if token.strip()]


def is_directory_exclude_token(core, token):
    """借助核心 parse_exclude 判断一个逗号分隔项是否纯目录规则，避免两套解析口径漂移。"""
    try:
        dirs, files, patterns = core.parse_exclude(token)
    except Exception:
        return False
    return bool(dirs) and not files and not patterns


def root_anchored_dir_rules(core, exclude_text):
    """返回当前排除项里以 '/' 根锚定的目录规则集合（不含前导 '/'，casefold 便于比较）。"""
    exclude_dirs, _, _ = core.parse_exclude(exclude_text)
    return {
        rule[1:].casefold()
        for rule in exclude_dirs
        if rule.startswith("/")
    }


def unanchored_dir_rules(core, exclude_text):
    """返回当前排除项里"未根锚定"的目录规则（形如 dist/、a/b/），casefold 便于比较。"""
    exclude_dirs, _, _ = core.parse_exclude(exclude_text)
    rules = set()
    for rule in exclude_dirs:
        if rule.startswith("/"):
            continue
        rules.add(rule.replace("\\", "/").strip("/").casefold())
    return rules


def format_dir_exclude_token(core, rel, root_anchored_dirs=None, unanchored_dirs=None):
    """
    把点选的目录格式化为排除项条目：顶层目录，以及原本就是根锚定规则的目录，
    输出为 `/rel/`，避免写成 `rel/` 后在任意子层级误伤同名目录（如子项目里的
    `.claude/`）。其它深层目录保持 `a/b/` 的相对路径写法。

    unanchored_dirs：原本就存在的 `dist/` 这类"任意层级同名目录"规则。命中时保持原写法，
    不能升级成 `/dist/` —— 那会把子项目里的 packages/app/dist/ 重新放回 summary。
    """
    rel = str(rel or "").replace("\\", "/").strip("/")
    if not rel:
        return ""
    is_root_level = "/" not in rel
    was_root_anchored = bool(root_anchored_dirs) and rel.casefold() in root_anchored_dirs
    was_unanchored = bool(unanchored_dirs) and rel.casefold() in unanchored_dirs
    if was_root_anchored:
        return "/" + rel + "/"
    if is_root_level and not was_unanchored:
        return "/" + rel + "/"
    return rel + "/"


def merge_exclude_text(core, exclude_text, selected_dirs):
    """
    保留非目录排除项（文件名 / 扩展名 / 通配符），把目录规则重写为点选结果。

    目录规则输出为明确的路径（顶层目录写 `/name/` 根锚定，深层目录写 `a/b/`）：
    与原先 basename 或相对路径规则在当前项目目录树上等价，同时避免“取消一个
    同名目录却误伤其他目录”，也保留已有 `/xxx/` 规则的根锚定语义。
    """
    selected = set(selected_dirs)
    existing_anchored = root_anchored_dir_rules(core, exclude_text)
    existing_unanchored = unanchored_dir_rules(core, exclude_text)
    minimal = []
    for rel in sorted(selected, key=str.casefold):
        parts = rel.split("/")
        if any("/".join(parts[:i]) in selected for i in range(1, len(parts))):
            continue
        token = format_dir_exclude_token(core, rel, existing_anchored, existing_unanchored)
        if token:
            minimal.append(token)

    result = []
    dirs_written = False
    for token in split_exclude_tokens(exclude_text):
        if is_directory_exclude_token(core, token):
            if not dirs_written:
                result.extend(minimal)
                dirs_written = True
            continue
        result.append(token)
    if not dirs_written:
        result.extend(minimal)
    return ", ".join(result)


PREVIEW_SKIP_REASON_LABELS = {
    "UNCHANGED": "未变更 (changed-only)",
    "NOT-SELECTED": "未选中 (files-from)",
    "SKIPPED: max-depth": "超限 max-depth",
    "SKIPPED: max-files": "超限 max-files",
    "SKIPPED: max-total-size": "超限 max-total-size",
}


def preview_skip_reason_label(tag):
    """把核心选择/上限阶段给出的跳过原因转成 GUI 展示用短标签。"""
    tag = str(tag or "")
    return PREVIEW_SKIP_REASON_LABELS.get(tag, tag or "已跳过")


def _norm_exclude_key(token):
    value = str(token or "").replace("\\", "/").strip()
    while value.startswith("./"):
        value = value[2:]
    root_anchor = value.startswith("/")
    is_dir = value.endswith("/")
    value = value.strip("/")
    if not value:
        return ""
    return ("/" if root_anchor else "") + value.casefold() + ("/" if is_dir else "")


def _append_unique_exclude_tokens(existing_text, additions):
    existing = split_exclude_tokens(existing_text)
    seen = {_norm_exclude_key(tok) for tok in existing}
    added = []
    for tok in additions:
        key = _norm_exclude_key(tok)
        if key and key not in seen and not (key.startswith("/") and key[1:] in seen):
            seen.add(key)
            existing.append(tok)
            added.append(tok)
    return ", ".join(existing), added


def root_anchored_file_rules(core, exclude_text):
    _, exclude_files, _ = core.parse_exclude(exclude_text)
    return {rule[1:].casefold() for rule in exclude_files if rule.startswith("/")}


def unanchored_file_rules(core, exclude_text):
    _, exclude_files, _ = core.parse_exclude(exclude_text)
    return {
        rule.replace("\\", "/").strip("/").casefold()
        for rule in exclude_files
        if not rule.startswith("/")
    }


def format_file_exclude_token(core, rel, root_anchored_files=None, unanchored_files=None):
    """顶层文件默认写 `/name`，避免无斜杠规则误排全项目所有子目录里的同名文件。"""
    rel = str(rel or "").replace("\\", "/").strip("/")
    if not rel:
        return ""
    is_root_level = "/" not in rel
    was_root_anchored = bool(root_anchored_files) and rel.casefold() in root_anchored_files
    was_unanchored = bool(unanchored_files) and rel.casefold() in unanchored_files
    if was_root_anchored:
        return "/" + rel
    if is_root_level and not was_unanchored:
        return "/" + rel
    return rel


def analyze_project_for_smart_config(
    core,
    root_dir,
    exclude_text,
    extensions_text,
    max_sample=3000,
    use_gitignore=True,
    use_ai_summaryignore=True,
):
    """纯本地轻量体检：检测高噪音目录/锁文件、技术栈、体量与 Git 改动（不写盘、不联网）。"""
    root_dir = os.path.abspath(root_dir)
    exclude_dirs, exclude_files, exclude_patterns = core.parse_exclude(exclude_text)
    ext_set = set(core.normalize_extensions(extensions_text))
    ordered_ignore_rules = []
    if use_gitignore:
        gi_path = os.path.join(root_dir, ".gitignore")
        if os.path.isfile(gi_path):
            ordered_ignore_rules.extend(core.parse_ignore_rules(gi_path))
    if use_ai_summaryignore:
        ai_path = os.path.join(root_dir, ".ai-summaryignore")
        if os.path.isfile(ai_path):
            ordered_ignore_rules.extend(core.parse_ignore_rules(ai_path))

    top_dirs = []
    with os.scandir(root_dir) as it:
        for entry in it:
            try:
                if entry.is_symlink():
                    continue
                is_junction = getattr(entry, "is_junction", None)
                if is_junction is not None and is_junction():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    top_dirs.append(entry.name)
            except OSError:
                continue

    noise_dirs = []
    noise_dir_keys = {d.casefold() for d in SMART_NOISE_DIRS}
    for name in sorted(top_dirs, key=str.casefold):
        if name.casefold() not in noise_dir_keys:
            continue
        abs_p = os.path.join(root_dir, name)
        if not core.is_excluded(abs_p, True, root_dir, exclude_dirs, exclude_files, exclude_patterns):
            noise_dirs.append(f"/{name}/")

    agent_hits = [name for name in top_dirs if name in SMART_AGENT_DIR_NAMES]
    # 有些 Agent 配置目录在 .config/ 下（如 .config/opencode）
    config_dir = os.path.join(root_dir, ".config")
    is_junction_fn = getattr(os.path, "isjunction", None)
    if (
        os.path.isdir(config_dir)
        and not os.path.islink(config_dir)
        and not (is_junction_fn is not None and is_junction_fn(config_dir))
    ):
        try:
            with os.scandir(config_dir) as config_it:
                for entry in config_it:
                    try:
                        if _entry_is_real_dir(entry):
                            rel_agent = f".config/{entry.name}"
                            if rel_agent in SMART_AGENT_DIR_NAMES:
                                agent_hits.append(rel_agent)
                    except OSError:
                        continue
        except OSError:
            pass
    suggest_agent_preset = len(agent_hits) > 0

    # 快速采样遍历：估算候选文本体积、发现锁文件与最大的 5 个文件/目录
    noise_file_set = {name.casefold(): name for name in SMART_NOISE_FILES}
    found_lockfiles = set()
    sample_rels = []
    largest = []
    dir_totals = {}
    total_bytes = 0
    seen_files = 0
    truncated = False

    for dirpath, dirnames, filenames in os.walk(root_dir, topdown=True, followlinks=False):
        pruned = []
        for dn in dirnames:
            if dn in SMART_SCAN_PRUNE:
                continue
            df = os.path.join(dirpath, dn)
            if os.path.islink(df) or (is_junction_fn is not None and is_junction_fn(df)):
                continue
            rel_d = os.path.relpath(df, root_dir).replace(os.sep, "/")
            if rel_d in SMART_AGENT_DIR_NAMES:
                continue
            if core.is_excluded(df, True, root_dir, exclude_dirs, exclude_files, exclude_patterns):
                continue
            if core.is_excluded_ordered(rel_d, True, ordered_ignore_rules):
                continue
            pruned.append(dn)
        dirnames[:] = sorted(pruned, key=str.casefold)

        for fn in filenames:
            seen_files += 1
            if seen_files > max_sample:
                truncated = True
                break
            fp = os.path.join(dirpath, fn)
            rel = os.path.relpath(fp, root_dir).replace(os.sep, "/")
            sample_rels.append(rel)
            if core.is_excluded(fp, False, root_dir, exclude_dirs, exclude_files, exclude_patterns):
                continue
            if core.is_excluded_ordered(rel, False, ordered_ignore_rules):
                continue
            if fn.casefold() in noise_file_set:
                found_lockfiles.add(noise_file_set[fn.casefold()])
                continue
            if os.path.splitext(fn)[1].lower() not in ext_set:
                continue
            try:
                sz = os.path.getsize(fp)
            except OSError:
                continue
            total_bytes += sz
            largest.append((sz, rel))
            head = rel.split("/", 1)
            if len(head) == 2:
                dir_totals[head[0]] = dir_totals.get(head[0], 0) + sz
        if truncated:
            break

    largest.sort(key=lambda item: (-item[0], item[1]))
    top_dirs_by_size = sorted(
        dir_totals.items(), key=lambda item: (-item[1], item[0])
    )[:5]
    try:
        stack = core.detect_project_stack(root_dir, sample_rels)
    except Exception:
        stack = {"stacks": ["unknown"], "frameworks": [], "build": "unknown"}

    has_git = os.path.exists(os.path.join(root_dir, ".git"))
    git_changed = 0
    git_has_commits = False
    if has_git:
        try:
            core._run_git(root_dir, ["rev-parse", "--verify", "HEAD"])
            git_has_commits = True
            git_changed = len(core.git_changed_files(root_dir, "HEAD"))
        except Exception:
            git_changed = 0

    est_tokens = int(total_bytes / 3.5)
    return {
        "root_dir": root_dir,
        "stack": stack,
        "noise_dirs": noise_dirs,
        "lockfiles": sorted(found_lockfiles, key=str.casefold),
        "agent_hits": sorted(agent_hits, key=str.casefold),
        "suggest_agent_preset": suggest_agent_preset,
        "has_project_config": os.path.isfile(os.path.join(root_dir, ".ai-summary.json")),
        "has_git": has_git,
        "git_has_commits": git_has_commits,
        "git_changed": git_changed,
        "total_bytes": total_bytes,
        "est_tokens": est_tokens,
        "truncated": truncated,
        "top_files": [(rel, sz) for sz, rel in largest[:5]],
        "top_dirs": top_dirs_by_size,
    }


class SummaryGUI:
    def __init__(self, root, core):
        self.root = root
        self.core = core
        self.queue = queue.Queue()
        self.running = False
        self.closed = False
        self.last_output = None
        self.started_at = 0.0
        self._no_clipboard_before_only = True
        self._recent_directories = load_recent_directories()
        self._preview_generation = 0
        self._preview_data = None
        self._preview_tree_nodes = {}
        self._preview_loaded_dirs = set()
        self._preview_render_ctx = None
        self._preview_scanning = False
        self._preview_stale_during_scan = False
        # 「文件结构 · 放大选择」独立窗口状态
        self._preview_popup = None
        self._preview_popup_tree = None
        self._preview_popup_summary = None
        self._preview_popup_filter = None
        self._preview_popup_hint = None
        self._preview_popup_pending = False
        self._preview_popup_nodes = {}
        self._preview_popup_loaded_dirs = set()
        self._preview_popup_render_ctx = None
        self._popup_selected_dirs = set()
        self._popup_selected_files = set()
        self._popup_saved_open = set()
        self._popup_saved_closed = set()
        self._popup_last_filter_active = False
        self._popup_managed_tokens = set()
        self._popup_applying = False
        # 「排除目录」标签页状态
        self._exclude_generation = 0
        self._exclude_scanning = False
        self._exclude_loaded = False
        self._exclude_dirty = True
        self._exclude_truncated = False
        self._exclude_scan_cancel = None
        self._exclude_scan_progress = 0
        self._exclude_poll_after_id = None
        self._exclude_refresh_after_id = None
        self._exclude_filter_after_id = None
        self._exclude_stale_during_scan = False
        self._exclude_needs_rescan = False
        self._exclude_root_dir = None
        self._exclude_scanned_dir_rules = None
        self._exclude_dirs = []
        self._exclude_parent_of = {}
        self._exclude_children = {}
        self._exclude_counts = {}
        self._exclude_selected = set()
        self._exclude_visible_dirs = []
        self._exclude_visible_set = set()
        self._exclude_loaded_dirs = set()
        self._exclude_covered = {}
        self._exclude_partial = set()
        self._exclude_internal_update = False
        self._defaults = None
        self._exclude_text_after_id = None
        self._exclude_pending_popup_sync = False
        self._popup_filter_after_id = None
        # 「智能配置」状态
        self._smart_scanning = False
        self._smart_undo_snapshot = None
        self._smart_undo_index = None
        self._smart_dialog = None
        self._smart_dialog_apply_btn = None
        self._smart_dialog_text = None
        self._default_ui_state = None
        self._config_hint_text = ""
        self._config_hint_color = MUTED
        self._config_btn_tip = None
        # 「最终生效配置」提示与弹窗状态
        self._config_hint_after_id = None
        self._effective_config_window = None

        # 模块导入期已调用 apply_theme() 落到模块全局；此处直接构建界面与样式
        self._build_style()
        self._build_ui()
        self._load_defaults()
        self._default_ui_state = self._capture_smart_state()
        self._bind_preview_staleness()
        self._bind_exclude_tab()
        self._bind_config_hint()
        self._refresh_config_hint()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.bind("<Control-Return>", lambda _e: self._start())
        self.root.bind("<F5>", self._on_f5_refresh)
        self._on_secret_scan_toggle()
        self._on_git_ref_toggle()
        self._sync_clipboard_controls()
        self._update_section_summaries()
        self._update_tab_titles()
        self._update_folder_button_state()
        self._update_smart_undo_state()
        self.root.after(80, self._poll_queue)
        initial_dir = self.var_directory.get().strip()
        if initial_dir and os.path.isdir(initial_dir):
            self.root.after(200, lambda d=initial_dir: self._auto_initial_preview(d))

    # ------------------------------------------------------------------
    # 界面样式与布局
    # ------------------------------------------------------------------
    def _build_style(self):
        style = ttk.Style(self.root)
        try:
            if "clam" in style.theme_names():
                style.theme_use("clam")
        except tk.TclError:
            pass

        self.font_ui = pick_font(
            ["Microsoft YaHei UI", "PingFang SC", "Noto Sans CJK SC", "Segoe UI", "DejaVu Sans"]
        )
        self.font_mono = pick_font(
            ["Consolas", "Cascadia Mono", "JetBrains Mono", "DejaVu Sans Mono", "Courier New"]
        )
        ui = self.font_ui
        self.root.configure(bg=BG)

        self.root.option_add("*TCombobox*Listbox.background", CARD)
        self.root.option_add("*TCombobox*Listbox.foreground", TEXT)
        self.root.option_add("*TCombobox*Listbox.selectBackground", ACCENT_SOFT)
        self.root.option_add("*TCombobox*Listbox.selectForeground", TEXT)

        style.configure(".", font=(ui, 9), background=BG, foreground=TEXT)
        style.configure("TFrame", background=BG)
        style.configure("TLabel", background=BG, foreground=TEXT)

        style.configure(
            "TEntry",
            fieldbackground=INPUT_BG,
            foreground=TEXT,
            bordercolor=BORDER,
            lightcolor=BORDER,
            darkcolor=BORDER,
            padding=(7, 4),
        )
        style.map(
            "TEntry",
            bordercolor=[("focus", ACCENT), ("active", HAIRLINE)],
            lightcolor=[("focus", ACCENT), ("active", HAIRLINE)],
            darkcolor=[("focus", ACCENT), ("active", HAIRLINE)],
            fieldbackground=[("disabled", INPUT_DISABLED_BG)],
            foreground=[("disabled", DISABLED_FG)],
        )

        style.configure(
            "TCombobox",
            fieldbackground=INPUT_BG,
            background=CARD,
            foreground=TEXT,
            arrowcolor=MUTED,
            bordercolor=BORDER,
            lightcolor=BORDER,
            darkcolor=BORDER,
            padding=(7, 4),
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", INPUT_BG), ("disabled", INPUT_DISABLED_BG)],
            foreground=[("disabled", DISABLED_FG)],
            selectbackground=[("readonly", INPUT_BG)],
            selectforeground=[("readonly", TEXT)],
            background=[("active", CARD), ("disabled", INPUT_DISABLED_BG)],
            arrowcolor=[("disabled", DISABLED_FG)],
            bordercolor=[("focus", ACCENT), ("active", HAIRLINE)],
            lightcolor=[("focus", ACCENT), ("active", HAIRLINE)],
            darkcolor=[("focus", ACCENT), ("active", HAIRLINE)],
        )

        self._style_button(
            "Primary.TButton", ACCENT, ON_ACCENT, ACCENT_HOVER, ACCENT_PRESSED, ACCENT,
            PRIMARY_DISABLED_BG, PRIMARY_DISABLED_FG, (14, 6), (ui, 9, "bold"),
        )
        self._style_button(
            "Soft.TButton", CARD, TEXT, BTN_SOFT_HOVER, BTN_SOFT_PRESS, BORDER,
            SOFT_DISABLED_BG, SOFT_DISABLED_FG, (10, 5), (ui, 9),
        )
        self._style_button(
            "Tool.TButton", CARD, BTN_SOFT_TEXT, TOOL_HOVER, TOOL_PRESS, BORDER,
            TOOL_DISABLED_BG, TOOL_DISABLED_FG, (8, 4), (ui, 9),
        )
        self._style_button(
            "Soft.TMenubutton", CARD, TEXT, BTN_SOFT_HOVER, BTN_SOFT_PRESS, BORDER,
            SOFT_DISABLED_BG, SOFT_DISABLED_FG, (10, 5), (ui, 9),
        )

        style.configure("TCheckbutton", background=CARD, foreground=TEXT, font=(ui, 9), padding=(2, 3))
        style.map(
            "TCheckbutton",
            background=[("active", CARD)],
            foreground=[("disabled", DISABLED_FG)],
        )

        style.configure(
            "App.Horizontal.TProgressbar",
            troughcolor=PROGRESS_TROUGH,
            background=ACCENT,
            bordercolor=PROGRESS_TROUGH,
            lightcolor=ACCENT,
            darkcolor=ACCENT,
            thickness=6,
        )

        row_h = max(26, tkfont.Font(family=ui, size=9).metrics("linespace") + 10)
        style.configure(
            "App.Treeview",
            background=CARD,
            fieldbackground=CARD,
            foreground=TEXT,
            rowheight=row_h,
            font=(ui, 9),
            bordercolor=BORDER,
            lightcolor=CARD,
            darkcolor=CARD,
            borderwidth=0,
        )
        style.map(
            "App.Treeview",
            background=[("selected", ACCENT_SOFT)],
            foreground=[("selected", TEXT)],
        )
        style.configure(
            "App.Treeview.Heading",
            background=HEADING_BG,
            foreground=MUTED,
            font=(ui, 9, "bold"),
            relief="flat",
            padding=(8, 6),
            bordercolor=BORDER,
            lightcolor=HEADING_BG,
            darkcolor=HEADING_BG,
        )
        style.map("App.Treeview.Heading", background=[("active", HEADING_ACTIVE)])

        style.configure(
            "TNotebook",
            background=BG,
            borderwidth=0,
            bordercolor=BORDER,
            lightcolor=BORDER,
            darkcolor=BORDER,
            tabmargins=(0, 0, 0, 0),
        )
        style.configure(
            "TNotebook.Tab",
            background=TAB_BG,
            foreground=MUTED,
            font=(ui, 9, "bold"),
            padding=(14, 6),
            borderwidth=0,
            focuscolor=BG,
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", TAB_ACTIVE_BG), ("active", TAB_HOVER)],
            foreground=[("selected", ACCENT), ("active", TEXT)],
        )

        style.configure(
            "App.Vertical.TScrollbar",
            background=SCROLL_THUMB,
            troughcolor=SCROLL_TROUGH,
            bordercolor=SCROLL_TROUGH,
            lightcolor=SCROLL_THUMB,
            darkcolor=SCROLL_THUMB,
            arrowcolor=SCROLL_ARROW,
            arrowsize=12,
            gripcount=0,
        )
        style.configure(
            "App.Horizontal.TScrollbar",
            background=SCROLL_THUMB,
            troughcolor=SCROLL_TROUGH,
            bordercolor=SCROLL_TROUGH,
            lightcolor=SCROLL_THUMB,
            darkcolor=SCROLL_THUMB,
            arrowcolor=SCROLL_ARROW,
            arrowsize=12,
            gripcount=0,
        )
        style.configure(
            "Log.Vertical.TScrollbar",
            background=LOG_SCROLL_THUMB,
            troughcolor=LOG_BG,
            bordercolor=LOG_BG,
            lightcolor=LOG_SCROLL_THUMB,
            darkcolor=LOG_SCROLL_THUMB,
            arrowcolor=LOG_SCROLL_ARROW,
            arrowsize=12,
            gripcount=0,
        )
        style.configure(
            "Log.Horizontal.TScrollbar",
            background=LOG_SCROLL_THUMB,
            troughcolor=LOG_BG,
            bordercolor=LOG_BG,
            lightcolor=LOG_SCROLL_THUMB,
            darkcolor=LOG_SCROLL_THUMB,
            arrowcolor=LOG_SCROLL_ARROW,
            arrowsize=12,
            gripcount=0,
        )

    def _style_button(
        self, name, bg, fg, hover, pressed, border,
        disabled_bg, disabled_fg, padding, font,
    ):
        style = ttk.Style(self.root)
        style.configure(
            name,
            background=bg,
            foreground=fg,
            bordercolor=border,
            lightcolor=bg,
            darkcolor=bg,
            focuscolor=bg,
            borderwidth=1 if border != bg else 0,
            focusthickness=0,
            padding=padding,
            font=font,
        )
        style.map(
            name,
            background=[("disabled", disabled_bg), ("pressed", pressed), ("active", hover)],
            foreground=[("disabled", disabled_fg)],
            bordercolor=[
                ("disabled", disabled_bg), ("pressed", pressed),
                ("active", hover), ("!disabled", border),
            ],
            lightcolor=[
                ("disabled", disabled_bg), ("pressed", pressed),
                ("active", hover), ("!disabled", bg),
            ],
            darkcolor=[
                ("disabled", disabled_bg), ("pressed", pressed),
                ("active", hover), ("!disabled", bg),
            ],
        )

    def _build_ui(self):
        self.root.title("AI Project Summary")
        # 小屏 / 高 DPI 下不要把窗口撑出屏幕；内容区仍可通过标签页与折叠分区收缩。
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        win_w = min(1100, max(760, screen_w - 80))
        win_h = min(820, max(520, screen_h - 140))
        self.root.minsize(min(920, win_w), min(580, win_h))
        pos_x = max(0, (screen_w - win_w) // 2)
        pos_y = max(0, (screen_h - win_h) // 2 - 24)
        self.root.geometry("{}x{}+{}+{}".format(win_w, win_h, pos_x, pos_y))

        outer = tk.Frame(self.root, bg=BG)
        outer.pack(fill="both", expand=True, padx=12, pady=(10, 10))
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(3, weight=1)  # 唯一伸缩行 = 文件结构预览/排除/日志

        # 动线顺序：项目 → 扫描设置 → 高级选项 → 预览/排除/日志 → 操作栏
        self._build_project_card(outer)
        self._build_scan_section(outer)
        self._build_options_section(outer)
        self._build_tabs(outer)
        self._build_action_bar(outer)

    def _build_project_card(self, outer):
        ui = self.font_ui
        card = tk.Frame(outer, bg=CARD, highlightthickness=1, highlightbackground=BORDER, bd=0)
        card.grid(row=0, column=0, sticky="ew")

        body = tk.Frame(card, bg=CARD)
        # 纵向留白从 12 收到 8：这块是常驻区，每多一行都要为所有分辨率买账
        body.pack(fill="x", padx=12, pady=8)
        body.columnconfigure(1, weight=1)

        self.var_directory = tk.StringVar()
        self.var_output = tk.StringVar(value="summary.txt")
        self.var_extensions = tk.StringVar()
        self.var_exclude = tk.StringVar()
        self.var_templates = tk.StringVar()

        tk.Label(body, text="项目目录", bg=CARD, fg=TEXT, font=(ui, 9, "bold")).grid(
            row=0, column=0, sticky="w", pady=2
        )
        self.dir_combo = ttk.Combobox(
            body, textvariable=self.var_directory, values=self._recent_directories
        )
        self.dir_combo.grid(row=0, column=1, sticky="ew", padx=(10, 8), pady=2)
        _ToolTip(self.dir_combo, "支持历史下拉，选中即填入；此处只填单个项目目录", font_ui=ui)
        self.dir_combo.bind(
            "<<ComboboxSelected>>", self._on_recent_directory_selected
        )
        self.dir_combo.bind("<Return>", self._on_recent_directory_selected)
        ttk.Button(
            body, text="浏览…", style="Soft.TButton", width=8, command=self._browse_directory
        ).grid(row=0, column=2, sticky="e", padx=(0, 6), pady=2)
        self.btn_effective_config = ttk.Button(
            body, text="配置…", style="Soft.TButton", width=9, command=self._show_effective_config
        )
        self.btn_effective_config.grid(row=0, column=3, sticky="e", pady=2)
        self._config_btn_tip = _ToolTip(
            self.btn_effective_config, "查看最终生效配置及来源", font_ui=ui
        )

        tk.Label(body, text="输出文件", bg=CARD, fg=TEXT, font=(ui, 9, "bold")).grid(
            row=1, column=0, sticky="w", pady=2
        )
        self.entry_output = ttk.Entry(body, textvariable=self.var_output)
        self.entry_output.grid(row=1, column=1, sticky="ew", padx=(10, 8), pady=2)
        _ToolTip(self.entry_output, "输出为相对路径时按项目目录解析", font_ui=ui)
        self.btn_output_browse = ttk.Button(
            body, text="另存…", style="Soft.TButton", width=8, command=self._browse_output
        )
        self.btn_output_browse.grid(row=1, column=2, sticky="e", padx=(0, 6), pady=2)

        # ✨ 智能配置按钮（主选项=本地自适应推荐，其余=极简场景预设 + 撤销）
        self.btn_smart = ttk.Menubutton(body, text="智能 ▾", style="Soft.TMenubutton", width=9)
        self.smart_menu = tk.Menu(self.btn_smart, tearoff=False)
        self.smart_menu.add_command(
            label="自适应体检并推荐…", command=self._run_smart_analyze
        )
        self.smart_menu.add_separator()
        self.smart_menu.add_command(
            label="贴给网页 AI（均衡 · 80k 预算）",
            command=lambda: self._apply_smart_preset("web_ai"),
        )
        self.smart_menu.add_command(
            label="Code Review（仅看 Git 改动）",
            command=lambda: self._apply_smart_preset("review"),
        )
        self.smart_menu.add_command(
            label="架构总览（超大仓库）",
            command=lambda: self._apply_smart_preset("arch"),
        )
        self.smart_menu.add_command(
            label="完整源码（小项目）",
            command=lambda: self._apply_smart_preset("full"),
        )
        self.smart_menu.add_separator()
        self.smart_menu.add_command(
            label="撤销上次智能配置",
            state="disabled",
            command=self._undo_smart_config,
        )
        self._smart_undo_index = self.smart_menu.index("end")
        self.smart_menu.add_command(
            label="恢复默认参数",
            command=lambda: self._apply_smart_preset("reset"),
        )
        self.btn_smart["menu"] = self.smart_menu
        self.btn_smart.grid(row=1, column=3, sticky="e", pady=2)
        _ToolTip(
            self.btn_smart,
            "纯本地体检：自动检测技术栈/锁文件/噪音目录/Git 改动并推荐配置，支持撤销",
            font_ui=ui,
        )

    def _build_scan_section(self, outer):
        ui = self.font_ui
        self.scan_section = CollapsibleSection(
            outer, "扫描设置", "默认", expanded=False, font_ui=ui,
            on_toggle=self._on_section_toggled,
        )
        self.scan_section.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        scan = self.scan_section.body
        scan.columnconfigure(1, weight=1)

        tk.Label(scan, text="扩展名", bg=CARD, fg=TEXT, font=(ui, 9)).grid(
            row=0, column=0, sticky="w", pady=3
        )
        e_ext = ttk.Entry(scan, textvariable=self.var_extensions)
        e_ext.grid(row=0, column=1, columnspan=2, sticky="ew", padx=(10, 0), pady=3)
        _ToolTip(e_ext, "要收录的文本扩展名，逗号分隔（不区分大小写）", font_ui=ui)

        tk.Label(scan, text="排除项", bg=CARD, fg=TEXT, font=(ui, 9)).grid(
            row=1, column=0, sticky="w", pady=3
        )
        e_exc = ttk.Entry(scan, textvariable=self.var_exclude)
        e_exc.grid(row=1, column=1, sticky="ew", padx=(10, 8), pady=3)
        _ToolTip(
            e_exc,
            "目录（dist/ 或根锚定 /dist/）、相对路径、文件名或 *.通配符，逗号分隔",
            font_ui=ui,
        )
        exc_btns = tk.Frame(scan, bg=CARD)
        exc_btns.grid(row=1, column=2, sticky="e", pady=3)
        self.btn_exclude_pick = ttk.Button(
            exc_btns, text="选目录", style="Soft.TButton", width=8,
            command=self._open_exclude_dirs_tab,
        )
        self.btn_exclude_pick.pack(side="left", padx=(0, 6))
        self.btn_exclude_preset = ttk.Menubutton(
            exc_btns, text="预设 ▾", style="Soft.TMenubutton", width=8
        )
        preset_menu = tk.Menu(self.btn_exclude_preset, tearoff=False)
        preset_menu.add_command(
            label="AI Agent 全局配置目录（扫描主目录时用）",
            command=self._apply_agent_exclude_preset,
        )
        self.btn_exclude_preset["menu"] = preset_menu
        self.btn_exclude_preset.pack(side="left")

        tk.Label(scan, text="模板目录", bg=CARD, fg=TEXT, font=(ui, 9)).grid(
            row=2, column=0, sticky="w", pady=3
        )
        e_tpl = ttk.Entry(scan, textvariable=self.var_templates)
        e_tpl.grid(row=2, column=1, columnspan=2, sticky="ew", padx=(10, 0), pady=3)
        _ToolTip(
            e_tpl,
            "内容高度重复的目录：每组仅保留排序后的第 1 个文件正文，其余标 [TEMPLATE-SKIP]",
            font_ui=ui,
        )

    def _build_options_section(self, outer):
        ui = self.font_ui
        self.options_section = CollapsibleSection(
            outer, "高级选项", "默认", expanded=False, font_ui=ui,
            on_toggle=self._on_section_toggled,
        )
        self.options_section.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        options = self.options_section.body

        self.var_simplify = tk.StringVar(value="none")
        self.var_threshold = tk.StringVar()
        self.var_max_read = tk.StringVar()
        self.var_max_sim = tk.StringVar()
        self.var_format = tk.StringVar(value="markdown")
        self.var_token_budget = tk.StringVar(value="0")
        self.var_token_encoding = tk.StringVar(value="cl100k_base")
        self.var_split_size = tk.StringVar(value="")
        self.var_content_rules = tk.StringVar(value="")
        self.var_max_files = tk.StringVar(value="0")
        self.var_max_total_size = tk.StringVar(value="")
        self.var_max_depth = tk.StringVar(value="12")

        def compact_field(parent, title, factory, tip="", expand=False):
            wrap = tk.Frame(parent, bg=CARD)
            wrap.pack(
                side="left",
                fill="x" if expand else "none",
                expand=expand,
                padx=(0, 10) if not expand else (0, 0),
            )
            lbl = tk.Label(wrap, text=title, bg=CARD, fg=MUTED, font=(ui, 9))
            lbl.pack(anchor="w")
            widget = factory(wrap)
            widget.pack(fill="x" if expand else "none", anchor="w", pady=(2, 0))
            if tip:
                _ToolTip(lbl, tip, font_ui=ui)
                _ToolTip(widget, tip, font_ui=ui)
            return widget

        row1 = tk.Frame(options, bg=CARD)
        row1.pack(fill="x")
        compact_field(
            row1, "输出格式",
            lambda p: ttk.Combobox(
                p, textvariable=self.var_format,
                values=("markdown", "xml", "json"), state="readonly", width=10,
            ),
            "markdown 适合粘贴给网页 AI；xml/json 适合脚本处理",
        )
        compact_field(
            row1, "精简",
            lambda p: ttk.Combobox(
                p, textvariable=self.var_simplify,
                values=("none", "comments", "bulky", "skeleton", "all"),
                state="readonly", width=10,
            ),
            "comments 去注释 / bulky 压长数据 / skeleton 仅骨架 / all 合并(comments+bulky)",
        )
        compact_field(
            row1, "相似度",
            lambda p: ttk.Entry(p, textvariable=self.var_threshold, width=7),
            "0 到 1 之间（不含 0），默认 0.90",
        )
        compact_field(
            row1, "Token 预算",
            lambda p: ttk.Entry(p, textvariable=self.var_token_budget, width=9),
            "0=不限；超限仍生成输出并弹出提醒",
        )
        compact_field(
            row1, "编码",
            lambda p: ttk.Combobox(
                p, textvariable=self.var_token_encoding,
                values=("cl100k_base", "o200k_base", "p50k_base"),
                state="readonly", width=12,
            ),
            "未安装 tiktoken 时自动使用启发式估算",
        )
        compact_field(
            row1, "分卷",
            lambda p: ttk.Entry(p, textvariable=self.var_split_size, width=9),
            "如 500kb / 2mb；留空不拆分（仅 markdown 写文件模式）",
        )

        row2 = tk.Frame(options, bg=CARD)
        row2.pack(fill="x", pady=(7, 0))
        compact_field(
            row2, "最多文件",
            lambda p: ttk.Entry(p, textvariable=self.var_max_files, width=7),
            "写入正文的文件数上限；0=不限",
        )
        compact_field(
            row2, "层级",
            lambda p: ttk.Entry(p, textvariable=self.var_max_depth, width=5),
            "相对路径最大深度（根文件为 1）；0=不限",
        )
        compact_field(
            row2, "总大小",
            lambda p: ttk.Entry(p, textvariable=self.var_max_total_size, width=9),
            "如 8mb / 20mb；留空或 0=不限",
        )
        compact_field(
            row2, "单文件(B)",
            lambda p: ttk.Entry(p, textvariable=self.var_max_read, width=9),
            "单个文件最大读取字节数；0=不限",
        )
        compact_field(
            row2, "相似度(B)",
            lambda p: ttk.Entry(p, textvariable=self.var_max_sim, width=9),
            "参与两两相似度比对的最大单文件字节数",
        )
        row3 = tk.Frame(options, bg=CARD)
        row3.pack(fill="x", pady=(7, 0))
        compact_field(
            row3, "内容规则（pattern=level 逗号分隔，首条命中生效）",
            lambda p: ttk.Entry(p, textvariable=self.var_content_rules),
            "level: full/comments/bulky/skeleton/all/placeholder/exclude",
            expand=True,
        )

        tk.Frame(options, bg=SEPARATOR, height=1).pack(fill="x", pady=(10, 8))

        self.var_metadata = tk.BooleanVar(value=False)
        self.var_no_gitignore = tk.BooleanVar(value=False)
        self.var_no_ai_summaryignore = tk.BooleanVar(value=False)
        self.var_no_clipboard = tk.BooleanVar(value=True)
        self.var_clipboard_only = tk.BooleanVar(value=False)
        self.var_verbose = tk.BooleanVar(value=False)
        self.var_secret_scan = tk.BooleanVar(value=True)
        self.var_secret_action = tk.StringVar(value="redact")
        self.var_line_numbers = tk.BooleanVar(value=False)
        self.var_changed_only = tk.BooleanVar(value=False)
        self.var_changed_base = tk.StringVar(value="HEAD")
        self.var_include_diff = tk.BooleanVar(value=False)
        self.var_include_log = tk.StringVar(value="0")

        checks = tk.Frame(options, bg=CARD)
        checks.pack(fill="x")
        checks_r1 = tk.Frame(checks, bg=CARD)
        checks_r1.pack(fill="x", pady=(0, 2))
        ttk.Checkbutton(checks_r1, text="元数据(大小/时间/编码)", variable=self.var_metadata).pack(
            side="left", padx=(0, 14)
        )
        ttk.Checkbutton(checks_r1, text="忽略 .gitignore", variable=self.var_no_gitignore).pack(
            side="left", padx=(0, 14)
        )
        ttk.Checkbutton(checks_r1, text="忽略 .ai-summaryignore", variable=self.var_no_ai_summaryignore).pack(
            side="left", padx=(0, 14)
        )
        self.chk_no_clipboard = ttk.Checkbutton(checks_r1, text="不写剪贴板", variable=self.var_no_clipboard)
        self.chk_no_clipboard.pack(side="left", padx=(0, 14))
        self.chk_clipboard_only = ttk.Checkbutton(
            checks_r1, text="仅复制到剪贴板", variable=self.var_clipboard_only,
            command=self._on_clipboard_only_toggle,
        )
        self.chk_clipboard_only.pack(side="left")

        checks_r2 = tk.Frame(checks, bg=CARD)
        checks_r2.pack(fill="x", pady=(2, 2))
        ttk.Checkbutton(checks_r2, text="详细日志", variable=self.var_verbose).pack(
            side="left", padx=(0, 14)
        )
        ttk.Checkbutton(
            checks_r2, text="敏感信息扫描", variable=self.var_secret_scan,
            command=self._on_secret_scan_toggle,
        ).pack(side="left", padx=(0, 10))
        secret_wrap = tk.Frame(checks_r2, bg=CARD)
        secret_wrap.pack(side="left", padx=(0, 14))
        tk.Label(secret_wrap, text="动作", bg=CARD, fg=MUTED, font=(ui, 9)).pack(
            side="left", padx=(0, 4)
        )
        self.cb_secret_action = ttk.Combobox(
            secret_wrap, textvariable=self.var_secret_action,
            values=("redact", "warn", "exclude"), state="readonly", width=8,
        )
        self.cb_secret_action.pack(side="left")
        ttk.Checkbutton(checks_r2, text="正文加行号", variable=self.var_line_numbers).pack(
            side="left", padx=(0, 14)
        )

        git_row = tk.Frame(checks, bg=CARD)
        git_row.pack(fill="x", pady=(3, 0))
        self.chk_changed_only = ttk.Checkbutton(
            git_row, text="仅变更文件（Git）", variable=self.var_changed_only,
            command=self._on_git_ref_toggle,
        )
        self.chk_changed_only.pack(side="left", padx=(0, 12))
        self.chk_include_diff = ttk.Checkbutton(
            git_row, text="包含 git diff", variable=self.var_include_diff,
            command=self._on_git_ref_toggle,
        )
        self.chk_include_diff.pack(side="left", padx=(0, 12))
        tk.Label(git_row, text="基准 ref", bg=CARD, fg=MUTED, font=(ui, 9)).pack(side="left")
        self.entry_changed_base = ttk.Entry(git_row, textvariable=self.var_changed_base, width=11)
        self.entry_changed_base.pack(side="left", padx=(4, 14))
        tk.Label(git_row, text="git log 条数", bg=CARD, fg=MUTED, font=(ui, 9)).pack(side="left")
        ttk.Entry(git_row, textvariable=self.var_include_log, width=5).pack(
            side="left", padx=(4, 0)
        )

        tk.Frame(options, bg=SEPARATOR, height=1).pack(fill="x", pady=(8, 6))
        tk.Label(
            options, text="任务说明（可选 · 写入 Task Instructions）",
            bg=CARD, fg=MUTED, font=(ui, 9), anchor="w",
        ).pack(fill="x")
        self.txt_instructions = tk.Text(
            options,
            height=3,
            wrap="word",
            font=(ui, 9),
            bg=INPUT_BG,
            fg=TEXT,
            insertbackground=TEXT,
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=BORDER,
            highlightcolor=ACCENT,
            padx=8,
            pady=5,
        )
        self.txt_instructions.pack(fill="x", pady=(3, 0))

    def _build_action_bar(self, outer):
        ui = self.font_ui
        actions = tk.Frame(outer, bg=BG)
        actions.grid(row=4, column=0, sticky="ew", pady=(10, 0))

        left = tk.Frame(actions, bg=BG)
        left.pack(side="left")
        self.btn_run = ttk.Button(
            left, text="▶  开始生成", style="Primary.TButton", command=self._start
        )
        self.btn_run.pack(side="left", padx=(0, 8))
        self.btn_open = ttk.Button(
            left, text="打开 summary", style="Soft.TButton", command=self._open_output, state="disabled"
        )
        self.btn_open.pack(side="left", padx=(0, 8))
        self.btn_folder = ttk.Button(
            left, text="打开目录", style="Soft.TButton", command=self._open_folder, state="disabled"
        )
        self.btn_folder.pack(side="left")

        right = tk.Frame(actions, bg=BG)
        right.pack(side="right")
        self.status = tk.StringVar(value="就绪")
        self.status_label = tk.Label(
            right, textvariable=self.status, bg=BG, fg=MUTED, font=(ui, 9, "bold")
        )
        self.status_label.pack(side="right", padx=(10, 0))
        # 空闲时用确定模式显示空进度条，避免 indeterminate 在 clam 主题下残留蓝色滑块
        self.progress = ttk.Progressbar(
            right,
            mode="determinate",
            maximum=100,
            value=0,
            length=140,
            style="App.Horizontal.TProgressbar",
        )
        self.progress.pack(side="right")

    def _progress_start(self):
        self.progress.stop()
        self.progress.configure(mode="indeterminate", value=0)
        self.progress.start(40)

    def _progress_stop(self):
        self.progress.stop()
        self.progress.configure(mode="determinate", value=0)


    def _set_status(self, text, color=None):
        # 不能写 color=MUTED：默认参数在类体执行时（模块导入期）就定型了，
        # （即使固定浅色，仍按名运行时取值，方便以后调色时默认参数同步）。
        self.status.set(text)
        self.status_label.configure(fg=MUTED if color is None else color)

    def _update_tab_titles(self):
        """动态更新标签页标题：预览计数、已排除目录数、运行中日志标记。"""
        if not hasattr(self, "tabs") or self.closed:
            return
        try:
            preview_title = "文件结构预览"
            if self._preview_scanning:
                preview_title = "文件结构预览 …"
            elif self._preview_data:
                included = len(self._preview_data.get("included") or [])
                visible = len(self._preview_data.get("all_visible") or [])
                preview_title = f"文件结构预览 ({included:,}/{visible:,})"
            self.tabs.tab(self.preview_tab, text=preview_title)

            exclude_title = "排除目录"
            if self._exclude_loaded:
                exclude_title = f"排除目录 ({len(self._exclude_selected):,})"
            self.tabs.tab(self.exclude_tab, text=exclude_title)

            log_title = "运行日志"
            if self.running:
                log_title = "运行日志 ●"
            self.tabs.tab(self.log_tab, text=log_title)
        except (tk.TclError, AttributeError):
            pass

    # ------------------------------------------------------------------
    # 标签页：文件结构预览 / 排除目录 / 运行日志
    # ------------------------------------------------------------------
    def _build_tabs(self, outer):
        self.tabs = ttk.Notebook(outer)
        # 主区：文件结构预览紧跟扫描概览，并持有唯一的伸缩权重（见 rowconfigure）
        self.tabs.grid(row=3, column=0, sticky="nsew", pady=(8, 0))
        self.preview_tab = tk.Frame(self.tabs, bg=CARD)
        self.exclude_tab = tk.Frame(self.tabs, bg=CARD)
        self.log_tab = tk.Frame(self.tabs, bg=CARD)
        self.tabs.add(self.preview_tab, text="文件结构预览")
        self.tabs.add(self.exclude_tab, text="排除目录")
        self.tabs.add(self.log_tab, text="运行日志")
        self._build_preview_tab()
        self._build_exclude_tab()
        self._build_log_tab()
        self._update_tab_titles()

    def _build_exclude_tab(self):
        ui = self.font_ui
        tab = self.exclude_tab
        toolbar = tk.Frame(tab, bg=CARD)
        toolbar.pack(fill="x", padx=12, pady=(10, 8))
        toolbar.columnconfigure(1, weight=1)

        self.btn_exclude_refresh = ttk.Button(
            toolbar,
            text="↻  刷新目录",
            style="Soft.TButton",
            command=self._refresh_exclude_tree,
        )
        self.btn_exclude_refresh.grid(row=0, column=0, sticky="w")

        self.exclude_summary = tk.StringVar(
            value="选择项目目录后点击「刷新目录」查看目录列表。"
        )
        self.exclude_summary_label = tk.Label(
            toolbar,
            textvariable=self.exclude_summary,
            bg=CARD,
            fg=MUTED,
            font=(ui, 9),
            anchor="w",
            justify="left",
        )
        self.exclude_summary_label.grid(row=0, column=1, sticky="w", padx=(12, 8))

        def _update_exclude_summary_wrap(_event=None):
            try:
                avail = (
                    toolbar.winfo_width()
                    - self.btn_exclude_refresh.winfo_reqwidth()
                    - controls.winfo_reqwidth()
                    - 36
                )
                self.exclude_summary_label.configure(wraplength=max(120, avail))
            except tk.TclError:
                pass

        toolbar.bind("<Configure>", _update_exclude_summary_wrap, add="+")

        controls = tk.Frame(toolbar, bg=CARD)
        controls.grid(row=0, column=2, sticky="e")
        tk.Label(
            controls, text="筛选", bg=CARD, fg=MUTED, font=(ui, 8)
        ).pack(side="left", padx=(0, 4))
        self.exclude_filter_var = tk.StringVar()
        ttk.Entry(controls, textvariable=self.exclude_filter_var, width=16).pack(
            side="left", padx=(0, 8)
        )
        self.btn_exclude_expand_all = ttk.Button(
            controls, text="全部展开", style="Tool.TButton", command=self._expand_exclude_all
        )
        self.btn_exclude_expand_all.pack(side="left", padx=(0, 4))
        self.btn_exclude_collapse_all = ttk.Button(
            controls, text="折叠全部", style="Tool.TButton", command=self._collapse_exclude_all
        )
        self.btn_exclude_collapse_all.pack(side="left", padx=(0, 4))
        self.btn_exclude_clear = ttk.Button(
            controls, text="全不选", style="Tool.TButton", command=self._clear_exclude_selection
        )
        self.btn_exclude_clear.pack(side="left")

        # 提示文字先于目录树固定在底部，窗口较矮时也不会被 Treeview 挤出可视区域
        self.exclude_hint_label = tk.Label(
            tab,
            text=EXCLUDE_TAB_HINT,
            bg=CARD,
            fg=MUTED,
            font=(ui, 8),
            anchor="w",
            justify="left",
        )
        self.exclude_hint_label.pack(side="bottom", fill="x", padx=14, pady=(0, 10))
        bind_wrap(self.exclude_hint_label, tab, pad=28)

        wrap = tk.Frame(tab, bg=CARD)
        wrap.pack(side="top", fill="both", expand=True, padx=12, pady=(0, 6))
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)

        self.exclude_tree = ttk.Treeview(
            wrap,
            columns=("files", "subdirs", "state"),
            show="tree headings",
            selectmode="browse",
            style="App.Treeview",
        )
        self.exclude_tree.heading("#0", text="目录（点击勾选排除）", anchor="w")
        self.exclude_tree.heading("files", text="文件数", anchor="e")
        self.exclude_tree.heading("subdirs", text="子目录", anchor="e")
        # 「排除状态」只表示目录有没有命中目录排除规则（已排除 / 随上级排除 / 部分排除 / 未排除），
        # 不代表其内文件是否纳入正文（由扩展名、大小与护栏决定）。
        self.exclude_tree.heading("state", text="排除状态", anchor="w")
        self.exclude_tree.column("#0", width=500, minwidth=200, stretch=True)
        self.exclude_tree.column("files", width=90, minwidth=70, stretch=False, anchor="e")
        self.exclude_tree.column("subdirs", width=90, minwidth=70, stretch=False, anchor="e")
        self.exclude_tree.column("state", width=130, minwidth=100, stretch=False, anchor="w")
        self.exclude_tree.grid(row=0, column=0, sticky="nsew")

        yscroll = ttk.Scrollbar(
            wrap,
            orient="vertical",
            command=self.exclude_tree.yview,
            style="App.Vertical.TScrollbar",
        )
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll = ttk.Scrollbar(
            wrap,
            orient="horizontal",
            command=self.exclude_tree.xview,
            style="App.Horizontal.TScrollbar",
        )
        xscroll.grid(row=1, column=0, sticky="ew")
        self.exclude_tree.configure(
            yscrollcommand=yscroll.set, xscrollcommand=xscroll.set
        )

        self.exclude_tree.tag_configure("folder", foreground=TEXT, font=(ui, 9, "bold"))
        self.exclude_tree.tag_configure("excluded", foreground=ACCENT)
        self.exclude_tree.tag_configure("blocked", foreground=MUTED)
        self.exclude_tree.tag_configure("partial", foreground=WARN)
        self.exclude_tree.tag_configure("normal", foreground=TEXT)
        self.exclude_tree.tag_configure("placeholder", foreground=MUTED)
        self.exclude_tree.bind("<Button-1>", self._on_exclude_tree_click)
        self.exclude_tree.bind("<space>", self._on_exclude_tree_space)
        self.exclude_tree.bind("<<TreeviewOpen>>", self._on_exclude_tree_open)

        self._set_exclude_placeholder("选择项目目录后点击「刷新目录」查看目录。")

    def _build_preview_tab(self):
        ui = self.font_ui
        tab = self.preview_tab
        toolbar = tk.Frame(tab, bg=CARD)
        toolbar.pack(fill="x", padx=12, pady=(10, 8))
        toolbar.columnconfigure(1, weight=1)

        self.btn_preview_refresh = ttk.Button(
            toolbar, text="↻  刷新预览", style="Soft.TButton", command=self._on_preview_refresh_clicked
        )
        self.btn_preview_refresh.grid(row=0, column=0, sticky="w")

        self.preview_summary = tk.StringVar(value="选择项目目录后，点击「刷新预览」查看文件结构。")
        self.preview_summary_label = tk.Label(
            toolbar,
            textvariable=self.preview_summary,
            bg=CARD,
            fg=MUTED,
            font=(ui, 9),
            anchor="w",
            justify="left",
        )
        self.preview_summary_label.grid(row=0, column=1, sticky="w", padx=(12, 8))

        def _update_preview_summary_wrap(_event=None):
            try:
                avail = (
                    toolbar.winfo_width()
                    - self.btn_preview_refresh.winfo_reqwidth()
                    - controls.winfo_reqwidth()
                    - 36
                )
                self.preview_summary_label.configure(wraplength=max(120, avail))
            except tk.TclError:
                pass

        toolbar.bind("<Configure>", _update_preview_summary_wrap, add="+")

        controls = tk.Frame(toolbar, bg=CARD)
        controls.grid(row=0, column=2, sticky="e")
        self.var_preview_only_included = tk.BooleanVar(value=False)
        self.chk_preview_only = ttk.Checkbutton(
            controls,
            text="仅看纳入",
            variable=self.var_preview_only_included,
            command=self._on_preview_filter_toggle,
        )
        self.chk_preview_only.pack(side="left", padx=(0, 10))
        self.btn_preview_popup = ttk.Button(
            controls,
            text="⤢  放大/选择",
            style="Tool.TButton",
            command=self._open_preview_popup,
        )
        self.btn_preview_popup.pack(side="left", padx=(0, 4))
        self.btn_preview_depth1 = ttk.Button(
            controls, text="1层", style="Tool.TButton",
            command=lambda: self._expand_to_depth(1),
        )
        self.btn_preview_depth1.pack(side="left", padx=(0, 4))
        self.btn_preview_depth2 = ttk.Button(
            controls, text="2层", style="Tool.TButton",
            command=lambda: self._expand_to_depth(2),
        )
        self.btn_preview_depth2.pack(side="left", padx=(0, 4))
        self.btn_preview_expand_all = ttk.Button(
            controls, text="全展", style="Tool.TButton",
            command=lambda: self._expand_to_depth(9999),
        )
        self.btn_preview_expand_all.pack(side="left", padx=(0, 4))
        self.btn_preview_collapse_all = ttk.Button(
            controls, text="全折", style="Tool.TButton",
            command=lambda: self._expand_to_depth(0),
        )
        self.btn_preview_collapse_all.pack(side="left")
        self._preview_controls = [
            self.chk_preview_only,
            self.btn_preview_popup,
            self.btn_preview_depth1,
            self.btn_preview_depth2,
            self.btn_preview_expand_all,
            self.btn_preview_collapse_all,
        ]

        wrap = tk.Frame(tab, bg=CARD)
        wrap.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)

        self.preview_tree = ttk.Treeview(
            wrap,
            columns=("status",),
            show="tree headings",
            selectmode="browse",
            style="App.Treeview",
        )
        self.preview_tree.heading("#0", text="文件结构", anchor="w")
        self.preview_tree.heading("status", text="状态", anchor="w")
        self.preview_tree.column("#0", width=680, minwidth=260, stretch=True)
        self.preview_tree.column("status", width=200, minwidth=130, stretch=False, anchor="w")
        self.preview_tree.grid(row=0, column=0, sticky="nsew")

        yscroll = ttk.Scrollbar(
            wrap, orient="vertical", command=self.preview_tree.yview, style="App.Vertical.TScrollbar"
        )
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll = ttk.Scrollbar(
            wrap, orient="horizontal", command=self.preview_tree.xview, style="App.Horizontal.TScrollbar"
        )
        xscroll.grid(row=1, column=0, sticky="ew")
        self.preview_tree.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)

        self.preview_tree.tag_configure("folder", foreground=TEXT, font=(ui, 9, "bold"))
        self.preview_tree.tag_configure("included", foreground=SUCCESS)
        self.preview_tree.tag_configure("skipped", foreground=WARN)
        self.preview_tree.tag_configure("other", foreground=MUTED)
        self.preview_tree.tag_configure("placeholder", foreground=MUTED)
        self.preview_tree.tag_configure("row_alt", background=ROW_ALT)
        self.preview_tree.bind("<Button-1>", self._on_preview_tree_click)
        self.preview_tree.bind("<<TreeviewOpen>>", self._on_preview_tree_open)
        self.preview_tree.bind("<Double-1>", self._on_preview_double_click)

        self._set_preview_placeholder("选择项目目录后，点击「刷新预览」查看文件结构。")
        self._set_preview_controls_enabled(False)

    def _build_log_tab(self):
        tab = self.log_tab
        bar = tk.Frame(tab, bg=CARD)
        bar.pack(fill="x", padx=12, pady=(10, 6))
        tk.Label(
            bar,
            text="任务输出（自动去除颜色控制符）",
            bg=CARD,
            fg=MUTED,
            font=(self.font_ui, 8),
        ).pack(side="left")
        ttk.Button(
            bar, text="复制日志", style="Tool.TButton", command=self._copy_log
        ).pack(side="right", padx=(0, 6))
        ttk.Button(
            bar, text="清空日志", style="Tool.TButton", command=self._clear_log
        ).pack(side="right")

        wrap = tk.Frame(tab, bg=CARD)
        wrap.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)

        self.log = tk.Text(
            wrap,
            wrap="none",
            height=14,
            state="disabled",
            font=(self.font_mono, 9),
            background=LOG_BG,
            foreground=LOG_FG,
            insertbackground=LOG_FG,
            selectbackground=LOG_SELECT_BG,
            selectforeground=LOG_SELECT_FG,
            relief="flat",
            bd=0,
            highlightthickness=0,
            padx=12,
            pady=10,
        )
        self.log.grid(row=0, column=0, sticky="nsew")
        yscroll = ttk.Scrollbar(
            wrap, orient="vertical", command=self.log.yview, style="Log.Vertical.TScrollbar"
        )
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll = ttk.Scrollbar(
            wrap, orient="horizontal", command=self.log.xview, style="Log.Horizontal.TScrollbar"
        )
        xscroll.grid(row=1, column=0, sticky="ew")
        self.log.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)

        self.log.tag_configure("error", foreground=LOG_ERROR)
        self.log.tag_configure("warn", foreground=LOG_WARN)
        self.log.tag_configure("ok", foreground=LOG_OK)

    # ------------------------------------------------------------------
    # 文件结构预览（复用核心扫描逻辑）
    # ------------------------------------------------------------------
    def _set_preview_controls_enabled(self, enabled):
        state = "normal" if enabled else "disabled"
        for widget in getattr(self, "_preview_controls", []):
            try:
                widget.configure(state=state)
            except tk.TclError:
                pass

    def _set_preview_placeholder(self, text):
        tree = self.preview_tree
        tree.delete(*tree.get_children(""))
        self._preview_tree_nodes = {}
        self._preview_loaded_dirs = set()
        tree.insert("", "end", iid="placeholder", text=text, values=("",), tags=("placeholder",))

    def _bind_preview_staleness(self):
        for var in (
            self.var_directory,
            self.var_extensions,
            self.var_exclude,
            self.var_templates,
            self.var_output,
            self.var_no_gitignore,
            self.var_no_ai_summaryignore,
            self.var_content_rules,
            self.var_format,
            self.var_token_budget,
            self.var_token_encoding,
            self.var_split_size,
            self.var_max_files,
            self.var_max_total_size,
            self.var_max_depth,
            self.var_secret_action,
            self.var_secret_scan,
            self.var_line_numbers,
            self.var_changed_only,
            self.var_changed_base,
            self.var_include_diff,
            self.var_include_log,
            self.var_metadata,
            self.var_simplify,
            self.var_threshold,
            self.var_max_read,
            self.var_max_sim,
            self.var_no_clipboard,
            self.var_clipboard_only,
        ):
            var.trace_add("write", self._on_preview_input_changed)

    def _bind_exclude_tab(self):
        self.var_directory.trace_add("write", self._on_exclude_directory_changed)
        self.var_exclude.trace_add("write", self._on_exclude_text_changed)
        self.exclude_filter_var.trace_add("write", self._on_exclude_filter_changed)
        self.tabs.bind("<<NotebookTabChanged>>", self._on_tab_changed)

    def _on_preview_input_changed(self, *_):
        if self.closed:
            return
        if self._preview_scanning:
            self._preview_stale_during_scan = True
            return
        if self._preview_data is not None:
            self.preview_summary.set("设置已变更，点击「刷新预览」重新扫描")
            self.preview_summary_label.configure(fg=WARN)

    def _auto_initial_preview(self, expected_dir):
        if self.closed:
            return
        if self.var_directory.get().strip() != expected_dir:
            return
        if self._preview_data is None and not self._preview_scanning and os.path.isdir(expected_dir):
            self._refresh_preview(select_tab=False)

    # ------------------------------------------------------------------
    # 最终生效配置（与真实生成共用 core.resolve_effective_args / parse_args）
    # ------------------------------------------------------------------
    @staticmethod
    def _format_config_value(value):
        if isinstance(value, str):
            return value
        try:
            return json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            return repr(value)

    def _bind_config_hint(self):
        tracked = (
            self.var_directory,
            self.var_output,
            self.var_extensions,
            self.var_exclude,
            self.var_templates,
            self.var_simplify,
            self.var_threshold,
            self.var_max_read,
            self.var_max_sim,
            self.var_format,
            self.var_token_budget,
            self.var_token_encoding,
            self.var_split_size,
            self.var_content_rules,
            self.var_max_files,
            self.var_max_total_size,
            self.var_max_depth,
            self.var_secret_action,
            self.var_changed_base,
            self.var_include_log,
            self.var_metadata,
            self.var_no_gitignore,
            self.var_no_ai_summaryignore,
            self.var_no_clipboard,
            self.var_clipboard_only,
            self.var_verbose,
            self.var_secret_scan,
            self.var_line_numbers,
            self.var_changed_only,
            self.var_include_diff,
        )
        for var in tracked:
            var.trace_add("write", lambda *_args: self._schedule_config_hint_refresh())

    def _schedule_config_hint_refresh(self):
        if self.closed:
            return
        if self._config_hint_after_id is not None:
            try:
                self.root.after_cancel(self._config_hint_after_id)
            except tk.TclError:
                pass
            self._config_hint_after_id = None
        try:
            self._config_hint_after_id = self.root.after(
                280, self._run_config_hint_refresh
            )
        except tk.TclError:
            self._config_hint_after_id = None

    def _run_config_hint_refresh(self):
        self._config_hint_after_id = None
        if self.closed:
            return
        self._refresh_config_hint()

    def _effective_state(self, argv_bundle=None):
        """
        与真实生成完全相同的配置解析：界面参数 argv → core.resolve_effective_args()
        （自动发现并合并项目 .ai-summary.json、CLI 覆盖配置、规范化校验）。
        返回最终 args、根目录、输出路径、生效配置快照与配置提示信息。
        """
        if argv_bundle is None:
            argv_bundle = self._collect_argv()
        argv, output, clipboard_only = argv_bundle
        args, root_dir, notices = self.core.resolve_effective_args(argv)
        snapshot = self.core.build_effective_config(args)
        if "directory" in snapshot:
            snapshot["directory"]["value"] = root_dir
        effective_output = None
        if args.output != "-":
            out_abs = os.path.expanduser(args.output)
            if not os.path.isabs(out_abs):
                out_abs = os.path.join(root_dir, out_abs)
            effective_output = os.path.abspath(out_abs)
            if "output" in snapshot:
                snapshot["output"]["value"] = effective_output
        # 与 build_effective_config(args, plan) 保持一致地推导 git_base（不触发全量扫描）
        if "git_base" in snapshot:
            git_base = (
                getattr(args, "git_base", None)
                or getattr(args, "changed_only", None)
                or "HEAD"
            )
            git_item = snapshot["git_base"]
            git_item["value"] = git_base
            if git_item.get("source") == "default":
                if getattr(args, "changed_only", None):
                    git_source = snapshot.get("changed_only", {}).get(
                        "source", "derived"
                    )
                else:
                    git_source = "derived"
                if git_source == "default":
                    git_source = "derived"
                git_item["source"] = git_source
                git_item["source_label"] = self.core.CONFIG_SOURCE_LABELS.get(
                    git_source, git_source
                )
        stdout_mode = (
            args.output == "-"
            and not bool(getattr(args, "clipboard_only", clipboard_only))
        )
        state = {
            "argv": list(argv),
            "output": None if stdout_mode else (effective_output if effective_output else output),
            "stdout_mode": stdout_mode,
            "clipboard_only": bool(getattr(args, "clipboard_only", clipboard_only)),
            "args": args,
            "root_dir": root_dir,
            "notices": notices,
            "effective": snapshot,
            "config_hint": "",
            "config_hint_color": MUTED,
            "overridden_fields": [],
        }
        if state["clipboard_only"]:
            if "output" in snapshot:
                snapshot["output"]["value"] = "-（仅复制到剪贴板，不写文件）"
        elif stdout_mode:
            if "output" in snapshot:
                snapshot["output"]["value"] = "-（stdout；GUI 暂不支持）"
        text, color, overridden = self._describe_config_state(state)
        state["config_hint"] = text
        state["config_hint_color"] = color
        state["overridden_fields"] = overridden
        return state

    def _describe_config_state(self, state):
        args = state["args"]
        cfg_path = getattr(args, "project_config_path", None)
        if not cfg_path:
            return (
                "项目配置：未检测到 .ai-summary.json（当前使用界面参数与默认值）",
                MUTED,
                [],
            )
        try:
            cfg_display = os.path.relpath(cfg_path, state["root_dir"])
            if cfg_display.startswith(".."):
                cfg_display = cfg_path
        except ValueError:
            cfg_display = cfg_path
        overridden = [
            (key, item)
            for key, item in state["effective"].items()
            if item.get("source") in ("project_config", "config")
        ]
        if not overridden:
            return (
                f"已加载项目配置 {cfg_display}：界面参数已覆盖其全部配置项",
                MUTED,
                overridden,
            )

        def shorten(value):
            shown = self._format_config_value(value)
            return shown if len(shown) <= 32 else shown[:31] + "…"

        shown_fields = "、".join(
            f"{key}={shorten(item['value'])}" for key, item in overridden[:5]
        )
        if len(overridden) > 5:
            shown_fields += f" 等 {len(overridden)} 项"
        text = (
            f"已加载项目配置 {cfg_display}，以下字段由配置生效：{shown_fields}"
            "（点右侧查看最终配置）"
        )
        return text, WARN, overridden

    def _apply_config_hint(self, text, color):
        self._config_hint_text = text
        self._config_hint_color = color
        try:
            title = "AI Project Summary"
            btn_text = "配置…"
            if "配置解析失败" in text:
                title += " · 配置错误"
                btn_text = "配置 !"
            elif "已加载项目配置" in text:
                title += " · 项目配置" + (" ⚠" if color == WARN else "")
                btn_text = "配置*…" if color == WARN else "配置…"
            self.root.title(title)
            if hasattr(self, "btn_effective_config"):
                self.btn_effective_config.configure(text=btn_text)
        except tk.TclError:
            pass
        tip = getattr(self, "_config_btn_tip", None)
        if tip is not None:
            try:
                tip.text = text
            except Exception:
                pass

    def _update_config_hint(self, state):
        self._apply_config_hint(state["config_hint"], state["config_hint_color"])

    def _refresh_config_hint(self):
        if self.closed:
            return
        if not self.var_directory.get().strip():
            self._apply_config_hint("选择项目目录后可查看最终生效配置及来源", MUTED)
            self._update_section_summaries()
            return
        try:
            state = self._effective_state()
        except ValueError as exc:
            self._apply_config_hint("配置解析失败：" + str(exc), DANGER)
        else:
            self._update_config_hint(state)
        self._update_section_summaries()

    def _update_section_summaries(self):
        """折叠分区标题右侧的实时摘要（只显示当前设置，不参与参数解析）。"""
        if self.closed:
            return
        try:
            raw_ext = self.var_extensions.get().replace("\n", ",")
            ext_count = len([e for e in raw_ext.split(",") if e.strip()])
            exc_count = len(split_exclude_tokens(self.var_exclude.get()))
            tpl_count = len(split_exclude_tokens(self.var_templates.get()))
            self.scan_section.set_subtitle(
                f"{ext_count} 后缀 · {exc_count} 排除 · {tpl_count} 模板"
            )

            parts = [self.var_format.get().strip() or "markdown"]
            simplify = self.var_simplify.get().strip() or "none"
            if simplify != "none":
                parts.append(f"精简 {simplify}")
            budget = self.var_token_budget.get().strip()
            if budget and budget != "0":
                parts.append(f"预算 {budget}")
            if self.var_changed_only.get():
                parts.append("仅变更")
            if self.var_include_diff.get():
                parts.append("diff")
            log_count = self.var_include_log.get().strip()
            if log_count and log_count != "0":
                parts.append(f"log {log_count}")
            if not self.var_secret_scan.get():
                parts.append("敏感扫描关")
            rules = self.var_content_rules.get().strip()
            if rules:
                parts.append("内容规则")
            self.options_section.set_subtitle(" · ".join(parts))
        except (tk.TclError, AttributeError):
            pass

    # ------------------------------------------------------------------
    # 智能配置：纯本地分析 → 预览确认 → 应用 → 撤销
    # ------------------------------------------------------------------
    def _capture_smart_state(self):
        return {
            name: getattr(self, name).get()
            for name in SMART_SETTING_ATTRS
            if hasattr(self, name)
        }

    def _diff_smart_settings(self, settings):
        current = self._capture_smart_state()
        return {
            key: value
            for key, value in (settings or {}).items()
            if key in current and current[key] != value
        }

    def _update_smart_undo_state(self):
        menu = getattr(self, "smart_menu", None)
        index = getattr(self, "_smart_undo_index", None)
        if menu is None or index is None:
            return
        try:
            menu.entryconfigure(
                index,
                state="normal" if self._smart_undo_snapshot is not None else "disabled",
            )
        except tk.TclError:
            pass

    def _sync_after_smart_apply(self):
        self._sync_clipboard_controls()
        self._on_secret_scan_toggle()
        self._on_git_ref_toggle()
        self._update_folder_button_state()
        self._update_section_summaries()
        self._update_tab_titles()
        self._refresh_config_hint()

    def _apply_smart_settings(self, settings, label):
        settings = self._diff_smart_settings(settings)
        if not settings:
            self._set_status(f"智能配置：{label}（无需修改）", MUTED)
            return False
        self._smart_undo_snapshot = self._capture_smart_state()
        self._update_smart_undo_state()
        for name, value in settings.items():
            try:
                getattr(self, name).set(value)
            except (tk.TclError, AttributeError):
                pass
        self._sync_after_smart_apply()
        self._set_status(f"已应用：{label}", SUCCESS)
        return True

    def _undo_smart_config(self):
        snapshot = self._smart_undo_snapshot
        if not snapshot:
            return False
        self._smart_undo_snapshot = None
        self._update_smart_undo_state()
        for name, value in snapshot.items():
            try:
                getattr(self, name).set(value)
            except (tk.TclError, AttributeError):
                pass
        self._sync_after_smart_apply()
        self._set_status("已撤销上次智能配置", SUCCESS)
        return True

    def _apply_smart_preset(self, name):
        label_map = {
            "web_ai": "贴给网页 AI（均衡）",
            "review": "Code Review（仅看改动）",
            "arch": "架构总览（省 Token）",
            "full": "完整源码（小项目）",
            "reset": "恢复默认参数",
        }
        presets = {
            "web_ai": {
                "var_format": "markdown",
                "var_simplify": "comments",
                "var_token_budget": "80000",
                "var_split_size": "",
                "var_max_total_size": "",
                "var_max_files": "0",
                "var_clipboard_only": False,
                "var_no_clipboard": False,
                "var_changed_only": False,
                "var_include_diff": False,
                "var_changed_base": "HEAD",
                "var_include_log": "0",
            },
            "review": {
                "var_format": "markdown",
                "var_simplify": "comments",
                "var_token_budget": "80000",
                "var_split_size": "",
                "var_clipboard_only": False,
                "var_no_clipboard": False,
                "var_changed_only": True,
                "var_include_diff": True,
                "var_changed_base": "HEAD",
                "var_include_log": "5",
            },
            "arch": {
                "var_format": "markdown",
                "var_simplify": "skeleton",
                "var_token_budget": "80000",
                "var_split_size": "",
                "var_max_total_size": "",
                "var_max_files": "300",
                "var_max_depth": "6",
                "var_clipboard_only": False,
                "var_no_clipboard": False,
                "var_changed_only": False,
                "var_include_diff": False,
                "var_include_log": "0",
            },
            "full": {
                "var_format": "markdown",
                "var_simplify": "none",
                "var_token_budget": "0",
                "var_split_size": "",
                "var_max_total_size": "",
                "var_max_files": "0",
                "var_max_depth": "0",
                "var_content_rules": "",
                "var_clipboard_only": False,
                "var_no_clipboard": False,
                "var_changed_only": False,
                "var_include_diff": False,
                "var_include_log": "0",
            },
        }
        if name == "reset":
            desired = dict(self._default_ui_state or {})
        else:
            desired = presets.get(name)
        if desired is None:
            return
        label = label_map.get(name, name)
        self._apply_smart_settings(desired, label)

    def _run_smart_analyze(self):
        if self._smart_scanning:
            return
        raw = self.var_directory.get().strip()
        if not raw:
            messagebox.showinfo("智能配置", "请先选择项目目录。", parent=self.root)
            return
        root_dir = os.path.abspath(os.path.expanduser(raw))
        if not os.path.isdir(root_dir):
            messagebox.showerror(
                "智能配置", "项目目录不存在：\n" + root_dir, parent=self.root
            )
            return
        self._smart_scanning = True
        try:
            self.btn_smart.configure(state="disabled")
        except tk.TclError:
            pass
        self._set_status("智能体检中（仅本地扫描）…", ACCENT)
        exclude_text = self.var_exclude.get()
        extensions_text = self.var_extensions.get()
        use_no_gitignore = bool(self.var_no_gitignore.get())
        use_no_ai_summaryignore = bool(self.var_no_ai_summaryignore.get())

        def worker():
            try:
                result = analyze_project_for_smart_config(
                    self.core,
                    root_dir,
                    exclude_text,
                    extensions_text,
                    use_gitignore=not use_no_gitignore,
                    use_ai_summaryignore=not use_no_ai_summaryignore,
                )
                result["error"] = None
            except Exception as exc:
                result = {"root_dir": root_dir, "error": str(exc)}
            try:
                self.queue.put(("smart", result))
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def _on_smart_analyzed(self, result):
        self._smart_scanning = False
        if self.closed:
            return
        try:
            self.btn_smart.configure(state="normal")
        except tk.TclError:
            pass
        if result.get("error"):
            self._set_status("智能体检失败", DANGER)
            messagebox.showerror(
                "智能配置", "分析失败：" + str(result["error"]), parent=self.root
            )
            return
        rec = self._build_smart_recommendation(result)
        est = int((rec.get("raw") or {}).get("est_tokens") or 0)
        self._set_status(f"智能体检完成：估算约 {est:,} tokens", MUTED)
        self._show_smart_recommendation(rec)

    def _smart_display_value(self, value):
        if isinstance(value, bool):
            return "开" if value else "关"
        text = "" if value is None else str(value)
        if text == "":
            return "（空）"
        text = text.replace("\r", " ").replace("\n", " ")
        return text if len(text) <= 90 else text[:89] + "…"

    def _build_smart_recommendation(self, result):
        current = self._capture_smart_state()
        est = int(result.get("est_tokens") or 0)
        total_bytes = int(result.get("total_bytes") or 0)
        stack = result.get("stack") or {}
        stacks = [str(s) for s in (stack.get("stacks") or []) if s]
        frameworks = [str(s) for s in (stack.get("frameworks") or []) if s]
        build = stack.get("build") or "unknown"
        stack_text = "/".join(stacks) if stacks else "未知技术栈"
        if frameworks:
            stack_text += " · " + ", ".join(frameworks[:6])
        if build and build != "unknown":
            stack_text += f" · {build}"
        try:
            size_text = self.core.human_size(total_bytes)
        except Exception:
            size_text = f"{total_bytes:,} B"

        notes = []
        warnings = []
        desired = {}

        if est < 40_000:
            desired["var_simplify"] = "none"
            notes.append(
                f"估算约 {est:,} tokens（<40k）：体量较小，暂不需要精简；"
                "也可勾选「仅复制到剪贴板」快速贴给 AI。"
            )
        elif est < 120_000:
            desired["var_simplify"] = "comments"
            notes.append(
                f"估算约 {est:,} tokens（40k–120k）：建议用 comments 精简去掉注释，"
                "保留代码正文。"
            )
        else:
            desired["var_simplify"] = "skeleton"
            notes.append(
                f"估算约 {est:,} tokens（>120k）：建议用 skeleton 只保留骨架，"
                "并收紧最多文件数与目录层级；大仓库可再配合「仅变更文件」。"
            )

            def tighten(raw, cap):
                try:
                    value = int(str(raw).strip() or "0")
                except ValueError:
                    value = 0
                return str(cap) if value <= 0 or value > cap else str(value)

            desired["var_max_files"] = tighten(current.get("var_max_files"), 300)
            desired["var_max_depth"] = tighten(current.get("var_max_depth"), 6)

        if result.get("has_git"):
            if not result.get("git_has_commits", True):
                notes.append("检测到 Git 仓库但尚无提交记录（无 HEAD）：暂不启用仅变更/diff/log。")
            elif int(result.get("git_changed") or 0) > 0:
                changed = int(result.get("git_changed") or 0)
                desired["var_changed_only"] = True
                desired["var_include_diff"] = True
                desired["var_include_log"] = "5"
                notes.append(
                    f"Git 相对 HEAD 有 {changed:,} 个变更/未跟踪文件："
                    "建议仅看改动，并附带 diff 与最近 5 条 git log。"
                )
            else:
                notes.append("Git 工作区干净（相对 HEAD 无变更文件）。")
        else:
            notes.append("未检测到 Git 仓库：不改动仅变更/diff/log 设置。")

        additions = list(result.get("noise_dirs") or [])
        additions += list(result.get("lockfiles") or [])
        noise_present = additions[:]
        if result.get("suggest_agent_preset"):
            hits = result.get("agent_hits") or []
            additions += [f"/{h}/" for h in hits]
            notes.append(
                "检测到 AI Agent 配置目录（"
                + "、".join(hits[:6])
                + "）：仅建议追加项目内实际存在的条目。"
            )
        merged_exclude, added_tokens = _append_unique_exclude_tokens(
            current.get("var_exclude", ""), additions
        )
        if added_tokens:
            desired["var_exclude"] = merged_exclude
            noise_added = [t for t in added_tokens if t in noise_present]
            if noise_added:
                notes.append(
                    f"项目内实际存在 {len(noise_added)} 个噪音目录/锁文件："
                    + "、".join(noise_added[:8])
                    + ("…" if len(noise_added) > 8 else "")
                )
            agent_added = [t for t in added_tokens if t not in noise_present]
            if agent_added:
                notes.append(f"追加 {len(agent_added)} 条 Agent 预设排除项。")

        if result.get("has_project_config"):
            warnings.append(
                "检测到项目配置 .ai-summary.json：状态已显示在窗口标题，"
                "应用本建议后界面改动的字段会按优先级覆盖配置同名项；"
                "可点「配置…」查看最终来源。"
            )
        if result.get("truncated"):
            warnings.append(
                "采样文件数达到上限，已截断：体积/Token 估算可能偏低，Top 5 仅基于采样结果。"
            )

        settings = self._diff_smart_settings(desired)
        rows = [
            (
                SMART_FIELD_LABELS.get(key, key),
                self._smart_display_value(current.get(key)),
                self._smart_display_value(value),
            )
            for key, value in settings.items()
        ]
        summary = (
            f"技术栈：{stack_text} · 候选文本 {size_text} · "
            f"估算约 {est:,} tokens"
            + ("（采样已截断）" if result.get("truncated") else "")
        )
        return {
            "root_dir": result.get("root_dir", ""),
            "summary": summary,
            "notes": notes,
            "warnings": warnings,
            "settings": settings,
            "rows": rows,
            "top_files": result.get("top_files") or [],
            "top_dirs": result.get("top_dirs") or [],
            "raw": result,
        }

    def _apply_smart_recommendation(self, rec, close_cb=None):
        settings = self._diff_smart_settings((rec or {}).get("settings") or {})
        if settings:
            self._apply_smart_settings(settings, "智能配置建议")
        else:
            self._set_status("智能配置：当前设置已符合建议，无需修改", MUTED)
        if close_cb is not None:
            close_cb()
        else:
            self._close_smart_dialog()

    def _close_smart_dialog(self):
        win = getattr(self, "_smart_dialog", None)
        self._smart_dialog = None
        self._smart_dialog_apply_btn = None
        self._smart_dialog_text = None
        if win is not None:
            try:
                win.destroy()
            except tk.TclError:
                pass

    def _show_smart_recommendation(self, rec):
        self._close_smart_dialog()
        ui = self.font_ui
        win = tk.Toplevel(self.root)
        self._smart_dialog = win
        win.title("智能配置建议")
        win.configure(bg=BG)
        win.transient(self.root)
        win.minsize(740, 480)

        header = tk.Frame(
            win,
            bg=CARD,
            highlightthickness=1,
            highlightbackground=BORDER,
            bd=0,
        )
        header.pack(fill="x", padx=14, pady=(14, 8))
        tk.Label(
            header,
            text="智能配置建议（纯本地分析，未联网）",
            bg=CARD,
            fg=TEXT,
            font=(ui, 12, "bold"),
            anchor="w",
        ).pack(fill="x", padx=14, pady=(12, 4))
        summary_label = tk.Label(
            header,
            text=rec.get("summary", ""),
            bg=CARD,
            fg=MUTED,
            font=(ui, 9),
            anchor="w",
            justify="left",
        )
        summary_label.pack(fill="x", padx=14, pady=(0, 10))
        bind_wrap(summary_label, header, pad=28)

        wrap = tk.Frame(win, bg=CARD)
        wrap.pack(fill="both", expand=True, padx=14, pady=(0, 10))
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)
        txt = tk.Text(
            wrap,
            wrap="word",
            font=(ui, 9),
            bg=FIELD_BG,
            fg=TEXT,
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=BORDER,
            highlightcolor=ACCENT,
            padx=12,
            pady=10,
        )
        txt.grid(row=0, column=0, sticky="nsew")
        yscroll = ttk.Scrollbar(
            wrap,
            orient="vertical",
            command=txt.yview,
            style="App.Vertical.TScrollbar",
        )
        yscroll.grid(row=0, column=1, sticky="ns")
        txt.configure(yscrollcommand=yscroll.set)
        self._smart_dialog_text = txt

        lines = [f"扫描目录：{rec.get('root_dir', '')}", ""]
        lines.append("将应用的更改（点击「应用配置」后才生效）：")
        rows = rec.get("rows") or []
        if rows:
            for label, old, new in rows:
                lines.append(f"  {label}: {old} → {new}")
        else:
            lines.append("  （当前设置已符合建议，无需修改）")
        if rec.get("notes"):
            lines.append("")
            lines.append("分析说明：")
            for note in rec["notes"]:
                lines.append("  • " + note)
        if rec.get("warnings"):
            lines.append("")
            lines.append("注意：")
            for warning in rec["warnings"]:
                lines.append("  ! " + warning)
        top_files = rec.get("top_files") or []
        if top_files:
            lines.append("")
            lines.append("最大文件 Top 5：")
            for index, (rel, size) in enumerate(top_files, 1):
                try:
                    size_text = self.core.human_size(int(size))
                except Exception:
                    size_text = f"{size:,} B"
                lines.append(f"  {index}. {rel} — {size_text}")
        top_dirs = rec.get("top_dirs") or []
        if top_dirs:
            lines.append("")
            lines.append("最大目录 Top 5（按纳入扩展名的文件合计）：")
            for index, (name, size) in enumerate(top_dirs, 1):
                try:
                    size_text = self.core.human_size(int(size))
                except Exception:
                    size_text = f"{size:,} B"
                lines.append(f"  {index}. {name}/ — {size_text}")
        txt.insert("1.0", "\n".join(lines))
        txt.configure(state="disabled")

        btns = tk.Frame(win, bg=BG)
        btns.pack(fill="x", padx=14, pady=(0, 14))

        def close():
            if getattr(self, "_smart_dialog", None) is win:
                self._close_smart_dialog()
            else:
                try:
                    win.destroy()
                except tk.TclError:
                    pass

        apply_btn = ttk.Button(
            btns,
            text="应用配置" if rows else "无需修改",
            style="Primary.TButton",
            command=lambda: self._apply_smart_recommendation(rec, close_cb=close),
            state=("normal" if rows else "disabled"),
        )
        apply_btn.pack(side="right", padx=(8, 0))
        ttk.Button(
            btns, text="取消", style="Soft.TButton", command=close
        ).pack(side="right")
        self._smart_dialog_apply_btn = apply_btn
        win.protocol("WM_DELETE_WINDOW", close)
        win.bind("<Escape>", lambda _e: close())
        win.update_idletasks()
        width = min(900, max(740, self.root.winfo_width() - 120))
        height = min(680, max(480, self.root.winfo_height() - 120))
        x = max(0, self.root.winfo_rootx() + (self.root.winfo_width() - width) // 2)
        y = max(0, self.root.winfo_rooty() + (self.root.winfo_height() - height) // 2)
        win.geometry(f"{width}x{height}+{x}+{y}")
        return win

    def _show_effective_config(self):
        try:
            state = self._effective_state()
        except ValueError as exc:
            messagebox.showerror("无法解析配置", str(exc), parent=self.root)
            return
        self._update_config_hint(state)
        win = self._effective_config_window
        if win is not None:
            try:
                if win.winfo_exists():
                    win.destroy()
            except tk.TclError:
                pass
        ui = self.font_ui
        args = state["args"]
        win = tk.Toplevel(self.root)
        self._effective_config_window = win
        win.title("最终生效配置")
        win.configure(bg=BG)
        win.transient(self.root)
        win.minsize(760, 520)

        header = tk.Frame(
            win,
            bg=CARD,
            highlightthickness=1,
            highlightbackground=BORDER,
            bd=0,
        )
        header.pack(fill="x", padx=14, pady=(14, 8))
        tk.Label(
            header,
            text="最终生效配置",
            bg=CARD,
            fg=TEXT,
            font=(ui, 13, "bold"),
            anchor="w",
        ).pack(fill="x", padx=14, pady=(12, 2))

        cfg_path = getattr(args, "project_config_path", None)
        if cfg_path:
            cfg_prefix = (
                "项目配置 .ai-summary.json："
                if getattr(args, "project_config_auto", False)
                else "配置文件："
            )
            cfg_line = cfg_prefix + cfg_path
        else:
            cfg_line = "项目配置：未加载（使用界面参数与默认值）"
        if state["clipboard_only"]:
            output_line = "输出路径：（仅剪贴板，不写文件）"
        else:
            output_line = f"输出路径：{state['output']}"
        info_lines = [
            cfg_line,
            f"扫描根目录：{state['root_dir']}",
            output_line,
            "优先级：界面/命令行参数 > 项目配置 .ai-summary.json > 默认值；每项末尾标注最终来源。",
        ]
        if state.get("notices"):
            info_lines.append(
                "解析提示：" + state["notices"].replace("\n", " | ")
            )
        info_lbl = tk.Label(
            header,
            text="\n".join(info_lines),
            bg=CARD,
            fg=MUTED,
            font=(ui, 9),
            anchor="w",
            justify="left",
        )
        info_lbl.pack(fill="x", padx=14, pady=(2, 10))
        bind_wrap(info_lbl, header, pad=28)

        overridden = state.get("overridden_fields") or []
        if overridden:
            lines = ["被项目配置生效的字段："]
            for key, item in overridden:
                lines.append(
                    f"  {key} = {self._format_config_value(item['value'])}"
                    f"  [{item['source_label']}]"
                )
            lines.append("")
            lines.append("---- 全部生效配置 ----")
            text = "\n".join(lines) + "\n"
        else:
            text = "---- 全部生效配置 ----\n"
        text += self.core.format_effective_config_text(state["effective"])

        wrap = tk.Frame(win, bg=CARD)
        wrap.pack(fill="both", expand=True, padx=14, pady=(0, 12))
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)
        txt = tk.Text(
            wrap,
            wrap="none",
            font=(self.font_mono, 9),
            bg=FIELD_BG,
            fg=TEXT,
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=BORDER,
            highlightcolor=ACCENT,
            padx=10,
            pady=8,
        )
        txt.grid(row=0, column=0, sticky="nsew")
        yscroll = ttk.Scrollbar(
            wrap,
            orient="vertical",
            command=txt.yview,
            style="App.Vertical.TScrollbar",
        )
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll = ttk.Scrollbar(
            wrap,
            orient="horizontal",
            command=txt.xview,
            style="App.Horizontal.TScrollbar",
        )
        xscroll.grid(row=1, column=0, sticky="ew")
        txt.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        txt.insert("1.0", text)
        txt.configure(state="disabled")

        def close_cfg():
            if self._effective_config_window is win:
                self._effective_config_window = None
            try:
                win.destroy()
            except tk.TclError:
                pass

        def copy_cfg():
            try:
                win.clipboard_clear()
                win.clipboard_append(text)
                win.update_idletasks()
            except tk.TclError:
                pass

        btns = tk.Frame(win, bg=BG)
        btns.pack(fill="x", padx=14, pady=(0, 14))
        ttk.Button(btns, text="关闭", style="Primary.TButton", command=close_cfg).pack(
            side="right", padx=(8, 0)
        )
        ttk.Button(btns, text="复制配置", style="Soft.TButton", command=copy_cfg).pack(
            side="right"
        )
        win.protocol("WM_DELETE_WINDOW", close_cfg)
        win.bind("<Escape>", lambda _e: close_cfg())

        win.update_idletasks()
        width = min(1040, max(760, self.root.winfo_width() - 80))
        height = min(780, max(520, self.root.winfo_height() - 120))
        x = max(0, self.root.winfo_rootx() + (self.root.winfo_width() - width) // 2)
        y = max(0, self.root.winfo_rooty() + (self.root.winfo_height() - height) // 2)
        win.geometry(f"{width}x{height}+{x}+{y}")

    def _collect_preview_params(self):
        raw_dir = self.var_directory.get().strip()
        if not raw_dir:
            raise ValueError("请选择一个项目目录")
        directory = os.path.abspath(os.path.expanduser(raw_dir))
        if not os.path.isdir(directory):
            raise ValueError("项目目录不存在")
        # 预览与真实生成使用同一套 argv 构建 + 配置解析（含项目 .ai-summary.json）
        return self._effective_state()

    def _on_preview_refresh_clicked(self):
        self._refresh_preview(select_tab=True)

    def _refresh_preview(self, select_tab=True):
        if self.closed:
            return
        try:
            params = self._collect_preview_params()
        except ValueError as exc:
            self._preview_generation += 1
            self._preview_scanning = False
            self._preview_stale_during_scan = False
            self._preview_popup_pending = False
            self._preview_data = None
            self.preview_summary.set(str(exc))
            self.preview_summary_label.configure(fg=WARN)
            self._set_preview_placeholder(str(exc) + "。")
            self._set_preview_controls_enabled(False)
            self.btn_preview_refresh.configure(state="normal")
            self._refresh_config_hint()
            self._update_tab_titles()
            return

        self._update_config_hint(params)
        if select_tab:
            self.tabs.select(self.preview_tab)
        self._preview_generation += 1
        generation = self._preview_generation
        self._preview_scanning = True
        self._preview_stale_during_scan = False
        self._preview_data = None
        self.btn_preview_refresh.configure(state="disabled")
        self.preview_summary.set("正在扫描文件结构…")
        self.preview_summary_label.configure(fg=MUTED)
        self._set_preview_placeholder("正在扫描…")
        self._set_preview_controls_enabled(False)
        self._update_tab_titles()

        worker = threading.Thread(
            target=self._preview_worker, args=(generation, params), daemon=True
        )
        worker.start()

    def _preview_worker(self, generation, params):
        try:
            # 与 CLI 正式生成调用同一个 build_scan_plan()：含 --changed-only /
            # --files-from / placeholder / --max-depth / --max-files / --max-total-size
            # 以及项目配置自动排除 .ai-summary.json。
            plan = self.core.build_scan_plan(params["args"])
            root = plan.project_root
            all_visible = list(plan.all_visible_files)
            included = list(plan.selected_files)
            skipped_reasons = {}
            for path in plan.skipped_template_files:
                skipped_reasons[
                    os.path.normcase(os.path.abspath(path))
                ] = "模板跳过"
            for path, tag in plan.selection_skipped:
                skipped_reasons[
                    os.path.normcase(os.path.abspath(path))
                ] = preview_skip_reason_label(tag)
            placeholders = {
                os.path.normcase(os.path.abspath(path)): pattern
                for path, pattern in (plan.placeholder_rules or {}).items()
            }
            skipped = [
                path
                for path in all_visible
                if os.path.normcase(os.path.abspath(path)) in skipped_reasons
            ]
            payload = {
                "generation": generation,
                "root": root,
                "all_visible": all_visible,
                "included": included,
                "skipped": skipped,
                "skipped_reasons": skipped_reasons,
                "placeholders": placeholders,
                "warnings": list(plan.warnings),
                "secret_action": plan.secret_action,
                "config_path": plan.config_path,
                "config_auto": bool(plan.config_auto),
                "error": None,
            }
        except Exception as exc:
            payload = {"generation": generation, "error": str(exc)}
        try:
            self.queue.put(("preview", payload))
        except Exception:
            pass

    def _on_preview_done(self, payload):
        if self.closed:
            return
        if payload.get("generation") != self._preview_generation:
            return
        self._preview_scanning = False
        self.btn_preview_refresh.configure(state="normal")
        self._update_tab_titles()
        if payload.get("error"):
            self._preview_data = None
            self._preview_stale_during_scan = False
            self._preview_popup_pending = False
            self.preview_summary.set("预览失败：" + payload["error"])
            self.preview_summary_label.configure(fg=DANGER)
            self._set_preview_placeholder("预览失败，请检查设置后重试。")
            self._set_preview_controls_enabled(False)
            return

        skipped_reasons = payload.get("skipped_reasons") or {
            os.path.normcase(os.path.abspath(p)): "模板跳过"
            for p in payload.get("skipped", [])
        }
        placeholders = payload.get("placeholders") or {}
        self._preview_data = {
            "root": payload["root"],
            "all_visible": payload["all_visible"],
            "included": payload["included"],
            "skipped": payload["skipped"],
            "skipped_reasons": skipped_reasons,
            "placeholders": placeholders,
            "warnings": list(payload.get("warnings") or []),
        }
        self._populate_preview_tree()
        self._set_preview_controls_enabled(True)

        included_count = len(payload["included"])
        visible_count = len(payload["all_visible"])
        reason_counts = {}
        for label in skipped_reasons.values():
            reason_counts[label] = reason_counts.get(label, 0) + 1
        parts = [f"纳入 {included_count:,} 个", f"可见 {visible_count:,} 个"]
        if placeholders:
            parts.append(f"占位符 {len(placeholders):,} 个")
        preferred = [
            "模板跳过",
            "未变更 (changed-only)",
            "未选中 (files-from)",
            "超限 max-depth",
            "超限 max-files",
            "超限 max-total-size",
        ]
        ordered_labels = preferred + sorted(set(reason_counts) - set(preferred))
        for label in ordered_labels:
            count = reason_counts.get(label, 0)
            if count:
                parts.append(f"{label} {count:,} 个")
        secret_action = payload.get("secret_action") or "redact"
        if secret_action == "disabled":
            parts.append("敏感信息扫描 关闭")
        else:
            parts.append(f"敏感信息 {secret_action}")
        summary = " · ".join(parts)

        warn_notes = []
        for warning in payload.get("warnings") or []:
            if "输出路径指向会被扫描的源文件" in warning:
                warn_notes.append("输出路径指向源文件：运行前需确认强制覆盖")
            elif "--files-from" in warning:
                warn_notes.append("files-from 列表有未命中项")
        color = MUTED
        suffix = ""
        if warn_notes:
            suffix += " · ⚠ " + "；".join(warn_notes)
            color = WARN
        if self._preview_stale_during_scan:
            self._preview_stale_during_scan = False
            suffix += "（扫描期间设置已变更，建议再次刷新）"
            color = WARN
        self.preview_summary_label.configure(fg=color)
        self.preview_summary.set(summary + suffix)

        if self._preview_popup_pending:
            self._preview_popup_pending = False
            self._create_preview_popup()
        elif self._preview_popup is not None:
            self._populate_preview_popup()
        self._update_tab_titles()

    def _populate_preview_tree(self):
        tree = self.preview_tree
        tree.delete(*tree.get_children(""))
        self._preview_tree_nodes = {}
        self._preview_loaded_dirs = set()
        self._preview_render_ctx = None
        data = self._preview_data
        if not data:
            return

        root_dir = data["root"]
        included_set = {os.path.normcase(os.path.abspath(p)) for p in data["included"]}
        skipped_reasons = data.get("skipped_reasons")
        if not skipped_reasons:
            skipped_reasons = {
                os.path.normcase(os.path.abspath(p)): "模板跳过"
                for p in data.get("skipped", [])
            }
        placeholders = data.get("placeholders") or {}
        only_included = bool(self.var_preview_only_included.get())

        files = []
        for path in data["all_visible"]:
            abs_path = os.path.abspath(path)
            if only_included and os.path.normcase(abs_path) not in included_set:
                continue
            files.append(abs_path)

        root_node = {"dirs": {}, "files": []}
        for path in files:
            try:
                rel = os.path.relpath(path, root_dir)
            except ValueError:
                continue
            parts = [part for part in rel.replace("\\", "/").split("/") if part and part != "."]
            if not parts:
                continue
            node = root_node
            for part in parts[:-1]:
                node = node["dirs"].setdefault(part, {"dirs": {}, "files": []})
            node["files"].append((parts[-1], os.path.normcase(path)))

        def count_subtree(node):
            total = len(node["files"])
            inc = sum(1 for _, key in node["files"] if key in included_set)
            for child in node["dirs"].values():
                child_total, child_inc = count_subtree(child)
                total += child_total
                inc += child_inc
            node["_total"] = total
            node["_inc"] = inc
            return total, inc

        def register_nodes(node, rel):
            self._preview_tree_nodes[rel] = node
            for name, child in node["dirs"].items():
                child_rel = f"{rel}/{name}" if rel else name
                register_nodes(child, child_rel)

        self._preview_render_ctx = {
            "included_set": included_set,
            "skipped_reasons": skipped_reasons,
            "placeholders": placeholders,
            "only_included": only_included,
        }
        total_files, total_included = count_subtree(root_node)
        register_nodes(root_node, "")
        if only_included:
            root_status = f"{total_included} 个文件"
        else:
            root_status = f"{total_included} 纳入 / {total_files} 可见"
        root_name = os.path.basename(os.path.normpath(root_dir)) or root_dir
        tree.insert(
            "", "end", iid="root", text=root_name + "/",
            values=(root_status,), open=True, tags=("folder",),
        )
        self._load_preview_dir("")
        if not tree.get_children("root"):
            tree.insert(
                "root", "end", iid="f:__empty__", text="（没有可显示的文件）",
                values=("",), tags=("placeholder",),
            )
        self._expand_to_depth(2)

    def _load_preview_dir(self, rel):
        """按需把目录节点的直接子项插入树；占位行只用于保留展开箭头。"""
        if rel in self._preview_loaded_dirs:
            return
        tree = self.preview_tree
        node = self._preview_tree_nodes.get(rel)
        if node is None:
            return
        parent_iid = "root" if rel == "" else "d:" + rel
        if not tree.exists(parent_iid):
            return
        placeholder = "p:" + rel
        if tree.exists(placeholder):
            try:
                tree.delete(placeholder)
            except tk.TclError:
                pass
        ctx = self._preview_render_ctx or {}
        included_set = ctx.get("included_set") or set()
        skipped_reasons = ctx.get("skipped_reasons") or {}
        placeholders = ctx.get("placeholders") or {}
        only_included = bool(ctx.get("only_included"))
        row_index = 0

        def zebra(*tags):
            nonlocal row_index
            result = tuple(tags)
            if row_index % 2:
                result = result + ("row_alt",)
            row_index += 1
            return result

        for name in sorted(node["dirs"], key=str.lower):
            child = node["dirs"][name]
            child_rel = f"{rel}/{name}" if rel else name
            if only_included:
                status = f"{child.get('_inc', 0)} 个文件"
            else:
                status = (
                    f"{child.get('_inc', 0)} 纳入 / "
                    f"{child.get('_total', 0)} 可见"
                )
            tree.insert(
                parent_iid, "end", iid="d:" + child_rel,
                text=name + "/", values=(status,), open=False, tags=zebra("folder"),
            )
            if child["dirs"] or child["files"]:
                tree.insert(
                    "d:" + child_rel, "end", iid="p:" + child_rel,
                    text="", values=("",), tags=("placeholder",),
                )
        for name, key in sorted(node["files"], key=lambda item: item[0].lower()):
            if key in skipped_reasons:
                status, tag = skipped_reasons[key], "skipped"
            elif key in included_set:
                if key in placeholders:
                    status, tag = "占位符（内容规则）", "skipped"
                else:
                    status, tag = "纳入", "included"
            else:
                status, tag = "不纳入", "other"
            rel_path = f"{rel}/{name}" if rel else name
            tree.insert(
                parent_iid, "end", iid="f:" + rel_path, text=name,
                values=(status,), tags=zebra(tag),
            )
        self._preview_loaded_dirs.add(rel)

    def _preview_rel_from_iid(self, iid):
        if iid == "root":
            return ""
        if iid and iid.startswith("d:"):
            return iid[2:]
        return None

    def _preview_has_children(self, rel):
        node = self._preview_tree_nodes.get(rel)
        return bool(node and (node["dirs"] or node["files"]))

    def _on_preview_tree_open(self, _event=None):
        iid = self.preview_tree.focus()
        rel = self._preview_rel_from_iid(iid)
        if rel is not None:
            self._load_preview_dir(rel)

    def _on_preview_tree_click(self, event):
        tree = self.preview_tree
        region = tree.identify_region(event.x, event.y)
        if region != "indicator":
            return None
        iid = tree.identify_row(event.y)
        rel = self._preview_rel_from_iid(iid)
        if rel is None or not self._preview_has_children(rel):
            return None
        try:
            opened = bool(tree.item(iid, "open"))
            if not opened:
                self._load_preview_dir(rel)
            tree.item(iid, open=not opened)
        except tk.TclError:
            return None
        return "break"

    def _expand_to_depth(self, levels):
        """展开指定层数：0=全部折叠，1=只展开根，2=根 + 第一层目录，9999=全部展开。"""
        tree = self.preview_tree
        stack = []
        for iid in tree.get_children(""):
            rel = self._preview_rel_from_iid(iid)
            if rel is not None:
                stack.append((iid, rel, 0))
        while stack:
            iid, rel, depth = stack.pop()
            if not self._preview_has_children(rel):
                continue
            should_open = depth < levels
            if should_open:
                self._load_preview_dir(rel)
            try:
                tree.item(iid, open=should_open)
            except tk.TclError:
                continue
            for child in tree.get_children(iid):
                if child.startswith("d:"):
                    stack.append((child, child[2:], depth + 1))

    def _on_preview_double_click(self, event):
        tree = self.preview_tree
        iid = tree.identify_row(event.y)
        if not iid:
            return None
        rel = self._preview_rel_from_iid(iid)
        if rel is None or not self._preview_has_children(rel):
            return None
        opened = bool(tree.item(iid, "open"))
        if not opened:
            self._load_preview_dir(rel)
        tree.item(iid, open=not opened)
        return "break"

    def _on_preview_filter_toggle(self):
        if self._preview_data is not None:
            self._populate_preview_tree()

    # ------------------------------------------------------------------
    # 文件结构放大窗口：目录 + 文件级点选排除
    # ------------------------------------------------------------------
    def _open_preview_popup(self):
        if self._preview_popup is not None:
            try:
                if self._preview_popup.winfo_exists():
                    self._preview_popup.deiconify()
                    self._preview_popup.lift()
                    self._preview_popup.focus_force()
                    return
            except tk.TclError:
                pass
            self._preview_popup = None
        if self._preview_scanning:
            self._preview_popup_pending = True
            return
        if self._preview_data is None:
            self._preview_popup_pending = True
            self._refresh_preview(select_tab=False)
            return
        self._preview_popup_pending = False
        self._create_preview_popup()

    def _create_preview_popup(self):
        if self._preview_popup is not None:
            return
        self._sync_preview_popup_selection()
        ui = self.font_ui
        win = tk.Toplevel(self.root)
        win.title("文件结构 · 排除选择")
        win.configure(bg=BG)
        win.transient(self.root)
        win.minsize(900, 600)
        self._preview_popup = win

        header = tk.Frame(
            win,
            bg=CARD,
            highlightthickness=1,
            highlightbackground=BORDER,
            bd=0,
        )
        header.pack(fill="x", padx=14, pady=(14, 8))
        tk.Label(
            header,
            text="文件结构 · 排除选择",
            bg=CARD,
            fg=TEXT,
            font=(ui, 14, "bold"),
            anchor="w",
        ).pack(fill="x", padx=14, pady=(12, 0))
        self._preview_popup_summary = tk.StringVar(value="正在准备…")
        tk.Label(
            header,
            textvariable=self._preview_popup_summary,
            bg=CARD,
            fg=MUTED,
            font=(ui, 9),
            anchor="w",
        ).pack(fill="x", padx=14, pady=(4, 0))

        toolbar = tk.Frame(
            win,
            bg=CARD,
            highlightthickness=1,
            highlightbackground=BORDER,
            bd=0,
        )
        toolbar.pack(fill="x", padx=14, pady=(0, 8))
        tk.Label(
            toolbar, text="筛选路径", bg=CARD, fg=MUTED, font=(ui, 8)
        ).pack(side="left", padx=(8, 6), pady=6)
        self._preview_popup_filter = tk.StringVar()
        filter_entry = ttk.Entry(
            toolbar, textvariable=self._preview_popup_filter, width=26
        )
        filter_entry.pack(side="left", padx=(0, 10))
        self._preview_popup_filter.trace_add(
            "write", self._on_preview_popup_filter_changed
        )

        ttk.Button(
            toolbar,
            text="全部展开",
            style="Tool.TButton",
            command=lambda: self._set_preview_popup_open(True),
        ).pack(side="left", padx=(0, 4))
        ttk.Button(
            toolbar,
            text="折叠全部",
            style="Tool.TButton",
            command=lambda: self._set_preview_popup_open(False),
        ).pack(side="left", padx=(0, 4))
        ttk.Button(
            toolbar,
            text="全不选排除",
            style="Tool.TButton",
            command=self._clear_preview_popup_selection,
        ).pack(side="left", padx=(0, 4))
        ttk.Button(
            toolbar,
            text="↻ 重新扫描",
            style="Tool.TButton",
            command=self._refresh_preview_popup,
        ).pack(side="left", padx=(0, 4))
        ttk.Button(
            toolbar,
            text="关闭",
            style="Tool.TButton",
            command=self._close_preview_popup,
        ).pack(side="right", padx=(0, 8), pady=6)

        wrap = tk.Frame(
            win,
            bg=CARD,
            highlightthickness=1,
            highlightbackground=BORDER,
            bd=0,
        )
        wrap.pack(fill="both", expand=True, padx=14, pady=(0, 8))
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)
        self._preview_popup_tree = ttk.Treeview(
            wrap,
            columns=("status", "info"),
            show="tree headings",
            selectmode="browse",
            style="App.Treeview",
        )
        tree = self._preview_popup_tree
        tree.heading("#0", text="文件结构（单击勾选排除）", anchor="w")
        tree.heading("status", text="排除状态", anchor="w")
        tree.heading("info", text="说明", anchor="w")
        tree.column("#0", width=720, minwidth=280, stretch=True)
        tree.column("status", width=170, minwidth=110, stretch=False, anchor="w")
        tree.column("info", width=220, minwidth=140, stretch=False, anchor="w")
        tree.grid(row=0, column=0, sticky="nsew")
        yscroll = ttk.Scrollbar(
            wrap,
            orient="vertical",
            command=tree.yview,
            style="App.Vertical.TScrollbar",
        )
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll = ttk.Scrollbar(
            wrap,
            orient="horizontal",
            command=tree.xview,
            style="App.Horizontal.TScrollbar",
        )
        xscroll.grid(row=1, column=0, sticky="ew")
        tree.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)
        tree.tag_configure("folder", foreground=TEXT, font=(ui, 9, "bold"))
        tree.tag_configure("included", foreground=SUCCESS)
        tree.tag_configure("skipped", foreground=WARN)
        tree.tag_configure("other", foreground=MUTED)
        tree.tag_configure("excluded", foreground=ACCENT)
        tree.tag_configure("blocked", foreground=MUTED)
        tree.tag_configure("partial", foreground=WARN)
        tree.tag_configure("row_alt", background=ROW_ALT)
        tree.bind("<Button-1>", self._on_preview_popup_click)
        tree.bind("<space>", self._on_preview_popup_space)
        tree.bind("<<TreeviewOpen>>", self._on_preview_popup_open)

        self._preview_popup_hint = tk.Label(
            win,
            text="单击目录/文件切换排除；勾选会即时写回「排除项」。展开/折叠请点击左侧箭头，或使用上方按钮。",
            bg=BG,
            fg=MUTED,
            font=(ui, 8),
            anchor="w",
            justify="left",
        )
        self._preview_popup_hint.pack(fill="x", padx=16, pady=(0, 12))
        bind_wrap(self._preview_popup_hint, win, pad=32)
        win.protocol("WM_DELETE_WINDOW", self._close_preview_popup)

        win.update_idletasks()
        screen_w = win.winfo_screenwidth()
        screen_h = win.winfo_screenheight()
        width = min(1280, max(900, screen_w - 100))
        height = min(900, max(600, screen_h - 120))
        x = max(0, self.root.winfo_rootx() + (self.root.winfo_width() - width) // 2)
        y = max(0, self.root.winfo_rooty() + (self.root.winfo_height() - height) // 2)
        win.geometry(f"{width}x{height}+{x}+{y}")
        self._populate_preview_popup()

    def _close_preview_popup(self):
        self._cancel_popup_filter()
        self._preview_popup_pending = False
        win = self._preview_popup
        self._preview_popup = None
        self._preview_popup_tree = None
        self._preview_popup_nodes = {}
        self._preview_popup_loaded_dirs = set()
        self._preview_popup_render_ctx = None
        self._popup_saved_open = set()
        self._popup_saved_closed = set()
        self._popup_last_filter_active = False
        if win is not None:
            try:
                win.destroy()
            except tk.TclError:
                pass

    def _cancel_popup_filter(self):
        if self._popup_filter_after_id is not None:
            try:
                self.root.after_cancel(self._popup_filter_after_id)
            except tk.TclError:
                pass
            self._popup_filter_after_id = None

    def _on_preview_popup_filter_changed(self, *_):
        if self.closed:
            return
        self._cancel_popup_filter()
        try:
            self._popup_filter_after_id = self.root.after(
                180, self._run_preview_popup_filter
            )
        except tk.TclError:
            self._popup_filter_after_id = None

    def _run_preview_popup_filter(self):
        self._popup_filter_after_id = None
        if self.closed or self._preview_popup is None or self._preview_popup_tree is None:
            return
        self._populate_preview_popup()

    def _refresh_preview_popup(self):
        if self._preview_popup is not None:
            try:
                self._preview_popup_summary.set("正在重新扫描…")
            except tk.TclError:
                pass
        self._preview_popup_pending = True
        self._refresh_preview(select_tab=False)

    def _popup_ancestor_selected(self, rel):
        parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
        while parent:
            if parent in self._popup_selected_dirs:
                return True
            parent = parent.rsplit("/", 1)[0] if "/" in parent else ""
        return False

    def _sync_preview_popup_selection(self):
        """把弹窗勾选状态与当前「排除项」对齐，避免用户在别处删除规则后弹窗又写回。"""
        tokens = split_exclude_tokens(self.var_exclude.get())
        by_norm = {}
        for token in tokens:
            by_norm.setdefault(self._normalize_exclude_token(token), token)
        visible_dirs, visible_files = self._popup_visible_rels()
        selected_dirs = set()
        selected_files = set()
        managed = set()
        def lookup_token(rel, is_dir):
            base = rel.strip("/") + ("/" if is_dir else "")
            normalized = self._normalize_exclude_token(base)
            for key in (normalized, "/" + normalized):
                token = by_norm.get(key)
                if token is not None:
                    return token
            return None

        for rel in visible_dirs | self._popup_selected_dirs:
            token = lookup_token(rel, True)
            if token is not None:
                selected_dirs.add(rel)
                managed.add(token)
        for rel in visible_files | self._popup_selected_files:
            token = lookup_token(rel, False)
            if token is not None:
                selected_files.add(rel)
                managed.add(token)
        self._popup_selected_dirs = selected_dirs
        self._popup_selected_files = selected_files
        self._popup_managed_tokens = managed

    def _popup_visible_rels(self):
        data = self._preview_data
        if not data:
            return set(), set()
        root_dir = data["root"]
        filter_text = ""
        if self._preview_popup_filter is not None:
            try:
                filter_text = self._preview_popup_filter.get().strip().casefold()
            except tk.TclError:
                filter_text = ""
        dirs = set()
        files = set()
        for path in data["all_visible"]:
            try:
                rel = os.path.relpath(path, root_dir).replace("\\", "/")
            except ValueError:
                continue
            parts = [part for part in rel.split("/") if part and part != "."]
            if not parts:
                continue
            for index in range(1, len(parts)):
                dirs.add("/".join(parts[:index]))
            files.add("/".join(parts))
        if not filter_text:
            return dirs, files
        shown_dirs = set()
        shown_files = set()
        for rel in files:
            if filter_text not in rel.casefold():
                continue
            shown_files.add(rel)
            parts = rel.split("/")
            for index in range(1, len(parts)):
                shown_dirs.add("/".join(parts[:index]))
        return shown_dirs, shown_files

    def _popup_current_open_state(self):
        """返回弹窗树里当前展开/折叠的目录集合，用于跨刷新保留手动折叠状态。"""
        tree = self._preview_popup_tree
        if tree is None:
            return set(), set()
        opened = set()
        closed = set()
        try:
            stack = list(tree.get_children(""))
            while stack:
                iid = stack.pop()
                if not iid.startswith("d:"):
                    stack.extend(tree.get_children(iid))
                    continue
                try:
                    if bool(tree.item(iid, "open")):
                        opened.add(iid[2:])
                    else:
                        closed.add(iid[2:])
                    stack.extend(tree.get_children(iid))
                except tk.TclError:
                    continue
        except tk.TclError:
            pass
        return opened, closed

    def _populate_preview_popup(self):
        tree = self._preview_popup_tree
        if tree is None:
            return
        filter_text = ""
        if self._preview_popup_filter is not None:
            try:
                filter_text = self._preview_popup_filter.get().strip().casefold()
            except tk.TclError:
                filter_text = ""
        filter_active = bool(filter_text)
        opened_now, closed_now = self._popup_current_open_state()
        if not self._popup_last_filter_active:
            self._popup_saved_open = (self._popup_saved_open - closed_now) | opened_now
            self._popup_saved_closed = (
                self._popup_saved_closed - opened_now
            ) | closed_now
        self._popup_last_filter_active = filter_active
        open_before = set(self._popup_saved_open)
        closed_before = set(self._popup_saved_closed)
        try:
            old_yview = tree.yview()
            old_focus = tree.focus()
            tree.delete(*tree.get_children(""))
        except tk.TclError:
            return
        self._preview_popup_nodes = {}
        self._preview_popup_loaded_dirs = set()
        self._preview_popup_render_ctx = None
        data = self._preview_data
        if not data:
            self._set_preview_popup_summary("没有可显示的文件结构，请先刷新预览。")
            return
        root_dir = data["root"]
        included_set = {os.path.normcase(os.path.abspath(p)) for p in data["included"]}
        skipped_reasons = data.get("skipped_reasons")
        if not skipped_reasons:
            skipped_reasons = {
                os.path.normcase(os.path.abspath(p)): "模板跳过"
                for p in data.get("skipped", [])
            }
        placeholders = data.get("placeholders") or {}
        shown_dirs, shown_files = self._popup_visible_rels()
        filter_active = bool(filter_text)

        nodes = {"dirs": {}, "files": []}
        for path in data["all_visible"]:
            try:
                rel = os.path.relpath(path, root_dir).replace("\\", "/")
            except ValueError:
                continue
            parts = [part for part in rel.split("/") if part and part != "."]
            if not parts:
                continue
            rel_path = "/".join(parts)
            if rel_path not in shown_files:
                continue
            node = nodes
            for index, part in enumerate(parts[:-1], 1):
                dir_rel = "/".join(parts[:index])
                if dir_rel not in shown_dirs:
                    node = None
                    break
                node = node["dirs"].setdefault(
                    part, {"dirs": {}, "files": []}
                )
            if node is None:
                continue
            node["files"].append(
                {
                    "name": parts[-1],
                    "abs": os.path.abspath(path),
                    "rel": rel_path,
                }
            )

        # 已被排除的目录 / 文件不会出现在扫描结果里；把已勾选项补回树上，
        # 这样勾选后仍能再次点击取消，不会因为“刷新即消失”而无法撤销。
        def ensure_chain(parts):
            node = nodes
            for part in parts:
                node = node["dirs"].setdefault(part, {"dirs": {}, "files": []})
            return node

        def ghost_visible(rel):
            return not filter_active or filter_text in rel.casefold()

        for rel in sorted(self._popup_selected_dirs, key=str.casefold):
            if not ghost_visible(rel):
                continue
            ensure_chain([part for part in rel.split("/") if part])

        existing_files = set()
        stack = [nodes]
        while stack:
            node = stack.pop()
            existing_files.update(item["rel"] for item in node["files"])
            stack.extend(node["dirs"].values())

        for rel in sorted(self._popup_selected_files, key=str.casefold):
            if rel in existing_files or not ghost_visible(rel):
                continue
            parts = [part for part in rel.split("/") if part]
            if not parts:
                continue
            parent = ensure_chain(parts[:-1])
            parent["files"].append(
                {
                    "name": parts[-1],
                    "abs": os.path.join(root_dir, *parts),
                    "rel": rel,
                }
            )

        def count_node(node):
            total_files = len(node["files"])
            total_dirs = len(node["dirs"])
            for child in node["dirs"].values():
                child_files, child_dirs = count_node(child)
                total_files += child_files
                total_dirs += child_dirs
            node["_files_count"] = total_files
            node["_dirs_count"] = total_dirs
            return total_files, total_dirs

        def register_nodes(node, rel):
            self._preview_popup_nodes[rel] = node
            for name, child in node["dirs"].items():
                child_rel = f"{rel}/{name}" if rel else name
                register_nodes(child, child_rel)

        total_files, total_dirs = count_node(nodes)
        register_nodes(nodes, "")
        partial_dirs = set()
        for rel in self._popup_selected_dirs:
            parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
            while parent:
                partial_dirs.add(parent)
                parent = parent.rsplit("/", 1)[0] if "/" in parent else ""
        for rel in self._popup_selected_files:
            parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
            while parent:
                partial_dirs.add(parent)
                parent = parent.rsplit("/", 1)[0] if "/" in parent else ""
        dir_states = {}
        for rel in self._preview_popup_nodes:
            if not rel:
                continue
            if self._popup_ancestor_selected(rel):
                dir_states[rel] = "blocked"
            elif rel in self._popup_selected_dirs:
                dir_states[rel] = "excluded"
            elif rel in partial_dirs:
                dir_states[rel] = "partial"
            else:
                dir_states[rel] = "normal"
        self._preview_popup_render_ctx = {
            "included_set": included_set,
            "skipped_reasons": skipped_reasons,
            "placeholders": placeholders,
            "filter_active": filter_active,
            "open_before": open_before,
            "closed_before": closed_before,
            "dir_states": dir_states,
        }

        root_name = os.path.basename(os.path.normpath(root_dir)) or root_dir
        root_status = f"{len(included_set):,} 纳入 / {total_files:,} 可见"
        root_info = (
            f"已勾选 {len(self._popup_selected_dirs):,} 目录 + "
            f"{len(self._popup_selected_files):,} 文件"
        )
        tree.insert(
            "",
            "end",
            iid="__popup_root__",
            text=root_name + "/",
            values=(root_status, root_info),
            open=True,
            tags=("folder",),
        )
        self._load_preview_popup_dir("")
        if not tree.get_children("__popup_root__"):
            tree.insert(
                "__popup_root__",
                "end",
                iid="__popup_empty__",
                text="（没有匹配的文件）",
                values=("", ""),
                tags=("other",),
            )
        self._set_preview_popup_summary(
            f"目录 {total_dirs:,} · 可见文件 {total_files:,} · "
            f"已勾选排除 {len(self._popup_selected_dirs):,} 目录 / "
            f"{len(self._popup_selected_files):,} 文件"
        )
        if old_focus and tree.exists(old_focus):
            try:
                tree.focus(old_focus)
                tree.selection_set(old_focus)
            except tk.TclError:
                pass
        try:
            tree.yview_moveto(old_yview[0])
        except tk.TclError:
            pass

    def _load_preview_popup_dir(self, rel):
        """按需把放大窗口中的目录节点子项插入树，保留原展开状态。"""
        if rel in self._preview_popup_loaded_dirs:
            return
        tree = self._preview_popup_tree
        node = self._preview_popup_nodes.get(rel)
        if tree is None or node is None:
            return
        parent_iid = "__popup_root__" if rel == "" else "d:" + rel
        if not tree.exists(parent_iid):
            return
        placeholder = "p:" + rel
        if tree.exists(placeholder):
            try:
                tree.delete(placeholder)
            except tk.TclError:
                pass
        ctx = self._preview_popup_render_ctx or {}
        included_set = ctx.get("included_set") or set()
        skipped_reasons = ctx.get("skipped_reasons") or {}
        placeholders = ctx.get("placeholders") or {}
        filter_active = bool(ctx.get("filter_active"))
        open_before = ctx.get("open_before") or set()
        closed_before = ctx.get("closed_before") or set()
        dir_states = ctx.get("dir_states") or {}
        row_index = 0

        def zebra(*tags):
            nonlocal row_index
            result = tuple(tags)
            if row_index % 2:
                result = result + ("row_alt",)
            row_index += 1
            return result

        for name in sorted(node["dirs"], key=str.casefold):
            child = node["dirs"][name]
            child_rel = f"{rel}/{name}" if rel else name
            state = dir_states.get(child_rel, "normal")
            if state == "excluded":
                prefix, status, tag = "☑ ", "已排除", "excluded"
            elif state == "blocked":
                prefix, status, tag = "☑ ", "随上级排除", "blocked"
            elif state == "partial":
                prefix, status, tag = "⊟ ", "部分排除", "partial"
            else:
                prefix, status, tag = "☐ ", "未排除", "normal"
            depth = child_rel.count("/")
            if filter_active:
                want_open = True
            elif child_rel in closed_before:
                want_open = False
            else:
                want_open = child_rel in open_before or depth < 2
            iid = "d:" + child_rel
            tree.insert(
                parent_iid,
                "end",
                iid=iid,
                text=prefix + name + "/",
                values=(
                    status,
                    f"{child.get('_files_count', 0):,} 文件 · "
                    f"{child.get('_dirs_count', 0):,} 子目录",
                ),
                open=want_open,
                tags=zebra("folder", tag),
            )
            if child["dirs"] or child["files"]:
                if want_open:
                    self._load_preview_popup_dir(child_rel)
                else:
                    tree.insert(
                        iid, "end", iid="p:" + child_rel,
                        text="", values=("", ""), tags=zebra("other"),
                    )
        for item in sorted(node["files"], key=lambda value: value["name"].casefold()):
            rel_path = item["rel"]
            state = (
                "blocked"
                if self._popup_ancestor_selected(rel_path)
                else "excluded"
                if rel_path in self._popup_selected_files
                else "normal"
            )
            key = os.path.normcase(item["abs"])
            if state == "excluded":
                prefix, status, tag = "☑ ", "已排除", "excluded"
            elif state == "blocked":
                prefix, status, tag = "☑ ", "随上级排除", "blocked"
            else:
                prefix, status, tag = "☐ ", "未排除", "normal"
            if key in skipped_reasons:
                info = "跳过 · " + skipped_reasons[key]
            elif key in included_set:
                if key in placeholders:
                    info = "占位符 · 不写正文"
                else:
                    info = "文件 · 纳入正文"
            else:
                info = "文件 · 不纳入正文"
            tree.insert(
                parent_iid,
                "end",
                iid="f:" + rel_path,
                text=prefix + item["name"],
                values=(status, info),
                tags=zebra(tag),
            )
        self._preview_popup_loaded_dirs.add(rel)

    def _preview_popup_rel_from_iid(self, iid):
        if iid == "__popup_root__":
            return ""
        if iid and iid.startswith("d:"):
            return iid[2:]
        return None

    def _on_preview_popup_open(self, _event=None):
        tree = self._preview_popup_tree
        if tree is None:
            return
        rel = self._preview_popup_rel_from_iid(tree.focus())
        if rel is not None:
            self._load_preview_popup_dir(rel)

    def _set_preview_popup_summary(self, text):
        if self._preview_popup_summary is not None:
            try:
                self._preview_popup_summary.set(text)
            except tk.TclError:
                pass

    def _set_preview_popup_open(self, opened):
        tree = self._preview_popup_tree
        if tree is None:
            return
        all_rels = {rel for rel in self._preview_popup_nodes if rel}
        if opened:
            self._popup_saved_closed.clear()
            self._popup_saved_open |= all_rels
        else:
            self._popup_saved_open.clear()
            self._popup_saved_closed |= all_rels
        try:
            if opened and self._preview_popup_nodes:
                stack = [("__popup_root__", "")]
                while stack:
                    iid, rel = stack.pop()
                    if not tree.exists(iid):
                        continue
                    node = self._preview_popup_nodes.get(rel)
                    has_children = bool(node and (node["dirs"] or node["files"]))
                    if has_children:
                        self._load_preview_popup_dir(rel)
                        try:
                            tree.item(iid, open=True)
                        except tk.TclError:
                            pass
                        for child in tree.get_children(iid):
                            if child.startswith("d:"):
                                stack.append((child, child[2:]))
                return
            stack = list(tree.get_children(""))
            while stack:
                iid = stack.pop()
                children = tree.get_children(iid)
                if children:
                    tree.item(iid, open=bool(opened))
                    stack.extend(children)
        except tk.TclError:
            pass

    def _on_preview_popup_click(self, event):
        tree = self._preview_popup_tree
        if tree is None:
            return None
        region = tree.identify_region(event.x, event.y)
        if region in ("heading", "separator"):
            return None
        if region == "indicator":
            iid = tree.identify_row(event.y)
            rel = self._preview_popup_rel_from_iid(iid)
            if rel is None:
                return None
            node = self._preview_popup_nodes.get(rel)
            if not node or not (node["dirs"] or node["files"]):
                return None
            try:
                opened = bool(tree.item(iid, "open"))
                if not opened:
                    self._load_preview_popup_dir(rel)
                tree.item(iid, open=not opened)
            except tk.TclError:
                return None
            return "break"
        iid = tree.identify_row(event.y)
        if not iid or iid == "__popup_root__" or iid.startswith("__popup_"):
            return None
        tree.focus(iid)
        tree.selection_set(iid)
        self._toggle_preview_popup_node(iid)
        return "break"

    def _on_preview_popup_space(self, _event=None):
        tree = self._preview_popup_tree
        if tree is None:
            return None
        iid = tree.focus()
        if iid and not iid.startswith("__popup_"):
            self._toggle_preview_popup_node(iid)
            return "break"
        return None

    def _toggle_preview_popup_node(self, iid):
        if iid.startswith("d:"):
            rel = iid[2:]
            if self._popup_ancestor_selected(rel):
                self._set_preview_popup_hint(
                    "该目录已随上级目录一起排除；如需单独调整，请先取消上级目录。"
                )
                return
            if rel in self._popup_selected_dirs:
                self._popup_selected_dirs.discard(rel)
            else:
                prefix = rel + "/"
                self._popup_selected_dirs = {
                    item
                    for item in self._popup_selected_dirs
                    if not item.startswith(prefix)
                }
                self._popup_selected_files = {
                    item
                    for item in self._popup_selected_files
                    if not item.startswith(prefix)
                }
                self._popup_selected_dirs.add(rel)
        elif iid.startswith("f:"):
            rel = iid[2:]
            if self._popup_ancestor_selected(rel):
                self._set_preview_popup_hint(
                    "该文件所在目录已被排除；如需单独调整，请先取消上级目录。"
                )
                return
            if rel in self._popup_selected_files:
                self._popup_selected_files.discard(rel)
            else:
                self._popup_selected_files.add(rel)
        else:
            return
        self._apply_preview_popup_selection()
        self._populate_preview_popup()

    def _set_preview_popup_hint(self, text):
        if self._preview_popup_hint is not None:
            try:
                self._preview_popup_hint.configure(text=text, fg=WARN)
            except tk.TclError:
                pass

    @staticmethod
    def _normalize_exclude_token(token):
        return _norm_exclude_key(token)

    def _apply_preview_popup_selection(self):
        selected = set(self._popup_selected_dirs)
        existing_anchored = root_anchored_dir_rules(
            self.core, self.var_exclude.get()
        )
        existing_unanchored = unanchored_dir_rules(
            self.core, self.var_exclude.get()
        )
        existing_root_files = root_anchored_file_rules(
            self.core, self.var_exclude.get()
        )
        existing_unanchored_files = unanchored_file_rules(
            self.core, self.var_exclude.get()
        )
        minimal_dirs = []
        for rel in sorted(selected, key=str.casefold):
            parts = rel.split("/")
            if any("/".join(parts[:index]) in selected for index in range(1, len(parts))):
                continue
            token = format_dir_exclude_token(
                self.core, rel, existing_anchored, existing_unanchored
            )
            if token:
                minimal_dirs.append(token)
        minimal_files = []
        for rel in sorted(self._popup_selected_files, key=str.casefold):
            token = format_file_exclude_token(
                self.core, rel, existing_root_files, existing_unanchored_files
            )
            if token:
                minimal_files.append(token)
        new_tokens = minimal_dirs + minimal_files
        current_tokens = split_exclude_tokens(self.var_exclude.get())
        base_tokens = [
            token
            for token in current_tokens
            if token not in self._popup_managed_tokens
        ]
        new_norm = {self._normalize_exclude_token(token) for token in new_tokens}
        base_tokens = [
            token
            for token in base_tokens
            if self._normalize_exclude_token(token) not in new_norm
        ]
        combined = base_tokens + new_tokens
        self._popup_managed_tokens = set(new_tokens)
        self._popup_applying = True
        try:
            self.var_exclude.set(", ".join(combined))
        finally:
            self._popup_applying = False
        if new_tokens:
            self._set_preview_popup_hint(
                f"已写回排除项：{len(minimal_dirs):,} 个目录 / "
                f"{len(self._popup_selected_files):,} 个文件。"
            )
        else:
            self._set_preview_popup_hint(
                "已取消本次窗口添加的排除项；其它手写规则保持不变。"
            )

    def _clear_preview_popup_selection(self):
        if not self._popup_selected_dirs and not self._popup_selected_files:
            return
        self._popup_selected_dirs = set()
        self._popup_selected_files = set()
        self._apply_preview_popup_selection()
        self._populate_preview_popup()

    # ------------------------------------------------------------------
    # 选项联动 / 默认值
    # ------------------------------------------------------------------
    def _on_section_toggled(self, section, expanded):
        # 小屏/高分屏下避免同时展开两个分区把预览区或底部操作栏挤出窗口
        if not expanded or self.closed:
            return
        try:
            if self.root.winfo_height() >= 700:
                return
        except tk.TclError:
            return
        other = (
            self.options_section
            if section is self.scan_section
            else self.scan_section
        )
        other.collapse()

    def _on_f5_refresh(self, _event=None):
        if self._exclude_tab_is_active():
            self._refresh_exclude_tree()
        else:
            self._refresh_preview(select_tab=False)

    def _on_clipboard_only_toggle(self):
        only = bool(self.var_clipboard_only.get())
        if only:
            self._no_clipboard_before_only = bool(self.var_no_clipboard.get())
            self.var_no_clipboard.set(False)
            self.chk_no_clipboard.configure(state="disabled")
            self.entry_output.configure(state="disabled")
            self.btn_output_browse.configure(state="disabled")
        if not self.var_clipboard_only.get():
            self.chk_no_clipboard.configure(state="normal")
            self.entry_output.configure(state="normal")
            self.btn_output_browse.configure(state="normal")
            self.var_no_clipboard.set(self._no_clipboard_before_only)
        self._sync_clipboard_controls()

    def _sync_clipboard_controls(self):
        only = bool(self.var_clipboard_only.get())
        try:
            if only:
                self.chk_no_clipboard.configure(state="disabled")
                self.entry_output.configure(state="disabled")
                self.btn_output_browse.configure(state="disabled")
            else:
                self.chk_no_clipboard.configure(state="normal")
                self.entry_output.configure(state="normal")
                self.btn_output_browse.configure(state="normal")
        except tk.TclError:
            pass

    def _on_secret_scan_toggle(self):
        enabled = bool(self.var_secret_scan.get())
        try:
            self.cb_secret_action.configure(
                state="readonly" if enabled else "disabled"
            )
        except tk.TclError:
            pass

    def _on_git_ref_toggle(self):
        changed = bool(self.var_changed_only.get())
        include_diff = bool(self.var_include_diff.get())
        try:
            self.entry_changed_base.configure(
                state="normal" if (changed or include_diff) else "disabled"
            )
            self.chk_include_diff.configure(state="normal")
        except tk.TclError:
            pass

    def _update_folder_button_state(self):
        raw = self.var_directory.get().strip()
        directory = os.path.abspath(os.path.expanduser(raw)) if raw else ""
        enabled = bool(directory) and os.path.isdir(directory) and not self.running
        try:
            self.btn_folder.configure(state="normal" if enabled else "disabled")
        except (tk.TclError, AttributeError):
            pass

    def _load_defaults(self):
        parser = self.core.build_parser()
        d_extensions = parser.get_default("extensions") or ""
        d_exclude = parser.get_default("exclude") or ""
        d_threshold = float(parser.get_default("similarity_threshold") or 0.0)
        d_max_read = int(parser.get_default("max_read_size") or 0)
        d_max_sim = int(parser.get_default("max_sim_size") or 0)
        d_max_files = int(parser.get_default("max_files") or 0)
        d_max_depth = int(parser.get_default("max_depth") or 0)
        d_max_total = int(parser.get_default("max_total_size") or 0)
        d_simplify = parser.get_default("simplify") or "none"

        self._defaults = {
            "output": "summary.txt",
            "extensions": d_extensions,
            "exclude": d_exclude,
            "simplify": d_simplify,
            "threshold": d_threshold,
            "max_read": d_max_read,
            "max_sim": d_max_sim,
            "max_files": d_max_files,
            "max_depth": d_max_depth,
            "max_total": d_max_total,
        }

        self.var_extensions.set(d_extensions)
        self.var_exclude.set(d_exclude)
        self.var_threshold.set(str(parser.get_default("similarity_threshold") or "0.90"))
        self.var_max_read.set(str(d_max_read))
        self.var_max_sim.set(str(d_max_sim or 1024 * 1024))
        self.var_format.set(parser.get_default("format") or "markdown")
        self.var_token_budget.set(str(parser.get_default("token_budget") or 0))
        self.var_token_encoding.set(
            parser.get_default("token_encoding") or "cl100k_base"
        )
        split_default = parser.get_default("split_size") or 0
        self.var_split_size.set("" if not split_default else str(split_default))
        self.var_content_rules.set("")
        self.var_max_files.set(str(d_max_files))
        self.var_max_depth.set(str(d_max_depth))
        # 显示成 8.00 MB 而不是裸字节 8388608：parse_size_arg 能原样解析回来（已实测往返一致）
        self.var_max_total_size.set(
            "" if not d_max_total else self.core.human_size(d_max_total)
        )
        self.var_secret_scan.set(not bool(parser.get_default("no_secret_check")))
        self.var_secret_action.set(parser.get_default("secret_action") or "redact")
        self.var_line_numbers.set(bool(parser.get_default("line_numbers")))
        self.var_no_ai_summaryignore.set(
            bool(parser.get_default("no_ai_summaryignore"))
        )

        cwd = os.getcwd()
        # 双击 .pyw 时 CWD 往往是工具目录，默认留空，避免误汇总工具自身
        if os.path.normcase(os.path.abspath(cwd)) != os.path.normcase(str(APP_DIR)):
            self.var_directory.set(cwd)

    # ------------------------------------------------------------------
    # 文件选择
    # ------------------------------------------------------------------
    def _remember_directory(self, path):
        path = os.path.abspath(os.path.expanduser(str(path).strip()))
        if not os.path.isdir(path):
            return
        key = os.path.normcase(path)
        recent = [
            item
            for item in self._recent_directories
            if os.path.normcase(item) != key
        ]
        recent.insert(0, path)
        self._recent_directories = recent[:MAX_RECENT_DIRECTORIES]
        try:
            self.dir_combo.configure(values=self._recent_directories)
        except tk.TclError:
            pass
        save_recent_directories(self._recent_directories)

    def _on_recent_directory_selected(self, _event=None):
        path = self.var_directory.get().strip()
        if not path:
            return
        path = os.path.abspath(os.path.expanduser(path))
        if not os.path.isdir(path):
            messagebox.showwarning(
                "目录不存在",
                f"历史目录当前不可用：\n{path}\n\n请重新选择项目目录。",
                parent=self.root,
            )
            return
        self.var_directory.set(os.path.normpath(path))
        self._remember_directory(path)
        self._refresh_preview(select_tab=True)

    def _browse_directory(self):
        initial = self.var_directory.get().strip() or os.getcwd()
        chosen = filedialog.askdirectory(title="选择要汇总的项目目录", initialdir=initial)
        if chosen:
            chosen = os.path.normpath(chosen)
            self.var_directory.set(chosen)
            self._remember_directory(chosen)
            self._refresh_preview(select_tab=True)

    def _open_exclude_dirs_tab(self):
        self.tabs.select(self.exclude_tab)
        if (
            (self._exclude_dirty or self._exclude_needs_rescan)
            and not self._exclude_scanning
        ):
            self._refresh_exclude_tree()

    def _apply_agent_exclude_preset(self):
        """把常见 AI Agent 配置目录追加到「排除项」，保留已有规则且不重复。"""
        existing = split_exclude_tokens(self.var_exclude.get())
        seen = {self._normalize_exclude_token(token) for token in existing}
        added = []
        for token in AGENT_EXCLUDE_PRESET:
            key = self._normalize_exclude_token(token)
            if key not in seen:
                seen.add(key)
                added.append(token)
        if not added:
            self._set_status("预设中的 AI Agent 配置目录已全部在排除项中。", MUTED)
            return
        self.var_exclude.set(", ".join(existing + added))
        self._set_status(
            f"已追加 {len(added)} 个 AI Agent 配置目录到排除项。", SUCCESS
        )

    def _exclude_tab_is_active(self):
        try:
            return self.tabs.index("current") == self.tabs.index(self.exclude_tab)
        except tk.TclError:
            return False

    def _on_tab_changed(self, _event=None):
        if self.closed:
            return
        if (
            self._exclude_tab_is_active()
            and (self._exclude_dirty or self._exclude_needs_rescan)
            and not self._exclude_scanning
        ):
            self._refresh_exclude_tree()

    def _on_exclude_directory_changed(self, *_):
        if self.closed:
            return
        self._cancel_scheduled_exclude_refresh()
        self._invalidate_exclude_scan()
        self._exclude_dirty = True
        self._exclude_loaded = False
        self._exclude_truncated = False
        self._exclude_root_dir = None
        self._exclude_scanned_dir_rules = None
        self._exclude_needs_rescan = True
        self._exclude_dirs = []
        self._exclude_parent_of = {}
        self._exclude_children = {}
        self._exclude_counts = {}
        self._exclude_selected = set()
        self._exclude_visible_dirs = []
        self._set_exclude_placeholder("项目目录已变更，点击「刷新目录」重新扫描。")
        self.exclude_summary.set("项目目录已变更，点击「刷新目录」重新扫描。")
        self.exclude_summary_label.configure(fg=WARN)
        self.exclude_hint_label.configure(
            text="点击「刷新目录」后会重新扫描并统计子目录。", fg=MUTED
        )
        if self._exclude_tab_is_active():
            self._schedule_exclude_refresh(500)
        self._update_folder_button_state()
        self._update_tab_titles()

    def _cancel_exclude_text_refresh(self):
        if self._exclude_text_after_id is not None:
            try:
                self.root.after_cancel(self._exclude_text_after_id)
            except tk.TclError:
                pass
            self._exclude_text_after_id = None

    def _on_exclude_text_changed(self, *_):
        if self.closed or self._exclude_internal_update:
            return
        # 必须在调度前采样 _popup_applying：定时器触发时 finally 早已把它复位为 False
        if not self._popup_applying:
            self._exclude_pending_popup_sync = True
        self._cancel_exclude_text_refresh()
        try:
            self._exclude_text_after_id = self.root.after(
                220, self._run_exclude_text_changed
            )
        except tk.TclError:
            self._exclude_text_after_id = None

    def _run_exclude_text_changed(self):
        self._exclude_text_after_id = None
        sync_popup = self._exclude_pending_popup_sync
        self._exclude_pending_popup_sync = False
        if self.closed or self._exclude_internal_update:
            return
        if sync_popup and self._preview_popup is not None:
            # 用户在别处手动改了「排除项」：同步弹窗勾选状态，避免把已删除的规则写回
            self._sync_preview_popup_selection()
            self._populate_preview_popup()
        if self._exclude_scanning:
            self._exclude_stale_during_scan = True
            return
        if (
            self._exclude_loaded
            and not self._exclude_dirty
            and not self._exclude_truncated
        ):
            exclude_text = self.var_exclude.get()
            self._exclude_selected = self._derive_exclude_selected(exclude_text)
            self._refresh_exclude_states()
            # 目录规则一旦变化，展开的层级可能不同（新排除的目录不再展开，
            # 被取消排除的目录需要显示子目录），防抖后重新扫描一次；
            # 仅修改扩展名 / 通配符 / 文件名时不会触发扫描。
            rules_changed = (
                self._exclude_dir_rule_signature(exclude_text)
                != self._exclude_scanned_dir_rules
            )
            self._exclude_needs_rescan = rules_changed
            if rules_changed and self._exclude_tab_is_active():
                self._schedule_exclude_refresh(600, force=True)
            elif not rules_changed:
                self._cancel_scheduled_exclude_refresh()
            self._update_exclude_summary()

    def _on_exclude_filter_changed(self, *_):
        if self.closed:
            return
        if self._exclude_filter_after_id is not None:
            try:
                self.root.after_cancel(self._exclude_filter_after_id)
            except tk.TclError:
                pass
            self._exclude_filter_after_id = None

        def run():
            self._exclude_filter_after_id = None
            if (
                self.closed
                or not self._exclude_loaded
                or self._exclude_dirty
                or not self._exclude_dirs
            ):
                return
            self._populate_exclude_tree()

        try:
            self._exclude_filter_after_id = self.root.after(140, run)
        except tk.TclError:
            self._exclude_filter_after_id = None

    def _cancel_scheduled_exclude_refresh(self):
        if self._exclude_refresh_after_id is not None:
            try:
                self.root.after_cancel(self._exclude_refresh_after_id)
            except tk.TclError:
                pass
            self._exclude_refresh_after_id = None

    def _schedule_exclude_refresh(self, delay=500, force=False):
        self._cancel_scheduled_exclude_refresh()
        if self.closed:
            return

        def run():
            self._exclude_refresh_after_id = None
            if (
                not self.closed
                and self._exclude_tab_is_active()
                and (self._exclude_dirty or force or self._exclude_needs_rescan)
                and not self._exclude_scanning
            ):
                self._refresh_exclude_tree()

        try:
            self._exclude_refresh_after_id = self.root.after(delay, run)
        except tk.TclError:
            self._exclude_refresh_after_id = None

    def _invalidate_exclude_scan(self):
        self._exclude_generation += 1
        if self._exclude_scan_cancel is not None:
            self._exclude_scan_cancel.set()
            self._exclude_scan_cancel = None
        if self._exclude_poll_after_id is not None:
            try:
                self.root.after_cancel(self._exclude_poll_after_id)
            except tk.TclError:
                pass
            self._exclude_poll_after_id = None
        self._exclude_scanning = False

    def _set_exclude_placeholder(self, text):
        tree = self.exclude_tree
        tree.delete(*tree.get_children(""))
        tree.insert(
            "", "end", iid="__placeholder__", text=text,
            values=("", "", ""), tags=("placeholder",),
        )
        self._exclude_visible_dirs = []
        self._exclude_visible_set = set()
        self._exclude_loaded_dirs = set()

    def _refresh_exclude_tree(self):
        if self.closed:
            return
        self._cancel_scheduled_exclude_refresh()
        self._invalidate_exclude_scan()
        self._exclude_dirty = False
        self._exclude_needs_rescan = False
        self._exclude_loaded = False
        self._exclude_truncated = False
        raw_dir = self.var_directory.get().strip()
        error = None
        directory = None
        if not raw_dir:
            error = "请先选择项目目录。"
        else:
            directory = os.path.abspath(os.path.expanduser(raw_dir))
            if not os.path.isdir(directory):
                error = "项目目录不存在。"
        if error:
            self._exclude_root_dir = None
            self._exclude_scanned_dir_rules = None
            self._exclude_dirs = []
            self._exclude_parent_of = {}
            self._exclude_children = {}
            self._exclude_counts = {}
            self._exclude_selected = set()
            self.exclude_summary.set(error)
            self.exclude_summary_label.configure(fg=WARN)
            self.exclude_hint_label.configure(
                text="请先选择有效的项目目录。", fg=MUTED
            )
            self._set_exclude_placeholder(error)
            return

        self._exclude_root_dir = directory
        self._exclude_scanning = True
        self._exclude_scan_progress = 0
        self._exclude_stale_during_scan = False
        generation = self._exclude_generation
        cancel_event = threading.Event()
        self._exclude_scan_cancel = cancel_event
        exclude_text = self.var_exclude.get()
        self.exclude_summary.set("正在扫描目录并统计…")
        self.exclude_summary_label.configure(fg=MUTED)
        self.exclude_hint_label.configure(text=EXCLUDE_TAB_HINT, fg=MUTED)
        self._set_exclude_placeholder("正在扫描目录并统计…")
        worker = threading.Thread(
            target=self._exclude_scan_worker,
            args=(generation, directory, exclude_text, cancel_event),
            daemon=True,
        )
        worker.start()
        self._schedule_exclude_poll()

    def _exclude_scan_worker(self, generation, directory, exclude_text, cancel_event):
        def progress(count):
            self._exclude_scan_progress = count

        try:
            dirs, counts, truncated = scan_project_directories(
                self.core,
                directory,
                exclude_text,
                cancel_check=cancel_event.is_set,
                progress_cb=progress,
            )
            result = {
                "generation": generation,
                "root": directory,
                "dirs": dirs,
                "counts": counts,
                "truncated": truncated,
                "exclude_text": exclude_text,
                "error": None,
            }
        except ScanCancelled:
            result = {"generation": generation, "cancelled": True}
        except Exception as exc:
            result = {
                "generation": generation,
                "root": directory,
                "dirs": [],
                "counts": {},
                "truncated": False,
                "exclude_text": exclude_text,
                "error": str(exc),
            }
        try:
            self.queue.put(("exclude", result))
        except Exception:
            pass

    def _schedule_exclude_poll(self):
        if self.closed or not self._exclude_scanning:
            return
        try:
            self._exclude_poll_after_id = self.root.after(60, self._poll_exclude_scan)
        except tk.TclError:
            self._exclude_poll_after_id = None

    def _poll_exclude_scan(self):
        self._exclude_poll_after_id = None
        if self.closed or not self._exclude_scanning:
            return
        progress = self._exclude_scan_progress
        if progress:
            self.exclude_summary.set(
                f"正在扫描目录并统计… 已处理 {progress:,} 个目录"
            )
        self._schedule_exclude_poll()

    def _on_exclude_scan_done(self, payload):
        if self.closed or not self._exclude_scanning:
            return
        if payload.get("generation") != self._exclude_generation:
            return
        self._finish_exclude_scan(payload)

    def _finish_exclude_scan(self, result):
        self._exclude_scanning = False
        self._exclude_scan_cancel = None
        if self._exclude_poll_after_id is not None:
            try:
                self.root.after_cancel(self._exclude_poll_after_id)
            except tk.TclError:
                pass
            self._exclude_poll_after_id = None
        if result.get("cancelled"):
            return
        if result.get("error"):
            self._exclude_loaded = False
            self._exclude_dirty = True
            self._exclude_root_dir = None
            self._exclude_scanned_dir_rules = None
            self._exclude_dirs = []
            self._exclude_parent_of = {}
            self._exclude_children = {}
            self._exclude_counts = {}
            self._exclude_selected = set()
            self.exclude_summary.set("扫描目录失败：" + result["error"])
            self.exclude_summary_label.configure(fg=DANGER)
            self.exclude_hint_label.configure(
                text="请检查项目目录权限或稍后重试。", fg=MUTED
            )
            self._set_exclude_placeholder("扫描目录失败，请检查项目目录。")
            return

        self._exclude_root_dir = result["root"]
        self._exclude_dirs = result["dirs"]
        self._exclude_counts = result["counts"]
        self._exclude_truncated = bool(result["truncated"])
        self._exclude_parent_of = {}
        self._exclude_children = {}
        for rel in self._exclude_dirs:
            parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
            self._exclude_parent_of[rel] = parent
            self._exclude_children.setdefault(parent, []).append(rel)
        for children in self._exclude_children.values():
            children.sort(key=str.casefold)

        stale_text = (
            result.get("exclude_text") != self.var_exclude.get()
            or self._exclude_stale_during_scan
        )
        self._exclude_stale_during_scan = False

        if self._exclude_truncated:
            self._exclude_loaded = False
            self._exclude_dirty = False
            self._exclude_scanned_dir_rules = None
            self._exclude_selected = set()
            self.exclude_summary.set("目录过多，已停用点选")
            self.exclude_summary_label.configure(fg=WARN)
            self.exclude_hint_label.configure(
                text=(
                    f"目录数量超过 {EXCLUDE_PICK_MAX_DIRS:,} 个，无法完整列出；"
                    "为避免丢失未列出的排除规则，请直接在「排除项」中手动输入"
                    "（如 node_modules/）。"
                ),
                fg=WARN,
            )
            self._set_exclude_placeholder("目录过多，无法完整列出。")
            return

        if not self._exclude_dirs:
            self._exclude_loaded = False
            self._exclude_dirty = False
            self._exclude_scanned_dir_rules = None
            self._exclude_selected = set()
            self.exclude_summary.set("项目内没有子目录")
            self.exclude_summary_label.configure(fg=MUTED)
            self.exclude_hint_label.configure(text="现有排除项保持不变。", fg=MUTED)
            self._set_exclude_placeholder("项目内没有子目录。")
            return

        self._exclude_loaded = True
        self._exclude_truncated = False
        self._exclude_dirty = stale_text
        self._exclude_scanned_dir_rules = self._exclude_dir_rule_signature(
            result.get("exclude_text", "")
        )
        self._exclude_selected = self._derive_exclude_selected(self.var_exclude.get())
        self._populate_exclude_tree()
        self._update_exclude_summary()
        if stale_text:
            self.exclude_hint_label.configure(
                text="扫描期间排除项已变更，目录列表可能不完整，请点击「刷新目录」重新扫描。",
                fg=WARN,
            )
            if self._exclude_tab_is_active():
                self._schedule_exclude_refresh(300)
        else:
            self.exclude_hint_label.configure(text=EXCLUDE_TAB_HINT, fg=MUTED)

    def _exclude_dir_rule_signature(self, exclude_text):
        exclude_dirs, _, _ = self.core.parse_exclude(exclude_text)
        return tuple(sorted(exclude_dirs))

    def _derive_exclude_selected(self, exclude_text):
        exclude_dirs, _, _ = self.core.parse_exclude(exclude_text)
        selected = set()
        if not exclude_dirs or not self._exclude_root_dir:
            return selected
        for rel in self._exclude_dirs:
            if self._exclude_covered_by_ancestor(rel, selected):
                continue
            abs_path = os.path.join(self._exclude_root_dir, *rel.split("/"))
            if self.core.is_excluded(
                abs_path, True, self._exclude_root_dir, exclude_dirs, set(), set()
            ):
                selected.add(rel)
        return selected

    def _exclude_covered_by_ancestor(self, rel, selected=None):
        chosen = self._exclude_selected if selected is None else selected
        parent = self._exclude_parent_of.get(rel, "")
        while parent:
            if parent in chosen:
                return True
            parent = self._exclude_parent_of.get(parent, "")
        return False

    def _compute_exclude_state_maps(self):
        covered = {}
        for selected_rel in self._exclude_selected:
            covered[selected_rel] = "excluded"
            stack = [selected_rel]
            while stack:
                current = stack.pop()
                for child in self._exclude_children.get(current, []):
                    covered[child] = "blocked"
                    stack.append(child)
        partial = set()
        for selected_rel in self._exclude_selected:
            parent = self._exclude_parent_of.get(selected_rel, "")
            while parent and parent not in covered and parent not in partial:
                partial.add(parent)
                parent = self._exclude_parent_of.get(parent, "")
        return covered, partial

    def _exclude_row_display(self, rel, covered, partial):
        name = rel.rsplit("/", 1)[-1] + "/"
        files, subdirs = self._exclude_counts.get(rel, (None, None))
        files_text = "—" if files is None else f"{files:,}"
        subdirs_text = "—" if subdirs is None else f"{subdirs:,}"
        if rel in self._exclude_selected:
            text, state, tag = "☑ " + name, "已排除", "excluded"
        elif covered.get(rel) == "blocked":
            text, state, tag = "☑ " + name, "随上级排除", "blocked"
        elif rel in partial:
            text, state, tag = "⊟ " + name, "部分排除", "partial"
        else:
            text, state, tag = "☐ " + name, "未排除", "normal"
        return text, (files_text, subdirs_text, state), (tag,)

    def _exclude_root_state_text(self):
        if self._exclude_dirty:
            return "待刷新"
        if self._exclude_selected:
            return f"已排除 {len(self._exclude_selected):,} 个"
        return "未排除"

    def _populate_exclude_tree(self):
        tree = self.exclude_tree
        tree.delete(*tree.get_children(""))
        self._exclude_visible_dirs = []
        self._exclude_visible_set = set()
        self._exclude_loaded_dirs = set()
        if not self._exclude_dirs or not self._exclude_root_dir:
            return
        root_dir = self._exclude_root_dir
        root_name = os.path.basename(os.path.normpath(root_dir)) or root_dir
        if not root_name.endswith(("/", "\\")):
            root_name += "/"
        root_files, root_subdirs = self._exclude_counts.get("", (0, 0))
        root_iid = "__root__"
        tree.insert(
            "", "end", iid=root_iid, text=root_name,
            values=(f"{root_files:,}", f"{root_subdirs:,}", self._exclude_root_state_text()),
            open=True, tags=("folder",),
        )
        filter_text = self.exclude_filter_var.get().strip().casefold()
        visible = self._compute_visible_exclude_dirs(filter_text)
        self._exclude_visible_dirs = visible
        self._exclude_visible_set = set(visible)
        if filter_text and not visible:
            tree.insert(
                root_iid, "end", iid="__placeholder__", text="没有匹配的目录。",
                values=("", "", ""), tags=("placeholder",),
            )
            return
        self._exclude_covered, self._exclude_partial = self._compute_exclude_state_maps()
        self._load_exclude_dir("")

    def _exclude_has_visible_children(self, rel):
        visible_set = self._exclude_visible_set
        return any(
            child in visible_set
            for child in self._exclude_children.get(rel, [])
        )

    def _load_exclude_dir(self, rel):
        """按需插入目录节点的直接子目录，避免大项目一次性灌满 Treeview。"""
        if rel in self._exclude_loaded_dirs:
            return
        tree = self.exclude_tree
        parent_iid = "__root__" if rel == "" else "d:" + rel
        if not tree.exists(parent_iid):
            return
        placeholder = "p:" + rel
        if tree.exists(placeholder):
            try:
                tree.delete(placeholder)
            except tk.TclError:
                pass
        filter_text = self.exclude_filter_var.get().strip().casefold()
        visible_set = self._exclude_visible_set
        for child in self._exclude_children.get(rel, []):
            if child not in visible_set:
                continue
            text, values, tags = self._exclude_row_display(
                child, self._exclude_covered, self._exclude_partial
            )
            want_open = bool(filter_text) or child.count("/") < 1
            iid = "d:" + child
            tree.insert(
                parent_iid, "end", iid=iid, text=text,
                values=values, open=want_open, tags=tags,
            )
            if self._exclude_has_visible_children(child):
                if want_open:
                    self._load_exclude_dir(child)
                else:
                    tree.insert(
                        iid, "end", iid="p:" + child, text="",
                        values=("", "", ""), tags=("placeholder",),
                    )
        self._exclude_loaded_dirs.add(rel)

    def _on_exclude_tree_open(self, _event=None):
        iid = self.exclude_tree.focus()
        if iid and iid.startswith("d:"):
            self._load_exclude_dir(iid[2:])

    def _compute_visible_exclude_dirs(self, filter_text):
        if not filter_text:
            return list(self._exclude_dirs)
        visible = set()
        for rel in self._exclude_dirs:
            if filter_text not in rel.casefold():
                continue
            current = rel
            while current and current not in visible:
                visible.add(current)
                current = self._exclude_parent_of.get(current, "")
        return [rel for rel in self._exclude_dirs if rel in visible]

    def _refresh_exclude_states(self):
        if not self._exclude_dirs:
            return
        covered, partial = self._compute_exclude_state_maps()
        self._exclude_covered = covered
        self._exclude_partial = partial
        for rel in self._exclude_visible_dirs:
            iid = "d:" + rel
            if not self.exclude_tree.exists(iid):
                continue
            text, values, tags = self._exclude_row_display(rel, covered, partial)
            try:
                self.exclude_tree.item(iid, text=text, values=values, tags=tags)
            except tk.TclError:
                pass
        if self.exclude_tree.exists("__root__"):
            root_files, root_subdirs = self._exclude_counts.get("", (0, 0))
            try:
                self.exclude_tree.item(
                    "__root__",
                    values=(f"{root_files:,}", f"{root_subdirs:,}", self._exclude_root_state_text()),
                )
            except tk.TclError:
                pass

    def _update_exclude_summary(self):
        root_files, root_subdirs = self._exclude_counts.get("", (0, 0))
        summary = (
            f"目录 {root_subdirs:,} · 文件 {root_files:,} · "
            f"已排除 {len(self._exclude_selected):,} 个"
        )
        if self._exclude_dirty:
            self.exclude_summary.set(summary + "（待刷新）")
            self.exclude_summary_label.configure(fg=WARN)
        else:
            self.exclude_summary.set(summary)
            self.exclude_summary_label.configure(
                fg=WARN if self._exclude_selected else MUTED
            )
        self._update_tab_titles()

    def _apply_exclude_selection(self):
        new_text = merge_exclude_text(
            self.core, self.var_exclude.get(), self._exclude_selected
        )
        self._cancel_exclude_text_refresh()
        self._exclude_pending_popup_sync = False
        self._exclude_internal_update = True
        try:
            self.var_exclude.set(new_text)
        finally:
            self._exclude_internal_update = False
        self._refresh_exclude_states()
        self._update_exclude_summary()
        self.exclude_hint_label.configure(text=EXCLUDE_TAB_HINT, fg=MUTED)
        if self._preview_popup is not None:
            # 「排除目录」标签页改了规则：同步放大窗口的勾选状态
            self._sync_preview_popup_selection()
            self._populate_preview_popup()

    def _clear_exclude_selection(self):
        if not self._exclude_loaded or self._exclude_scanning or self._exclude_dirty:
            self.exclude_hint_label.configure(
                text="目录列表尚未就绪，请先点击「刷新目录」重新扫描。", fg=WARN
            )
            return
        if self._exclude_truncated or not self._exclude_selected:
            return
        self._exclude_selected = set()
        self._apply_exclude_selection()

    def _toggle_exclude_dir(self, rel):
        if rel not in self._exclude_parent_of:
            return
        if not self._exclude_loaded or self._exclude_scanning or self._exclude_dirty:
            self.exclude_hint_label.configure(
                text="目录列表尚未就绪，请先点击「刷新目录」重新扫描。", fg=WARN
            )
            return
        if self._exclude_truncated:
            return
        if self._exclude_covered_by_ancestor(rel):
            self.exclude_hint_label.configure(
                text="该目录已随上级目录一起排除；如需单独调整，请先取消上级目录。",
                fg=WARN,
            )
            return
        if rel in self._exclude_selected:
            self._exclude_selected.remove(rel)
        else:
            prefix = rel + "/"
            self._exclude_selected = {
                chosen
                for chosen in self._exclude_selected
                if not chosen.startswith(prefix)
            }
            self._exclude_selected.add(rel)
        self._apply_exclude_selection()

    def _on_exclude_tree_click(self, event):
        region = self.exclude_tree.identify_region(event.x, event.y)
        if region in ("heading", "separator"):
            return None
        iid = self.exclude_tree.identify_row(event.y)
        if region == "indicator":
            if iid and iid.startswith("d:"):
                rel = iid[2:]
                try:
                    opened = bool(self.exclude_tree.item(iid, "open"))
                    if not opened:
                        self._load_exclude_dir(rel)
                    self.exclude_tree.item(iid, open=not opened)
                except tk.TclError:
                    pass
                return "break"
            return None
        if not iid or not iid.startswith("d:"):
            return None
        self.exclude_tree.focus(iid)
        self.exclude_tree.selection_set(iid)
        self._toggle_exclude_dir(iid[2:])
        return "break"

    def _on_exclude_tree_space(self, _event=None):
        iid = self.exclude_tree.focus()
        if iid and iid.startswith("d:"):
            self._toggle_exclude_dir(iid[2:])
            return "break"
        return None

    def _expand_exclude_all(self):
        tree = self.exclude_tree
        if tree.exists("__root__"):
            tree.item("__root__", open=True)
        if not self._exclude_visible_dirs:
            return
        self._load_exclude_dir("")
        for rel in self._exclude_visible_dirs:
            parent = self._exclude_parent_of.get(rel, "")
            if parent:
                self._load_exclude_dir(parent)
            iid = "d:" + rel
            if not tree.exists(iid):
                continue
            self._load_exclude_dir(rel)
            try:
                tree.item(iid, open=True)
            except tk.TclError:
                pass

    def _collapse_exclude_all(self):
        for rel in self._exclude_visible_dirs:
            iid = "d:" + rel
            if self.exclude_tree.exists(iid):
                try:
                    self.exclude_tree.item(iid, open=False)
                except tk.TclError:
                    pass

    def _browse_output(self):
        try:
            fmt = self.var_format.get().strip() or "markdown"
            specs = {
                "markdown": (
                    ".md",
                    [("Markdown", "*.md *.markdown"), ("Text", "*.txt"), ("All files", "*.*")],
                ),
                "xml": (".xml", [("XML", "*.xml"), ("All files", "*.*")]),
                "json": (".json", [("JSON", "*.json"), ("All files", "*.*")]),
            }
            default_ext, filetypes = specs.get(fmt, specs["markdown"])
            current_name = os.path.basename(self.var_output.get().strip() or "")
            if not current_name or current_name.lower() == "summary.txt":
                initial_name = "summary" + default_ext
            elif not current_name.lower().endswith(default_ext):
                initial_name = os.path.splitext(current_name)[0] + default_ext
            else:
                initial_name = current_name

            directory = self.var_directory.get().strip()
            initial = directory if directory and os.path.isdir(directory) else os.getcwd()
            chosen = filedialog.asksaveasfilename(
                title="选择 summary 输出位置",
                initialdir=initial,
                initialfile=initial_name,
                defaultextension=default_ext,
                filetypes=filetypes,
            )
            if chosen:
                self.var_output.set(os.path.normpath(chosen))
        except tk.TclError:
            pass

    # ------------------------------------------------------------------
    # 参数收集与运行
    # ------------------------------------------------------------------
    def _collect_argv(self):
        raw_directory = self.var_directory.get().strip()
        if not raw_directory:
            raise ValueError("请先选择项目目录。")
        directory = os.path.abspath(os.path.expanduser(raw_directory))
        if not os.path.isdir(directory):
            raise ValueError("请选择一个存在的项目目录。")

        extensions = self.var_extensions.get().strip()
        if not extensions:
            raise ValueError("扩展名不能为空。")

        raw_output = self.var_output.get().strip()
        if raw_output == "-":
            raise ValueError(
                "输出路径 '-'（stdout）仅支持命令行；图形界面请填写输出文件名，"
                "或勾选「仅复制到剪贴板」。"
            )
        output = raw_output or "summary.txt"
        output = os.path.expanduser(output)
        if not os.path.isabs(output):
            output = os.path.join(directory, output)
        output = os.path.abspath(output)

        try:
            threshold = float(self.var_threshold.get().strip())
        except ValueError:
            raise ValueError("相似度阈值必须是 0 到 1 之间的数字。")
        if not (0 < threshold <= 1):
            raise ValueError("相似度阈值必须在 0 和 1 之间（不含 0）。")

        try:
            max_read = int(self.var_max_read.get().strip() or "0")
            max_sim = int(self.var_max_sim.get().strip() or "0")
            token_budget = int(self.var_token_budget.get().strip() or "0")
            max_files = int(self.var_max_files.get().strip() or "0")
            max_depth = int(self.var_max_depth.get().strip() or "0")
            include_log = int(self.var_include_log.get().strip() or "0")
        except ValueError as exc:
            raise ValueError(
                "单文件读取上限 / 相似度文件上限 / Token 预算 / "
                "最多文件数 / 目录层级上限 / git log 条数必须是整数。"
            ) from exc
        if max_read < 0 or max_sim < 0:
            raise ValueError("大小上限不能为负数。")
        if token_budget < 0:
            raise ValueError("Token 预算不能为负数（0 表示不限）。")
        if max_files < 0:
            raise ValueError("最多写入文件数不能为负数（0 表示不限）。")
        if max_depth < 0:
            raise ValueError("目录层级上限不能为负数（0 表示不限）。")
        if include_log < 0:
            raise ValueError("git log 条数不能为负数。")

        fmt = self.var_format.get().strip() or "markdown"
        if fmt not in ("markdown", "xml", "json"):
            raise ValueError("输出格式必须是 markdown / xml / json。")

        token_encoding = self.var_token_encoding.get().strip() or "cl100k_base"
        if token_encoding not in ("cl100k_base", "o200k_base", "p50k_base"):
            raise ValueError("Token 编码必须是 cl100k_base / o200k_base / p50k_base。")

        clipboard_only = bool(self.var_clipboard_only.get())
        split_raw = self.var_split_size.get().strip()
        split_size = 0
        if split_raw:
            try:
                split_size = self.core.parse_size_arg(split_raw)
            except Exception as exc:
                raise ValueError(f"分卷大小无效：{exc}")
            if split_size and fmt != "markdown":
                raise ValueError("分卷仅支持 markdown 输出格式。")
            if split_size and clipboard_only:
                raise ValueError("分卷不能与「仅复制到剪贴板」同时使用。")

        max_total_raw = self.var_max_total_size.get().strip()
        max_total = 0
        if max_total_raw:
            try:
                max_total = self.core.parse_size_arg(max_total_raw)
            except Exception as exc:
                raise ValueError(f"正文总大小上限无效：{exc}")

        content_rules = self.var_content_rules.get().strip()
        if content_rules:
            try:
                self.core.parse_content_rules(content_rules)
            except ValueError as exc:
                raise ValueError(f"内容规则无效：{exc}")

        secret_scan = bool(self.var_secret_scan.get())
        secret_action = self.var_secret_action.get().strip() or "redact"
        if secret_action not in ("warn", "redact", "exclude"):
            raise ValueError("敏感信息处理动作必须是 warn / redact / exclude。")

        changed_only = bool(self.var_changed_only.get())
        changed_base = self.var_changed_base.get().strip()
        include_diff = bool(self.var_include_diff.get())

        # 逐项与 argparse 默认值比对：只有用户真正改过的参数才传给核心。
        # 否则 GUI 会把 .ai-summary.json 里的 output / extensions / exclude / simplify /
        # 阈值 / 读取上限统统按"命令行优先级"覆盖掉，项目配置永远不生效。
        d = self._defaults
        d_output = d["output"]
        d_extensions = d["extensions"]
        d_exclude = d["exclude"]
        d_simplify = d["simplify"]
        d_threshold = d["threshold"]
        d_max_read = d["max_read"]
        d_max_sim = d["max_sim"]
        d_max_files = d["max_files"]
        d_max_depth = d["max_depth"]
        d_max_total = d["max_total"]

        argv = ["-d", directory, "--no-color"]

        if os.path.normcase(output) != os.path.normcase(
            os.path.abspath(os.path.join(directory, d_output))
        ):
            argv += ["-o", output]
        if extensions != d_extensions:
            argv += ["-e", extensions]
        exclude_text = self.var_exclude.get().strip()
        if exclude_text != d_exclude:
            argv += ["-x", exclude_text]
        simplify = self.var_simplify.get().strip() or "none"
        if simplify != d_simplify:
            argv += ["--simplify", simplify]
        if abs(threshold - d_threshold) > 1e-9:
            argv += ["--similarity-threshold", f"{threshold:g}"]
        if max_read != d_max_read:
            argv += ["--max-read-size", str(max_read)]
        if max_sim != d_max_sim:
            argv += ["--max-sim-size", str(max_sim)]

        if fmt != "markdown":
            argv += ["--format", fmt]
        if token_budget:
            argv += ["--token-budget", str(token_budget)]
        if token_encoding != "cl100k_base":
            argv += ["--token-encoding", token_encoding]
        if split_size:
            argv += ["--split-size", str(split_size)]
        if content_rules:
            argv += ["--content-rules", content_rules]
        # 0 / 留空 = 不限，必须显式传 0；旧写法 if max_files: 会让核心静默回落到 400 个 / 8MB
        if max_files != d_max_files:
            argv += ["--max-files", str(max_files)]
        if max_total != d_max_total:
            argv += ["--max-total-size", str(max_total)]
        if max_depth != d_max_depth:
            argv += ["--max-depth", str(max_depth)]
        if not secret_scan:
            argv.append("--no-secret-check")
        elif secret_action != "redact":
            argv += ["--secret-action", secret_action]
        if self.var_line_numbers.get():
            argv.append("--line-numbers")

        if changed_only:
            if changed_base:
                argv += ["--changed-only", changed_base]
            else:
                argv.append("--changed-only")
        if include_diff:
            argv.append("--include-diff")
            # 仅勾选「包含 git diff」时也要把界面里的基准 ref 传给核心
            if changed_base:
                argv += ["--git-base", changed_base]
        if include_log:
            argv += ["--include-log", str(include_log)]

        instruction_text = self.txt_instructions.get("1.0", "end-1c").strip()
        if instruction_text:
            argv += ["--instruction-text", instruction_text]

        templates = self.var_templates.get().strip()
        if templates:
            argv += ["--template-dirs", templates]
        if self.var_metadata.get():
            argv.append("--metadata")
        if self.var_no_gitignore.get():
            argv.append("--no-gitignore")
        if self.var_no_ai_summaryignore.get():
            argv.append("--no-ai-summaryignore")
        if clipboard_only:
            argv.append("--clipboard-only")
        elif self.var_no_clipboard.get():
            argv.append("--no-clipboard")
        if self.var_verbose.get():
            argv.append("--verbose")

        return argv, output, clipboard_only

    def _start(self):
        if self.running:
            return
        try:
            bundle = self._collect_argv()
            state = self._effective_state(bundle)
        except ValueError as exc:
            messagebox.showerror("参数有误", str(exc), parent=self.root)
            self._refresh_config_hint()
            return
        argv, output, clipboard_only = bundle
        clipboard_only = state["clipboard_only"]
        output = state["output"]
        effective_args = state["args"]
        if state.get("stdout_mode") and not clipboard_only:
            self._update_config_hint(state)
            messagebox.showerror(
                "不支持的输出方式",
                "当前生效配置的输出路径为 '-'（stdout），图形界面不支持标准输出模式。\n"
                "请在输出路径中填写文件名，或勾选「仅复制到剪贴板」。",
                parent=self.root,
            )
            return
        self._update_config_hint(state)

        conflict = False
        conflict_output = output
        if not clipboard_only:
            try:
                conflict, _root_dir, conflict_output = self.core.output_source_conflict(
                    effective_args
                )
            except Exception:
                conflict = False
        if conflict:
            proceed = messagebox.askyesno(
                "输出路径指向源文件",
                "输出路径指向会被扫描的源文件：\n\n"
                f"{conflict_output}\n\n"
                "继续会把该源文件替换成 summary（旧文件仍会先备份为 .bak）。\n"
                "确定要强制覆盖吗？\n\n"
                "选择「否」将中止；建议改用「另存为…」设置 summary.txt 等输出名。",
                icon="warning",
                parent=self.root,
                default=messagebox.NO,
            )
            if not proceed:
                self._set_status("已取消：输出路径指向源文件。", WARN)
                return
            if not getattr(effective_args, "force_overwrite_source", False):
                argv = list(argv) + ["--force-overwrite-source"]

        self._remember_directory(self.var_directory.get().strip())
        self.running = True
        self.last_output = None if clipboard_only else output
        self.started_at = time.monotonic()
        self._clear_log()
        self._append(f"$ python summarize_text_forAI.py {' '.join(self._quote(a) for a in argv)}\n\n")
        self._set_status("正在运行…", ACCENT)
        self._update_tab_titles()
        self.tabs.select(self.log_tab)
        self.btn_run.configure(state="disabled")
        self.btn_open.configure(state="disabled")
        self.btn_folder.configure(state="disabled")
        self._progress_start()

        worker = threading.Thread(
            target=self._worker, args=(argv, output, clipboard_only), daemon=True
        )
        worker.start()

    def _worker(self, argv, output, clipboard_only):
        rc = 1
        error = None
        writer = QueueWriter(self.queue)
        try:
            with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
                try:
                    rc = self.core.main(argv)
                finally:
                    self.core.clear_active_progress()
                    writer.flush()
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 1
        except BaseException:
            error = traceback.format_exc()
            rc = 1

        self.queue.put(
            (
                "done",
                {
                    "rc": rc,
                    "output": output,
                    "clipboard_only": clipboard_only,
                    "error": error,
                    "elapsed": time.monotonic() - self.started_at,
                },
            )
        )

    def _on_done(self, result):
        self.running = False
        self._progress_stop()
        self.btn_run.configure(state="normal")
        self._update_tab_titles()
        rc = result["rc"]
        output = result["output"]
        elapsed = result["elapsed"]

        if result.get("error"):
            self._append("\n" + result["error"], "error")

        clipboard_only = result.get("clipboard_only", False)
        exists = bool(output) and os.path.isfile(output) and not clipboard_only
        if exists:
            self.btn_open.configure(state="normal")
        else:
            self.btn_open.configure(state="disabled")
        self._update_folder_button_state()

        if rc == 0 and clipboard_only:
            self._set_status(f"已复制剪贴板（未写文件），用时 {elapsed:.1f}s", SUCCESS)
            self._append("\n完成：已复制到剪贴板，未写入文件。\n", "ok")
        elif rc == 0 and exists:
            self._set_status(f"完成，用时 {elapsed:.1f}s", SUCCESS)
            self._append(f"\n完成：{output}\n", "ok")
        elif rc == 3 and (exists or clipboard_only):
            self._set_status(
                f"已生成，但 Token 预算超限（退出码 3），用时 {elapsed:.1f}s",
                WARN,
            )
            self._append(
                "\n输出已生成，但 Estimated tokens 超过 --token-budget。"
                "可减小项目范围、启用精简或拆分内容后重试。\n",
                "warn",
            )
            messagebox.showwarning(
                "Token 预算超限",
                "summary 已生成，但 Token 数量超过预算。\n"
                "请查看日志中的 Token budget 与热点信息。",
                parent=self.root,
            )
        elif rc == 0:
            self._set_status("命令结束，但未找到输出文件", WARN)
            self._append("\n命令结束，但未找到输出文件，请检查日志。\n", "warn")
        elif rc == 2:
            self._set_status(f"失败（退出码 2），用时 {elapsed:.1f}s", DANGER)
            self._append(
                "\n失败，退出码 2（环境/IO 错误，或输出路径指向源文件被拒绝）。\n",
                "error",
            )
            messagebox.showerror(
                "生成失败",
                "任务未成功完成（退出码 2）。\n"
                "常见原因：输出路径指向会被扫描的源文件而被拒绝覆盖、Git 信息读取失败、"
                "配置文件非法或目录不存在。\n请查看日志区的错误信息。",
                parent=self.root,
            )
        else:
            self._set_status(f"失败（退出码 {rc}）", DANGER)
            self._append(f"\n失败，退出码 {rc}。\n", "error")
            messagebox.showerror(
                "生成失败",
                "任务未成功完成，请查看日志区的错误信息。",
                parent=self.root,
            )

    # ------------------------------------------------------------------
    # 日志与按钮
    # ------------------------------------------------------------------
    def _quote(self, text):
        return f'"{text}"' if any(ch.isspace() for ch in text) else text

    def _classify_log_tag(self, text):
        tag = None
        for raw in str(text).splitlines():
            stripped = raw.strip()
            if not stripped:
                continue
            lowered = stripped.lower()
            if (
                stripped.startswith("✗")
                or stripped.startswith("Traceback")
                or stripped.startswith("ERROR")
                or stripped.startswith("Error:")
                or lowered.startswith("error:")
                or stripped.startswith("错误")
            ):
                return "error"
            if tag is None:
                if (
                    stripped.startswith("! ")
                    or stripped.startswith("WARN")
                    or stripped.startswith("Warning:")
                    or stripped.startswith("警告")
                ):
                    tag = "warn"
                elif stripped.startswith("✓") or stripped.startswith("OK"):
                    tag = "ok"
        return tag

    def _append(self, text, tag=None):
        if text:
            self._append_batch([(text, tag)])

    def _append_batch(self, items):
        if not items:
            return
        merged = []
        for text, tag in items:
            clean = ANSI_RE.sub("", text) if "\x1b" in text else text
            if not clean:
                continue
            if merged and merged[-1][1] == tag:
                merged[-1][0].append(clean)
            else:
                merged.append([[clean], tag])
        if not merged:
            return
        try:
            near_bottom = self.log.yview()[1] >= 0.999
        except tk.TclError:
            near_bottom = True
        self.log.configure(state="normal")
        for parts, tag in merged:
            chunk = "".join(parts)
            if tag:
                self.log.insert("end", chunk, tag)
            else:
                self.log.insert("end", chunk)
        total_lines = int(self.log.index("end-1c").split(".")[0])
        if total_lines > MAX_LOG_LINES:
            excess = total_lines - MAX_LOG_LINES
            self.log.delete("1.0", f"{excess + 1}.0")
        if near_bottom:
            self.log.see("end")
        self.log.configure(state="disabled")

    def _clear_log(self):
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")

    def _copy_log(self):
        try:
            content = self.log.get("1.0", "end-1c")
            if not content:
                self._set_status("日志为空，没有可复制的内容", MUTED)
                return
            self.root.clipboard_clear()
            self.root.clipboard_append(content)
            self.root.update_idletasks()
            self._set_status("已复制日志到剪贴板", SUCCESS)
        except tk.TclError as exc:
            messagebox.showerror("复制失败", str(exc), parent=self.root)

    def _poll_queue(self):
        out_batch = []
        processed = 0
        more_pending = False
        try:
            # 单次 UI tick 最多消费 250 条，避免 --verbose 扫描数千文件时
            # 在 while True 里连续 configure/insert 上万次把界面卡死。
            while processed < 250:
                kind, payload = self.queue.get_nowait()
                processed += 1
                if kind == "out":
                    out_batch.append((payload, self._classify_log_tag(payload)))
                else:
                    if out_batch:
                        self._append_batch(out_batch)
                        out_batch.clear()
                    if kind == "done":
                        self._on_done(payload)
                    elif kind == "preview":
                        self._on_preview_done(payload)
                    elif kind == "smart":
                        self._on_smart_analyzed(payload)
                    elif kind == "exclude":
                        self._on_exclude_scan_done(payload)
            more_pending = not self.queue.empty()
        except queue.Empty:
            pass
        if out_batch:
            self._append_batch(out_batch)
        if not self.closed:
            self.root.after(15 if more_pending else 80, self._poll_queue)

    def _open_output(self):
        path = self.last_output
        if not path or not os.path.isfile(path):
            messagebox.showinfo("提示", "还没有可打开的 summary 文件。", parent=self.root)
            return
        try:
            open_path(path)
        except Exception as exc:
            messagebox.showerror("打开失败", str(exc), parent=self.root)

    def _open_folder(self):
        path = self.last_output
        folder = os.path.dirname(path) if path else self.var_directory.get().strip()
        if not folder or not os.path.isdir(folder):
            messagebox.showinfo("提示", "还没有可打开的目录。", parent=self.root)
            return
        try:
            open_path(folder)
        except Exception as exc:
            messagebox.showerror("打开失败", str(exc), parent=self.root)

    def _on_close(self):
        if self.running:
            if not messagebox.askyesno(
                "任务进行中",
                "summary 仍在生成，确定要退出吗？\n（已写入的旧文件不会受影响）",
                parent=self.root,
            ):
                return
        self.closed = True
        try:
            _ToolTip._hide()
        except Exception:
            pass
        try:
            self._close_smart_dialog()
        except Exception:
            pass
        self._cancel_scheduled_exclude_refresh()
        if self._exclude_scan_cancel is not None:
            self._exclude_scan_cancel.set()
            self._exclude_scan_cancel = None
        for attr in (
            "_exclude_poll_after_id",
            "_exclude_filter_after_id",
            "_exclude_text_after_id",
            "_popup_filter_after_id",
            "_config_hint_after_id",
        ):
            after_id = getattr(self, attr, None)
            if after_id is not None:
                try:
                    self.root.after_cancel(after_id)
                except tk.TclError:
                    pass
                setattr(self, attr, None)
        self.root.destroy()


def main():
    enable_dpi_awareness()

    try:
        core = load_core()
    except Exception:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(
            "无法启动",
            "无法加载 summarize_text_forAI.py：\n\n"
            + traceback.format_exc()
            + "\n请确认两个文件位于同一目录。",
            parent=root,
        )
        root.destroy()
        return 1

    root = tk.Tk()
    SummaryGUI(root, core)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
