# -*- coding: utf-8 -*-
"""
gui.py —— MC-OSM-Generator 桌面客户端（HUD 重构版 / CustomTkinter）

布局
    1280x800，深空灰底 + 青紫点缀
    左 30%  控制面板（CTkTabview：基础配置 / 高级生成 / 关于）+ 底部渐变主按钮
    右 70%  实时日志 + 批量任务队列 + 预览区

工程约束
    · 生成跑在 threading.Thread，回调只往 queue 里塞字符串，主线程 after 轮询；
    · 日志最多保留 5000 行，超出从头裁掉；
    · 每次生成前释放旧 CTkImage，避免 PIL 图像越积越多；
    · 关闭窗口时若仍在生成，先弹确认；
    · 异常写 crash_log.txt，并弹红色提示。

运行
    pip install customtkinter pillow psutil
    python gui.py
"""

import gc
import json
import os
import platform
import queue
import re
import subprocess
import tempfile
import threading
import time
import traceback
import urllib.request
import webbrowser

import customtkinter as ctk
import tkinter as tk
from tkinter import filedialog, messagebox

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None

try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None

import core

# ---------------------------------------------------------------- 常量

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
QUEUE_PATH = os.path.join(APP_DIR, "task_queue.json")
CRASH_LOG = os.path.join(APP_DIR, "crash_log.txt")

GITHUB_URL = "https://github.com/cyrus8765/MC-OSM-Generator"
PROJECT_NAME = "MC-OSM-Generator"
VERSION = "v1.6 · INCREMENTAL"
CURRENT_VERSION = "1.6.0"
RELEASE_API = "https://api.github.com/repos/cyrus8765/MC-OSM-Generator/releases/latest"

BG = "#0b0f17"
PANEL = "#111827"
PANEL_2 = "#0d1420"
CARD = "#0a1120"
CYAN = "#22e6ff"
VIOLET = "#a855f7"
TEXT = "#dbe7f3"
DIM = "#8ea7c4"
GREEN = "#54ff9f"

MAX_LOG_LINES = 5000
LOG_TRIM_LINES = 1000


def _default_save_path():
    if platform.system() == "Windows":
        base = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), ".minecraft", "saves")
    elif platform.system() == "Darwin":
        base = os.path.join(os.path.expanduser("~"), "Library", "Application Support", "minecraft", "saves")
    else:
        base = os.path.join(os.path.expanduser("~"), ".minecraft", "saves")
    return os.path.join(base, "OSMWorld")


def default_config():
    return {
        "save_path": _default_save_path(),
        "world_name": "OSM World",
        "map_size": "128",
        "use_osm": True,
        "fit_existing": False,
        "use_cache": True,
        "heightmap_path": "",
        "schematic": False,
        "bridge_on": True,
        "metro_on": True,
        "tree_on": True,
        "incremental": False,
        "geojson_path": "",
        "local_osm_path": "",
        "palette_path": "",
        "workers": "1",
        "south": "47.3720",
        "west": "8.5380",
        "north": "47.3760",
        "east": "8.5420",
    }


# ---------------------------------------------------------------- 配置

class ConfigManager:
    """config.json 的读写与默认值合并。"""

    def __init__(self, path=CONFIG_PATH):
        self.path = path

    def load(self):
        data = default_config()
        if os.path.exists(self.path):
            try:
                with open(self.path, "r", encoding="utf-8") as fp:
                    saved = json.load(fp)
                if isinstance(saved, dict):
                    for k in data:
                        if k in saved:
                            data[k] = saved[k]
            except Exception:
                pass
        return data

    def save(self, data):
        try:
            with open(self.path, "w", encoding="utf-8") as fp:
                json.dump(data, fp, ensure_ascii=False, indent=2)
            return True
        except Exception:
            return False

    def reset(self):
        try:
            if os.path.exists(self.path):
                os.remove(self.path)
        except Exception:
            pass
        return default_config()


# ---------------------------------------------------------------- 渐变按钮

class GradientButton(tk.Canvas):
    """青 → 紫横向渐变的圆角主按钮（CTkButton 不支持渐变，这里用 Canvas 画）。"""

    def __init__(self, master, text, command, height=66, **kw):
        super().__init__(master, height=height, bd=0, highlightthickness=0,
                         bg=kw.pop("bg", PANEL), cursor="hand2")
        self._text = text
        self._command = command
        self._enabled = True
        self._hover = False
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Button-1>", self._on_click)
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)

    def set_enabled(self, enabled, text=None):
        self._enabled = bool(enabled)
        if text is not None:
            self._text = text
        self.configure(cursor="hand2" if enabled else "arrow")
        self._draw()

    def _on_click(self, _event):
        if self._enabled and self._command:
            self._command()

    def _on_enter(self, _event):
        self._hover = True
        self._draw()

    def _on_leave(self, _event):
        self._hover = False
        self._draw()

    def _rounded(self, x0, y0, x1, y1, r, **kw):
        pts = [
            x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r,
            x1, y1 - r, x1, y1, x1 - r, y1, x0 + r, y1,
            x0, y1, x0, y1 - r, x0, y0 + r, x0, y0,
        ]
        return self.create_polygon(pts, smooth=True, **kw)

    def _draw(self):
        self.delete("all")
        w = max(self.winfo_width(), 40)
        h = max(self.winfo_height(), 40)
        r = 14
        if not self._enabled:
            c1, c2, fg = "#2a3344", "#333d4f", "#8b9bb0"
        elif self._hover:
            c1, c2, fg = "#67f2ff", "#c084fc", "#031018"
        else:
            c1, c2, fg = CYAN, VIOLET, "#031018"

        steps = max(24, w // 8)
        for i in range(steps):
            x0 = w * i / steps
            x1 = w * (i + 1) / steps + 1
            t = i / max(1, steps - 1)
            color = "#%02x%02x%02x" % (
                int(int(c1[1:3], 16) * (1 - t) + int(c2[1:3], 16) * t),
                int(int(c1[3:5], 16) * (1 - t) + int(c2[3:5], 16) * t),
                int(int(c1[5:7], 16) * (1 - t) + int(c2[5:7], 16) * t),
            )
            if i == 0 or i == steps - 1:
                self._rounded(x0, 2, x1, h - 2, r, fill=color, outline="")
            else:
                self.create_rectangle(x0, 2, x1, h - 2, fill=color, outline="")
        self.create_text(w / 2, h / 2, text=self._text, fill=fg,
                         font=("Microsoft YaHei UI", 17, "bold"))


class ToolTip:
    """轻量悬浮提示：不引入额外依赖，绑定任意 Tk / CTk 控件。"""

    def __init__(self, widget, text, delay=450):
        self.widget = widget
        self.text = str(text)
        self.delay = delay
        self.tip = None
        self._after_id = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _event=None):
        self._cancel()
        self._after_id = self.widget.after(self.delay, self._show)

    def _cancel(self):
        if self._after_id:
            try:
                self.widget.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None

    def _show(self):
        if self.tip is not None:
            return
        try:
            x = self.widget.winfo_rootx() + 16
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 8
            self.tip = tk.Toplevel(self.widget)
            self.tip.wm_overrideredirect(True)
            self.tip.wm_geometry("+%d+%d" % (x, y))
            tk.Label(self.tip, text=self.text, justify="left", wraplength=300,
                     bg="#111827", fg="#dbe7f3", relief="solid", bd=1,
                     padx=10, pady=7, font=("Microsoft YaHei UI", 9)
                     ).pack()
        except Exception:
            self.tip = None

    def _hide(self, _event=None):
        self._cancel()
        if self.tip is not None:
            try:
                self.tip.destroy()
            except Exception:
                pass
            self.tip = None


def _version_tuple(value):
    nums = re.findall(r"\d+", str(value or ""))
    return tuple(int(n) for n in nums[:3]) or (0,)


# ---------------------------------------------------------------- 主界面

class App(ctk.CTk):

    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("dark-blue")

        self.title("%s · %s" % (PROJECT_NAME, VERSION))
        self.geometry("1280x800")
        self.minsize(1080, 700)
        self.configure(fg_color=BG)

        self.cfgm = ConfigManager()
        self.cfg = self.cfgm.load()

        self.log_queue = queue.Queue()
        self.busy = False
        self.preview_image = None
        self.preview_path = ""
        self.progress_path = ""
        self._progress_mtime = 0.0
        self.worker = None
        self._preview_job = None
        self.tasks, self.task_states = self._load_task_queue()
        self.task_queue = queue.Queue()
        self.total_tasks = 0
        self.current_task = 0
        self.failed_tasks = 0
        self.task_started_at = 0.0
        self.task_progress = 0
        self.task_total = 0
        self._log_lines_added = 0
        self._checking_update = False

        self._build_layout()
        self._load_into_ui()
        self._bind_shortcuts()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(120, self._poll_queue)
        self.after(2000, self._update_status)

    # ------------------------------------------------------------ 布局

    def _build_layout(self):
        self.grid_columnconfigure(0, weight=3, minsize=360)
        self.grid_columnconfigure(1, weight=7)
        self.grid_rowconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=0)

        self._build_left()
        self._build_right()
        self._build_statusbar()

    # ------------------------------------------------------------ 队列持久化 / 状态栏

    def _load_task_queue(self):
        if not os.path.exists(QUEUE_PATH):
            return [], []
        try:
            with open(QUEUE_PATH, "r", encoding="utf-8") as fp:
                data = json.load(fp)
            if isinstance(data, dict):
                raw_tasks = data.get("tasks", [])
                raw_states = data.get("states", [])
            elif isinstance(data, list):
                raw_tasks, raw_states = data, []
            else:
                return [], []
            tasks, states = [], []
            for i, item in enumerate(raw_tasks):
                if not isinstance(item, dict):
                    continue
                cfg = default_config()
                cfg.update({k: v for k, v in item.items() if k in cfg})
                tasks.append(cfg)
                state = str(raw_states[i]) if i < len(raw_states) else "pending"
                states.append("error" if state == "error" else "pending")
            return tasks, states
        except Exception:
            return [], []

    def _save_task_queue(self):
        """只持久化未完成任务；done 自动从 task_queue.json 移除。"""
        try:
            pairs = [(cfg, state) for cfg, state in zip(self.tasks, self.task_states)
                     if state != "done"]
            payload = {"version": 1,
                       "tasks": [cfg for cfg, _ in pairs],
                       "states": [state for _, state in pairs]}
            tmp = QUEUE_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fp:
                json.dump(payload, fp, ensure_ascii=False, indent=2)
            os.replace(tmp, QUEUE_PATH)
        except Exception:
            pass

    def _build_statusbar(self):
        bar = ctk.CTkFrame(self, fg_color="#05070a", corner_radius=0, height=20)
        bar.grid(row=1, column=0, columnspan=2, sticky="ew")
        bar.grid_propagate(False)
        bar.grid_columnconfigure(1, weight=1)
        self.status_cpu = ctk.CTkLabel(
            bar, text="CPU: --", font=("Consolas", 9), text_color=DIM, anchor="w")
        self.status_cpu.grid(row=0, column=0, sticky="w", padx=(12, 12), pady=1)
        self.status_mem = ctk.CTkLabel(
            bar, text="内存: --", font=("Consolas", 9), text_color=DIM, anchor="w")
        self.status_mem.grid(row=0, column=1, sticky="w", pady=1)
        self.status_eta = ctk.CTkLabel(
            bar, text="ETA: --", font=("Consolas", 9), text_color=CYAN, anchor="e")
        self.status_eta.grid(row=0, column=2, sticky="e", padx=(12, 12), pady=1)

    @staticmethod
    def _fmt_eta(seconds):
        seconds = max(0, int(seconds))
        if seconds < 60:
            return "ETA: ~%ds" % seconds
        if seconds < 3600:
            return "ETA: ~%d分%02d秒" % (seconds // 60, seconds % 60)
        return "ETA: ~%d时%02d分" % (seconds // 3600, (seconds % 3600) // 60)

    def _update_status(self):
        try:
            if psutil is not None:
                cpu = psutil.cpu_percent(interval=None)
                vm = psutil.virtual_memory()
                self.status_cpu.configure(text="CPU: %d%%" % int(cpu))
                self.status_mem.configure(text="内存: %.1fGB / %.1fGB" % (
                    vm.used / 1024.0 ** 3, vm.total / 1024.0 ** 3))
            else:
                self.status_cpu.configure(text="CPU: 装 psutil 后显示")
                self.status_mem.configure(text="内存: N/A")
            if self.busy and self.task_total > 0 and self.task_progress > 0:
                elapsed = max(0.0, time.time() - self.task_started_at)
                eta = elapsed * (self.task_total - self.task_progress) / float(self.task_progress)
                self.status_eta.configure(text=self._fmt_eta(eta))
            else:
                self.status_eta.configure(text="ETA: --")
        except Exception:
            pass
        try:
            self.after(2000, self._update_status)
        except Exception:
            pass

    def _bind_shortcuts(self):
        self.bind("<F5>", self._on_start_click)
        self.bind("<Control-o>", self._on_open_dir_shortcut)
        self.bind("<Escape>", lambda _e: self._clear_log())

    def _on_start_click(self, _event=None):
        self.start_generate()

    def _on_open_dir_shortcut(self, _event=None):
        self._open_folder()

    def _clear_log(self):
        try:
            self.log.configure(state="normal")
            self.log.delete("1.0", "end")
            self.log.configure(state="disabled")
            self._log_lines_added = 0
        except Exception:
            pass

    def _build_left(self):
        left = ctk.CTkFrame(self, fg_color=PANEL, corner_radius=0)
        left.grid(row=0, column=0, sticky="nsew")
        left.grid_rowconfigure(1, weight=1)
        left.grid_columnconfigure(0, weight=1)

        head = ctk.CTkFrame(left, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=18, pady=(18, 6))
        ctk.CTkLabel(head, text="MC-OSM", font=("Microsoft YaHei UI", 22, "bold"),
                     text_color=CYAN).pack(side="left")
        ctk.CTkLabel(head, text="STUDIO", font=("Microsoft YaHei UI", 22, "bold"),
                     text_color=VIOLET).pack(side="left", padx=(6, 0))
        ctk.CTkLabel(head, text=VERSION, font=("Consolas", 11),
                     text_color=DIM).pack(side="right", pady=(8, 0))
        self.btn_update = ctk.CTkButton(
            head, text="检查更新", width=76, height=22, fg_color="transparent",
            hover_color="#1b2836", border_width=1, border_color="#233043",
            text_color=CYAN, font=("Microsoft YaHei UI", 9),
            command=self._check_update)
        self.btn_update.pack(side="right", padx=(0, 8), pady=(6, 0))

        self.tabs = ctk.CTkTabview(
            left, fg_color=PANEL_2, segmented_button_fg_color=CARD,
            segmented_button_selected_color=CYAN, segmented_button_selected_hover_color=CYAN,
            segmented_button_unselected_color=CARD, text_color=TEXT,
            corner_radius=12, border_width=1, border_color="#1e2b3d",
        )
        self.tabs.grid(row=1, column=0, sticky="nsew", padx=14, pady=6)
        for name in ("基础配置", "高级生成", "关于"):
            self.tabs.add(name)

        self._build_tab_basic(self.tabs.tab("基础配置"))
        self._build_tab_advanced(self.tabs.tab("高级生成"))
        self._build_tab_about(self.tabs.tab("关于"))

        foot = ctk.CTkFrame(left, fg_color="transparent")
        foot.grid(row=2, column=0, sticky="ew", padx=14, pady=(6, 16))
        foot.grid_columnconfigure(0, weight=1)

        self.btn_add = ctk.CTkButton(
            foot, text="＋  加入队列", height=38, corner_radius=10,
            fg_color=CARD, hover_color="#1b2836", border_width=1, border_color="#233043",
            text_color=CYAN, font=("Microsoft YaHei UI", 12, "bold"),
            command=self.add_to_queue)
        self.btn_add.grid(row=0, column=0, sticky="ew", pady=(0, 8))

        self.btn_run = GradientButton(foot, "🚀  开始生成", self.start_generate, height=58, bg=PANEL)
        self.btn_run.grid(row=1, column=0, sticky="ew")
        self.lbl_state = ctk.CTkLabel(foot, text="就绪 · 等待参数", font=("Microsoft YaHei UI", 11),
                                      text_color=DIM, anchor="w")
        self.lbl_state.grid(row=2, column=0, sticky="ew", pady=(6, 0))

    def _tab_scroll(self, master):
        # 用普通 CTkFrame 而不是 CTkScrollableFrame：
        # 后者在部分 Tk 8.6 / 虚拟显示环境下会触发 XCB 断言，且 1280x800 下内容本就放得下。
        frame = ctk.CTkFrame(master, fg_color="transparent")
        frame.pack(fill="both", expand=True, padx=2, pady=2)
        frame.grid_columnconfigure(0, weight=1)
        return frame

    def _label(self, master, text, dim=False):
        return ctk.CTkLabel(master, text=text, anchor="w",
                            font=("Microsoft YaHei UI", 11),
                            text_color=DIM if dim else TEXT)

    def _entry(self, master, var, placeholder=""):
        return ctk.CTkEntry(master, textvariable=var, placeholder_text=placeholder,
                            height=34, fg_color=CARD, border_color="#233043",
                            text_color=TEXT, corner_radius=8)

    def _build_tab_basic(self, tab):
        f = self._tab_scroll(tab)
        pad = {"padx": 4, "pady": (0, 6)}

        self._label(f, "存档路径").grid(row=0, column=0, sticky="w", **pad)
        row = ctk.CTkFrame(f, fg_color="transparent")
        row.grid(row=1, column=0, sticky="ew", pady=(0, 12))
        row.grid_columnconfigure(0, weight=1)
        self.v_save = tk.StringVar()
        self._entry(row, self.v_save, r"...\.minecraft\saves\OSMWorld").grid(row=0, column=0, sticky="ew")
        ctk.CTkButton(row, text="浏览", width=64, height=34, fg_color=CARD,
                      hover_color="#1b2836", border_width=1, border_color="#233043",
                      text_color=CYAN, command=self._browse_dir).grid(row=0, column=1, padx=(8, 0))

        self._label(f, "世界名称").grid(row=2, column=0, sticky="w", **pad)
        self.v_world = tk.StringVar()
        self._entry(f, self.v_world, "OSM World").grid(row=3, column=0, sticky="ew", pady=(0, 12))

        self._label(f, "地图尺寸（方块）").grid(row=4, column=0, sticky="w", **pad)
        self.v_size = tk.StringVar()
        ctk.CTkOptionMenu(f, values=["64", "128", "256", "384"], variable=self.v_size,
                          height=34, fg_color=CARD, button_color="#1b2836",
                          button_hover_color="#243448", text_color=TEXT,
                          dropdown_fg_color=PANEL, dropdown_text_color=TEXT,
                          corner_radius=8).grid(row=5, column=0, sticky="ew", pady=(0, 12))

        self._label(f, "开关").grid(row=6, column=0, sticky="w", **pad)
        self.v_osm = tk.BooleanVar(value=True)
        self.v_fit = tk.BooleanVar(value=False)
        self.v_cache = tk.BooleanVar(value=True)
        for i, (text, var) in enumerate((
                ("拉取 OSM 真实建筑（use_osm）", self.v_osm),
                ("与已有地形融合（fit_existing）", self.v_fit),
                ("复用本地缓存（use_cache）", self.v_cache))):
            sw = ctk.CTkSwitch(f, text=text, variable=var, onvalue=True, offvalue=False,
                               progress_color=CYAN, button_color="#e6f7ff",
                               text_color=TEXT, font=("Microsoft YaHei UI", 11))
            sw.grid(row=7 + i, column=0, sticky="w", pady=3)
            if var is self.v_fit:
                ToolTip(sw, "若目标区块已存在，将自动平滑接缝，防止出现悬崖断层。")

        self._label(f, "坐标范围（南 / 西 / 北 / 东）").grid(row=11, column=0, sticky="w", pady=(10, 6))
        grid = ctk.CTkFrame(f, fg_color="transparent")
        grid.grid(row=12, column=0, sticky="ew")
        for c in range(2):
            grid.grid_columnconfigure(c, weight=1)
        self.v_south = tk.StringVar()
        self.v_west = tk.StringVar()
        self.v_north = tk.StringVar()
        self.v_east = tk.StringVar()
        for idx, (label, var) in enumerate((("south 南", self.v_south), ("north 北", self.v_north),
                                            ("west 西", self.v_west), ("east 东", self.v_east))):
            box = ctk.CTkFrame(grid, fg_color="transparent")
            box.grid(row=idx // 2, column=idx % 2, sticky="ew", padx=(0, 6), pady=(0, 6))
            self._label(box, label, dim=True).pack(anchor="w")
            self._entry(box, var).pack(fill="x", pady=(2, 0))

    def _build_tab_advanced(self, tab):
        f = self._tab_scroll(tab)
        pad = {"padx": 4, "pady": (0, 6)}

        self._label(f, "高程图路径（.tif / .png，可留空）").grid(row=0, column=0, sticky="w", **pad)
        row = ctk.CTkFrame(f, fg_color="transparent")
        row.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        row.grid_columnconfigure(0, weight=1)
        self.v_height = tk.StringVar()
        self._entry(row, self.v_height, "留空则自动生成缓坡").grid(row=0, column=0, sticky="ew")
        ctk.CTkButton(row, text="浏览", width=64, height=34, fg_color=CARD,
                      hover_color="#1b2836", border_width=1, border_color="#233043",
                      text_color=CYAN, command=self._browse_file).grid(row=0, column=1, padx=(8, 0))

        self._label(f, "自定义 GeoJSON（建筑 Polygon / 道路 LineString）").grid(
            row=2, column=0, sticky="w", **pad)
        grow = ctk.CTkFrame(f, fg_color="transparent")
        grow.grid(row=3, column=0, sticky="ew", pady=(0, 8))
        grow.grid_columnconfigure(0, weight=1)
        self.v_geojson = tk.StringVar()
        self._entry(grow, self.v_geojson, "留空则走 Overpass 网络").grid(row=0, column=0, sticky="ew")
        ctk.CTkButton(grow, text="浏览", width=64, height=34, fg_color=CARD,
                      hover_color="#1b2836", border_width=1, border_color="#233043",
                      text_color=CYAN, command=self._browse_geojson).grid(row=0, column=1, padx=(8, 0))

        self._label(f, "本地 OSM（.json / .osm / .xml，优先于 GeoJSON）").grid(
            row=4, column=0, sticky="w", **pad)
        orow = ctk.CTkFrame(f, fg_color="transparent")
        orow.grid(row=5, column=0, sticky="ew", pady=(0, 8))
        orow.grid_columnconfigure(0, weight=1)
        self.v_local_osm = tk.StringVar()
        self._entry(orow, self.v_local_osm, "留空则走 Overpass / 缓存").grid(
            row=0, column=0, sticky="ew")
        ctk.CTkButton(orow, text="浏览", width=64, height=34, fg_color=CARD,
                      hover_color="#1b2836", border_width=1, border_color="#233043",
                      text_color=CYAN, command=self._browse_local_osm).grid(
                          row=0, column=1, padx=(8, 0))

        self._label(f, "材质映射 palette.json（可留空）").grid(
            row=6, column=0, sticky="w", **pad)
        prow = ctk.CTkFrame(f, fg_color="transparent")
        prow.grid(row=7, column=0, sticky="ew", pady=(0, 8))
        prow.grid_columnconfigure(0, weight=1)
        self.v_palette = tk.StringVar()
        self._entry(prow, self.v_palette, '例如 {"bricks":"minecraft:quartz_block"}').grid(
            row=0, column=0, sticky="ew")
        ctk.CTkButton(prow, text="浏览", width=64, height=34, fg_color=CARD,
                      hover_color="#1b2836", border_width=1, border_color="#233043",
                      text_color=CYAN, command=self._browse_palette).grid(
                          row=0, column=1, padx=(8, 0))

        self._label(f, "生成内容").grid(row=8, column=0, sticky="w", **pad)
        self.v_bridge = tk.BooleanVar(value=True)
        self.v_metro = tk.BooleanVar(value=True)
        self.v_tree = tk.BooleanVar(value=True)
        ctk.CTkSwitch(f, text="生成桥梁（跨水高架）", variable=self.v_bridge,
                      progress_color=CYAN, text_color=TEXT).grid(row=9, column=0, sticky="w", pady=1)
        ctk.CTkSwitch(f, text="生成地铁（OSM subway）", variable=self.v_metro,
                      progress_color=CYAN, text_color=TEXT).grid(row=10, column=0, sticky="w", pady=1)
        ctk.CTkSwitch(f, text="生成树木 / 行道树", variable=self.v_tree,
                      progress_color=CYAN, text_color=TEXT).grid(row=11, column=0, sticky="w", pady=1)

        self.v_incremental = tk.BooleanVar(value=False)
        self.chk_incremental = ctk.CTkCheckBox(
            f, text="增量生成（保留已有建筑 / 床 / 箱子）", variable=self.v_incremental,
            onvalue=True, offvalue=False, fg_color=CYAN, hover_color=CYAN,
            border_color="#2a3a50", checkmark_color="#031018",
            text_color=TEXT, font=("Microsoft YaHei UI", 11))
        self.chk_incremental.grid(row=12, column=0, sticky="w", pady=(8, 6))
        ToolTip(self.chk_incremental,
                "新方块会按坐标覆盖旧地形；旧箱子、床、熔炉和方块实体坐标永远保留。")

        work = ctk.CTkFrame(f, fg_color="transparent")
        work.grid(row=13, column=0, sticky="ew", pady=(0, 6))
        work.grid_columnconfigure(0, weight=1)
        self._label(work, "并发进程数", dim=True).grid(row=0, column=0, sticky="w")
        max_cpu = max(1, os.cpu_count() or 1)
        self.v_workers = tk.StringVar(value="1")
        self.opt_workers = ctk.CTkOptionMenu(
            work, variable=self.v_workers,
            values=[str(i) for i in range(1, max_cpu + 1)],
            width=92, height=30, fg_color=CARD,
            button_color="#1b2836", button_hover_color="#233043",
            text_color=CYAN, font=("Consolas", 11))
        self.opt_workers.grid(row=0, column=1, sticky="e")
        ToolTip(self.opt_workers, "ProcessPoolExecutor 进程数；建议不超过物理核心数。")

        ctk.CTkLabel(f, text="增量：新方块覆盖旧地形，但箱子/床/熔炉坐标保护。\n"
                             "本地 OSM：一旦选择就跳过所有 Overpass 请求。\n"
                             "GeoJSON / OSM XML 都走同一套栅格化流程。\n"
                             "进程数建议不超过物理核心数。",
                     justify="left", font=("Microsoft YaHei UI", 9), text_color=DIM
                     ).grid(row=14, column=0, sticky="w", pady=(2, 6))

        self._label(f, "导出").grid(row=15, column=0, sticky="w", **pad)
        self.v_schem = tk.BooleanVar(value=False)
        ctk.CTkCheckBox(f, text="同时导出投影 .schem", variable=self.v_schem,
                        onvalue=True, offvalue=False, fg_color=CYAN, hover_color=CYAN,
                        border_color="#2a3a50", checkmark_color="#031018",
                        text_color=TEXT, font=("Microsoft YaHei UI", 11)
                        ).grid(row=16, column=0, sticky="w", pady=(0, 4))

    def _build_tab_about(self, tab):
        f = ctk.CTkFrame(tab, fg_color="transparent")
        f.pack(fill="both", expand=True, padx=6, pady=10)

        ctk.CTkLabel(f, text=PROJECT_NAME, font=("Microsoft YaHei UI", 18, "bold"),
                     text_color=CYAN, anchor="w").pack(anchor="w")
        ctk.CTkLabel(f, text="把真实世界（OpenStreetMap）转换成 Minecraft Java 存档",
                     font=("Microsoft YaHei UI", 11), text_color=DIM, anchor="w",
                     wraplength=320, justify="left").pack(anchor="w", pady=(2, 12))

        link = ctk.CTkLabel(f, text=GITHUB_URL, font=("Consolas", 11), text_color="#7dd3fc",
                            cursor="hand2", anchor="w")
        link.pack(anchor="w")
        link.bind("<Button-1>", lambda _e: webbrowser.open(GITHUB_URL))

        ctk.CTkLabel(f, text=(
            "· 内核：core.py（手写 region / NBT，无 anvil-parser）\n"
            "· 入口：gui.py 桌面端，app.py Streamlit，cli.py 命令行\n"
            "· 桌面增强：增量差异 / GeoJSON / 本地 OSM / 多进程 / 灰度切片\n"
            "· 网页控制台：demo/app.html（数据精算 + Blocks JSON + CLI）\n"
            "· 版本：" + VERSION
        ), justify="left", font=("Microsoft YaHei UI", 10), text_color=DIM,
            anchor="w").pack(anchor="w", pady=(14, 0))

    def _build_right(self):
        right = ctk.CTkFrame(self, fg_color=BG, corner_radius=0)
        right.grid(row=0, column=1, sticky="nsew")
        right.grid_rowconfigure(1, weight=5, minsize=240)
        right.grid_rowconfigure(2, weight=2, minsize=132)
        right.grid_rowconfigure(3, weight=2, minsize=150)
        right.grid_columnconfigure(0, weight=1)

        bar = ctk.CTkFrame(right, fg_color="transparent", height=44)
        bar.grid(row=0, column=0, sticky="ew", padx=18, pady=(14, 4))
        ctk.CTkLabel(bar, text="生成日志", font=("Microsoft YaHei UI", 13, "bold"),
                     text_color=TEXT).pack(side="left")
        ctk.CTkLabel(bar, text="LIVE", font=("Consolas", 10), text_color=GREEN
                     ).pack(side="left", padx=(8, 0))
        ctk.CTkButton(bar, text="恢复默认值", width=100, height=28, fg_color=CARD,
                      hover_color="#1b2836", border_width=1, border_color="#233043",
                      text_color=VIOLET, font=("Microsoft YaHei UI", 11),
                      command=self._reset_defaults).pack(side="right")

        self.log = ctk.CTkTextbox(right, fg_color="#05070a", text_color=GREEN,
                                  font=("Consolas", 12), corner_radius=10,
                                  border_width=1, border_color="#1b2738", wrap="none")
        self.log.grid(row=1, column=0, sticky="nsew", padx=18, pady=(4, 10))
        self._configure_log_tags()
        self.log.insert("end", "[i] MC-OSM-Generator 桌面端已启动\n[i] 参数填好后点左下角「开始生成」\n")
        self.log.configure(state="disabled")

        self._build_queue_panel(right)

        self.preview_frame = ctk.CTkFrame(right, fg_color=PANEL_2, corner_radius=12,
                                          border_width=1, border_color="#1b2738")
        self.preview_frame.grid(row=3, column=0, sticky="nsew", padx=18, pady=(0, 16))
        self.preview_frame.grid_rowconfigure(0, weight=1)
        self.preview_frame.grid_columnconfigure(0, weight=1)

        self.preview_label = ctk.CTkLabel(self.preview_frame, text="等待生成...",
                                          font=("Microsoft YaHei UI", 13), text_color=DIM)
        self.preview_label.grid(row=0, column=0)

        self.actions = ctk.CTkFrame(self.preview_frame, fg_color="transparent")
        self.actions.grid(row=1, column=0, pady=(0, 10))
        self.btn_folder = ctk.CTkButton(self.actions, text="打开存档文件夹", width=130, height=30,
                                        fg_color=CARD, hover_color="#1b2836",
                                        border_width=1, border_color="#233043",
                                        text_color=CYAN, command=self._open_folder)
        self.btn_folder.pack(side="left", padx=4)
        self.btn_game = ctk.CTkButton(self.actions, text="打开游戏", width=100, height=30,
                                      fg_color=CARD, hover_color="#1b2836",
                                      border_width=1, border_color="#233043",
                                      text_color=VIOLET, command=self._open_game)
        self.btn_game.pack(side="left", padx=4)
        self.actions.grid_remove()

        self.preview_frame.bind("<Configure>", self._on_preview_resize)

    def _build_queue_panel(self, parent):
        """右侧批量任务列表：CTkScrollableFrame，失败时降级为普通 Frame。"""
        card = ctk.CTkFrame(parent, fg_color=PANEL_2, corner_radius=12,
                            border_width=1, border_color="#1b2738")
        card.grid(row=2, column=0, sticky="nsew", padx=18, pady=(0, 10))
        card.grid_columnconfigure(0, weight=1)
        card.grid_rowconfigure(1, weight=1)

        head = ctk.CTkFrame(card, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=12, pady=(8, 2))
        ctk.CTkLabel(head, text="生成队列", font=("Microsoft YaHei UI", 12, "bold"),
                     text_color=TEXT).pack(side="left")
        self.queue_count = ctk.CTkLabel(head, text="0 项", font=("Consolas", 10), text_color=DIM)
        self.queue_count.pack(side="left", padx=(8, 0))
        ctk.CTkButton(head, text="清空", width=52, height=24, fg_color=CARD,
                      hover_color="#1b2836", border_width=1, border_color="#233043",
                      text_color=DIM, font=("Microsoft YaHei UI", 10),
                      command=self.clear_queue).pack(side="right")
        ctk.CTkButton(head, text="导入", width=52, height=24, fg_color=CARD,
                      hover_color="#1b2836", border_width=1, border_color="#233043",
                      text_color=CYAN, font=("Microsoft YaHei UI", 10),
                      command=self._import_queue).pack(side="right", padx=(0, 6))
        ctk.CTkButton(head, text="导出", width=52, height=24, fg_color=CARD,
                      hover_color="#1b2836", border_width=1, border_color="#233043",
                      text_color=CYAN, font=("Microsoft YaHei UI", 10),
                      command=self._export_queue).pack(side="right", padx=(0, 6))

        try:
            self.queue_scroll = ctk.CTkScrollableFrame(
                card, fg_color="transparent", corner_radius=8,
                scrollbar_button_color="#243448", scrollbar_button_hover_color="#315068")
        except Exception:
            self.queue_scroll = ctk.CTkFrame(card, fg_color="transparent")
        self.queue_scroll.grid(row=1, column=0, sticky="nsew", padx=8, pady=(2, 8))
        self.queue_scroll.grid_columnconfigure(0, weight=1)

        self._refresh_queue()

    # ------------------------------------------------------------ 配置 ↔ 界面

    def _load_into_ui(self):
        c = self.cfg
        self.v_save.set(c.get("save_path", ""))
        self.v_world.set(c.get("world_name", "OSM World"))
        self.v_size.set(str(c.get("map_size", "128")))
        self.v_osm.set(bool(c.get("use_osm", True)))
        self.v_fit.set(bool(c.get("fit_existing", False)))
        self.v_cache.set(bool(c.get("use_cache", True)))
        self.v_height.set(c.get("heightmap_path", ""))
        self.v_schem.set(bool(c.get("schematic", False)))
        self.v_bridge.set(bool(c.get("bridge_on", True)))
        self.v_metro.set(bool(c.get("metro_on", True)))
        self.v_tree.set(bool(c.get("tree_on", True)))
        self.v_incremental.set(bool(c.get("incremental", False)))
        self.v_geojson.set(c.get("geojson_path") or "")
        self.v_local_osm.set(c.get("local_osm_path") or "")
        self.v_palette.set(c.get("palette_path") or "")
        workers = str(c.get("workers", "1"))
        max_cpu = max(1, os.cpu_count() or 1)
        self.v_workers.set(workers if workers.isdigit() and 1 <= int(workers) <= max_cpu else "1")
        self.v_south.set(str(c.get("south", "47.3720")))
        self.v_west.set(str(c.get("west", "8.5380")))
        self.v_north.set(str(c.get("north", "47.3760")))
        self.v_east.set(str(c.get("east", "8.5420")))

    def _collect(self):
        return {
            "save_path": self.v_save.get().strip(),
            "world_name": self.v_world.get().strip() or "OSM World",
            "map_size": str(self.v_size.get()),
            "use_osm": bool(self.v_osm.get()),
            "fit_existing": bool(self.v_fit.get()),
            "use_cache": bool(self.v_cache.get()),
            "heightmap_path": self.v_height.get().strip(),
            "schematic": bool(self.v_schem.get()),
            "bridge_on": bool(self.v_bridge.get()),
            "metro_on": bool(self.v_metro.get()),
            "tree_on": bool(self.v_tree.get()),
            "incremental": bool(self.v_incremental.get()),
            "geojson_path": self.v_geojson.get().strip(),
            "local_osm_path": self.v_local_osm.get().strip(),
            "palette_path": self.v_palette.get().strip(),
            "workers": str(self.v_workers.get()),
            "south": self.v_south.get().strip(),
            "west": self.v_west.get().strip(),
            "north": self.v_north.get().strip(),
            "east": self.v_east.get().strip(),
        }

    # ------------------------------------------------------------ 文件选择

    def _browse_dir(self):
        path = filedialog.askdirectory(initialdir=os.path.dirname(self.v_save.get() or APP_DIR))
        if path:
            self.v_save.set(path)

    def _browse_file(self):
        path = filedialog.askopenfilename(
            title="选择高程图",
            filetypes=[("高程图", "*.tif *.tiff *.png"), ("所有文件", "*.*")])
        if path:
            self.v_height.set(path)

    def _browse_geojson(self):
        path = filedialog.askopenfilename(
            title="选择自定义 GeoJSON",
            filetypes=[("GeoJSON", "*.geojson *.json"), ("所有文件", "*.*")])
        if path:
            self.v_geojson.set(path)

    def _browse_local_osm(self):
        path = filedialog.askopenfilename(
            title="选择本地 OSM 数据",
            filetypes=[("OSM / JSON", "*.osm *.xml *.json"), ("所有文件", "*.*")])
        if path:
            self.v_local_osm.set(path)

    def _browse_palette(self):
        path = filedialog.askopenfilename(
            title="选择 palette.json",
            filetypes=[("JSON", "*.json"), ("所有文件", "*.*")])
        if path:
            self.v_palette.set(path)

    # ------------------------------------------------------------ 生成

    def _validated_config(self, show_errors=True):
        """校验当前表单，返回可直接入队的 config dict；失败返回 None。"""
        cfg = self._collect()
        if not cfg["save_path"]:
            if show_errors:
                messagebox.showwarning("参数不完整", "请先选择存档路径。")
            return None
        save_path = os.path.abspath(os.path.expanduser(cfg["save_path"]))
        parent = os.path.dirname(save_path.rstrip(os.sep)) or "."
        if not os.path.isdir(parent):
            if show_errors and messagebox.askyesno(
                    "目录不存在", "目录不存在：\n%s\n\n是否自动创建？" % parent):
                try:
                    os.makedirs(parent, exist_ok=True)
                except Exception as exc:
                    messagebox.showerror("创建失败", str(exc))
                    return None
            else:
                return None
        if os.path.isfile(save_path):
            if show_errors:
                messagebox.showwarning("路径冲突", "目标路径是一个文件，不是世界文件夹：\n%s" % save_path)
            return None
        if os.path.exists(save_path):
            if show_errors and not messagebox.askyesno(
                    "世界已存在",
                    "该世界文件夹已存在：\n%s\n\n是否覆盖生成？" % save_path):
                return None
        cfg["save_path"] = save_path
        try:
            south, west = float(cfg["south"]), float(cfg["west"])
            north, east = float(cfg["north"]), float(cfg["east"])
            if not (south < north and west < east):
                raise ValueError
        except Exception:
            if show_errors:
                messagebox.showwarning("坐标有误", "需要 south < north 且 west < east，且全部为数字。")
            return None
        if cfg["heightmap_path"] and not os.path.exists(cfg["heightmap_path"]):
            if show_errors:
                messagebox.showwarning("高程图不存在", cfg["heightmap_path"])
            return None
        if cfg["geojson_path"] and not os.path.exists(cfg["geojson_path"]):
            if show_errors:
                messagebox.showwarning("GeoJSON 不存在", cfg["geojson_path"])
            return None
        if cfg["local_osm_path"] and not os.path.exists(cfg["local_osm_path"]):
            if show_errors:
                messagebox.showwarning("本地 OSM 不存在", cfg["local_osm_path"])
            return None
        if cfg["palette_path"] and not os.path.exists(cfg["palette_path"]):
            if show_errors:
                messagebox.showwarning("材质表不存在", cfg["palette_path"])
            return None
        try:
            workers = int(cfg["workers"])
            if workers < 1:
                raise ValueError
        except Exception:
            if show_errors:
                messagebox.showwarning("并发数有误", "并发进程数必须是大于 0 的整数。")
            return None
        max_cpu = max(1, os.cpu_count() or 1)
        if workers > max_cpu:
            if show_errors:
                messagebox.showwarning("并发数过大", "最多只能选择 %d 个进程。" % max_cpu)
            return None
        return cfg

    def _task_caption(self, cfg):
        name = cfg.get("world_name") or "OSM World"
        size = cfg.get("map_size") or "?"
        tags = []
        if cfg.get("incremental"):
            tags.append("增量")
        if cfg.get("local_osm_path"):
            tags.append("本地OSM")
        elif cfg.get("geojson_path"):
            tags.append("GeoJSON")
        if cfg.get("palette_path"):
            tags.append("材质表")
        workers = str(cfg.get("workers") or "1")
        tags.append("%s 进程" % workers)
        return "%s · %s 格 · %s" % (name, size, " / ".join(tags))

    def _task_sub(self, cfg):
        return "%.5f, %.5f → %.5f, %.5f" % (
            float(cfg.get("south", 0)), float(cfg.get("west", 0)),
            float(cfg.get("north", 0)), float(cfg.get("east", 0)))

    def _queue_payload(self):
        return {"version": 1,
                "tasks": [dict(t) for t in self.tasks],
                "states": list(self.task_states)}

    def _export_queue(self):
        if not self.tasks:
            messagebox.showinfo("队列为空", "当前没有可导出的任务。")
            return
        path = filedialog.asksaveasfilename(
            title="导出任务列表", defaultextension=".json",
            initialfile="task_queue.json",
            filetypes=[("JSON", "*.json"), ("所有文件", "*.*")])
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as fp:
                json.dump(self._queue_payload(), fp, ensure_ascii=False, indent=2)
            messagebox.showinfo("导出完成", "已导出 %d 个任务：\n%s" % (len(self.tasks), path))
        except Exception as exc:
            messagebox.showerror("导出失败", str(exc))

    def _import_queue(self):
        if self.busy:
            messagebox.showinfo("正在生成", "生成过程中不能导入任务。")
            return
        path = filedialog.askopenfilename(
            title="导入任务列表", filetypes=[("JSON", "*.json"), ("所有文件", "*.*")])
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as fp:
                data = json.load(fp)
            raw = data.get("tasks", []) if isinstance(data, dict) else data
            states = data.get("states", []) if isinstance(data, dict) else []
            if not isinstance(raw, list) or not raw:
                raise ValueError("文件里没有 tasks 数组")
            incoming = []
            for i, item in enumerate(raw):
                if not isinstance(item, dict):
                    continue
                cfg = default_config()
                cfg.update({k: v for k, v in item.items() if k in cfg})
                incoming.append(cfg)
            if not incoming:
                raise ValueError("没有合法的任务对象")
            append = bool(self.tasks) and messagebox.askyesno(
                "导入任务", "当前队列已有任务。\n选择“是”追加，选择“否”替换。")
            if append:
                self.tasks.extend(incoming)
                self.task_states.extend(["pending"] * len(incoming))
            else:
                self.tasks = incoming
                self.task_states = ["pending"] * len(incoming)
            self.current_task = 0
            self._save_task_queue()
            self._refresh_queue()
            self.btn_run.set_enabled(True, "🚀  开始生成队列 (%d)" % len(self.tasks))
            self.lbl_state.configure(text="已导入 %d 个任务" % len(incoming), text_color=CYAN)
        except Exception as exc:
            messagebox.showerror("导入失败", str(exc))

    def add_to_queue(self):
        if self.busy:
            return
        cfg = self._validated_config()
        if not cfg:
            return
        target = os.path.abspath(os.path.expanduser(cfg["save_path"]))
        for old in self.tasks:
            if os.path.abspath(os.path.expanduser(old["save_path"])) == target:
                if not messagebox.askyesno(
                        "存档路径重复",
                        "队列里已经有指向：\n%s\n的任务，继续加入会在生成时覆盖同一存档。仍要加入吗？" % target):
                    return
                break
        self.tasks.append(cfg)
        self.task_states.append("pending")
        self.cfg = cfg
        self.cfgm.save(cfg)
        self._save_task_queue()
        self._refresh_queue()
        self.btn_run.set_enabled(True, "🚀  开始生成队列 (%d)" % len(self.tasks))
        self.lbl_state.configure(text="已加入队列 · 共 %d 项" % len(self.tasks), text_color=DIM)

    def clear_queue(self):
        if self.busy:
            return
        self.tasks = []
        self.task_states = []
        self.current_task = 0
        self._save_task_queue()
        self._refresh_queue()
        self.btn_run.set_enabled(True, "🚀  开始生成")
        self.lbl_state.configure(text="队列已清空", text_color=DIM)

    def _refresh_queue(self):
        if not hasattr(self, "queue_scroll"):
            return
        for child in self.queue_scroll.winfo_children():
            child.destroy()

        total = len(self.tasks)
        self.queue_count.configure(text="%d 项" % total)
        if total == 0:
            ctk.CTkLabel(self.queue_scroll, text="队列为空\n调好参数后点左侧「＋ 加入队列」",
                         justify="left", font=("Microsoft YaHei UI", 10),
                         text_color=DIM).grid(row=0, column=0, sticky="w", padx=6, pady=10)
            return

        colors = {"pending": DIM, "running": CYAN, "done": GREEN, "error": "#ff7a7a"}
        marks = {"pending": "·", "running": "▶", "done": "✓", "error": "!"}
        for i, cfg in enumerate(self.tasks):
            state = self.task_states[i] if i < len(self.task_states) else "pending"
            row = ctk.CTkFrame(self.queue_scroll, fg_color=CARD, corner_radius=8,
                               border_width=1, border_color="#1d2a3c")
            row.grid(row=i, column=0, sticky="ew", pady=3, padx=2)
            row.grid_columnconfigure(1, weight=1)

            ctk.CTkLabel(row, text="%s %02d" % (marks.get(state, "·"), i + 1),
                         font=("Consolas", 11, "bold"), text_color=colors.get(state, DIM),
                         width=42, anchor="w").grid(row=0, column=0, rowspan=2, padx=(8, 2), pady=6)
            ctk.CTkLabel(row, text=self._task_caption(cfg), anchor="w",
                         font=("Microsoft YaHei UI", 11), text_color=TEXT
                         ).grid(row=0, column=1, sticky="ew", pady=(6, 0))
            ctk.CTkLabel(row, text=self._task_sub(cfg), anchor="w",
                         font=("Consolas", 9), text_color=DIM
                         ).grid(row=1, column=1, sticky="ew", pady=(0, 6))
            if not self.busy:
                ctk.CTkButton(row, text="×", width=26, height=26, fg_color="transparent",
                              hover_color="#2a1c22", text_color=DIM,
                              font=("Consolas", 13, "bold"),
                              command=lambda idx=i: self.remove_task(idx)
                              ).grid(row=0, column=2, rowspan=2, padx=(2, 6))

    def remove_task(self, index):
        if self.busy or not (0 <= index < len(self.tasks)):
            return
        self.tasks.pop(index)
        if index < len(self.task_states):
            self.task_states.pop(index)
        self._save_task_queue()
        self._refresh_queue()
        self.btn_run.set_enabled(True, "🚀  开始生成队列 (%d)" % len(self.tasks) if self.tasks else "🚀  开始生成")

    def start_generate(self):
        if self.busy:
            return
        if self.tasks:
            tasks = [dict(t) for t in self.tasks]
        else:
            cfg = self._validated_config()
            if not cfg:
                return
            tasks = [cfg]
            self.tasks = [dict(cfg)]
            self.task_states = ["pending"]
            self._refresh_queue()

        self.cfg = tasks[0]
        self.cfgm.save(self.cfg)
        self.busy = True
        self.failed_tasks = 0
        self.total_tasks = len(tasks)
        self.current_task = 0
        self.task_states = ["pending"] * self.total_tasks
        self._save_task_queue()
        self.task_queue = queue.Queue()
        for idx, cfg in enumerate(tasks, 1):
            self.task_queue.put((idx, cfg))

        self.btn_add.configure(state="disabled")
        self.btn_run.set_enabled(False, "准备队列…")
        self.lbl_state.configure(text="队列启动中…", text_color=CYAN)
        self.actions.grid_remove()
        self._set_log("")
        self._refresh_queue()

        self.worker = threading.Thread(target=self._queue_worker,
                                       args=(self.total_tasks,), daemon=True)
        self.worker.start()

    def _queue_worker(self, total):
        """子线程：按 FIFO 顺序逐条执行，串行，不并发写存档。"""
        while True:
            try:
                idx, cfg = self.task_queue.get_nowait()
            except queue.Empty:
                break
            self.log_queue.put(("__task_start__", (idx, total, cfg)))
            self.progress_path = os.path.join(
                tempfile.gettempdir(), "mc_osm_progress_%d_%d.png" % (os.getpid(), idx))
            try:
                if os.path.exists(self.progress_path):
                    os.remove(self.progress_path)
            except Exception:
                pass
            try:
                result = self._run_task(cfg, idx, total)
                self.log_queue.put(("__task_done__", (idx, total, result)))
            except Exception:
                self.log_queue.put(("__task_error__", (idx, total, traceback.format_exc())))
        self.log_queue.put(("__all_done__", (total,)))

    def _run_task(self, cfg, idx, total):
        bbox = (float(cfg["south"]), float(cfg["west"]),
                float(cfg["north"]), float(cfg["east"]))
        save_path = os.path.abspath(os.path.expanduser(cfg["save_path"]))
        callback = lambda msg: self.log_queue.put("[任务 %d/%d] %s" % (idx, total, msg))
        return core.generate_world(
            bbox, save_path, callback,
            map_size=int(cfg["map_size"]),
            heightmap_path=cfg["heightmap_path"] or None,
            world_name=cfg["world_name"],
            use_osm=cfg["use_osm"],
            use_cache=cfg["use_cache"],
            fit_existing=cfg["fit_existing"],
            tree_on=cfg["tree_on"],
            bridge_on=cfg["bridge_on"],
            metro_on=cfg["metro_on"],
            schematic=cfg["schematic"],
            incremental=cfg.get("incremental", False),
            custom_geojson_path=cfg.get("geojson_path") or None,
            local_osm_path=cfg.get("local_osm_path") or None,
            palette_path=cfg.get("palette_path") or None,
            progress_preview_path=self.progress_path,
            max_workers=int(cfg.get("workers") or 1),
            road_on=True,
            water_on=True,
            run_verify=True,
        )

    # ------------------------------------------------------------ 队列轮询

    def _poll_queue(self):
        drained = 0
        while drained < 200:
            try:
                item = self.log_queue.get_nowait()
            except queue.Empty:
                break
            drained += 1

            if isinstance(item, tuple):
                kind, payload = item
                if kind == "__task_start__":
                    self._on_task_start(payload)
                elif kind == "__task_done__":
                    self._on_task_done(payload)
                elif kind == "__task_error__":
                    self._on_task_error(payload)
                elif kind == "__all_done__":
                    self._on_all_done(payload)
                continue

            self._append_log(str(item) + "\n")

        self._refresh_progress_preview()
        self.after(120, self._poll_queue)

    def _configure_log_tags(self):
        try:
            widget = getattr(self.log, "_textbox", self.log)
            widget.tag_config("ok", foreground="#54ff9f")
            widget.tag_config("warn", foreground="#ffb648")
            widget.tag_config("err", foreground="#ff6b6b")
            widget.tag_config("info", foreground="#8ea7c4")
        except Exception:
            pass

    def _observe_progress(self, line):
        m = re.search(r"区块\s+(\d+)/(\d+)", str(line))
        if m:
            try:
                self.task_progress = int(m.group(1))
                self.task_total = int(m.group(2))
            except Exception:
                pass

    def _append_log(self, text):
        try:
            self.log.configure(state="normal")
            for line in str(text).splitlines(True):
                low = line.lower()
                if "[x]" in low or "error" in low or "traceback" in low:
                    tag = "err"
                elif "[!]" in line:
                    tag = "warn"
                elif "[+]" in line:
                    tag = "ok"
                else:
                    tag = "info"
                self.log.insert("end", line, tag)
                self._observe_progress(line)
                self._log_lines_added += 1
            self._trim_log()
            self.log.configure(state="disabled")
            if self._log_lines_added >= 100:
                self.log.see("end")
                self._log_lines_added = 0
        except Exception:
            pass

    def _trim_log(self):
        try:
            lines = int(self.log.index("end-1c").split(".")[0])
            if lines > MAX_LOG_LINES:
                self.log.delete("1.0", "%d.0" % (LOG_TRIM_LINES + 1))
        except Exception:
            pass

    def _finish(self):
        self.busy = False
        self.btn_add.configure(state="normal")
        text = "🚀  开始生成队列 (%d)" % len(self.tasks) if self.tasks else "🚀  开始生成"
        self.btn_run.set_enabled(True, text)
        self._refresh_queue()

    def _on_task_start(self, payload):
        idx, total, cfg = payload
        self.current_task = idx
        self.progress_path = os.path.join(
            tempfile.gettempdir(), "mc_osm_progress_%d_%d.png" % (os.getpid(), idx))
        self._progress_mtime = 0.0
        self.preview_path = self.progress_path
        self.task_started_at = time.time()
        self.task_progress = 0
        self.task_total = 0
        if idx - 1 < len(self.task_states):
            self.task_states[idx - 1] = "running"
        self._refresh_queue()
        self.btn_run.set_enabled(False, "任务 %d/%d 生成中… ⏳" % (idx, total))
        self.lbl_state.configure(
            text="[任务 %d/%d] %s" % (idx, total, cfg.get("world_name") or "OSM World"),
            text_color=CYAN)
        self._append_log("\n===== [任务 %d/%d] %s =====\n" % (
            idx, total, self._task_caption(cfg)))

    def _on_task_done(self, payload):
        idx, total, result = payload
        if idx - 1 < len(self.task_states):
            self.task_states[idx - 1] = "done"
        self._save_task_queue()
        self._refresh_queue()

        world_dir = ""
        if isinstance(result, dict):
            world_dir = result.get("world_dir") or ""
        if not world_dir and 0 <= idx - 1 < len(self.tasks):
            world_dir = os.path.abspath(os.path.expanduser(self.tasks[idx - 1]["save_path"]))
        self.preview_path = os.path.join(world_dir, "preview.png")
        self._show_preview(self.preview_path)
        try:
            if self.progress_path and os.path.exists(self.progress_path):
                os.remove(self.progress_path)
        except Exception:
            pass
        self.actions.grid()
        self._append_log("\n[✓] 任务 %d/%d 完成：%s\n" % (idx, total, world_dir))

    def _on_task_error(self, payload):
        idx, total, trace = payload
        if idx - 1 < len(self.task_states):
            self.task_states[idx - 1] = "error"
        self.failed_tasks += 1
        self._save_task_queue()
        self._refresh_queue()
        with open(CRASH_LOG, "a", encoding="utf-8") as fp:
            fp.write("\n===== %s · 任务 %d/%d =====\n%s\n" % (
                time.strftime("%Y-%m-%d %H:%M:%S"), idx, total, trace))
        self._append_log("\n[!] 任务 %d/%d 失败：\n%s\n" % (idx, total, trace))
        self.lbl_state.configure(text="[任务 %d/%d] 失败，继续下一条" % (idx, total),
                                 text_color="#ff7a7a")
        tail = trace.strip().splitlines()[-1] if trace.strip() else "未知异常"
        self._show_error_dialog(
            "生成失败",
            "任务 %d/%d 失败，完整堆栈已写入 crash_log.txt。\n\n%s" % (idx, total, tail[:220]))

    def _on_all_done(self, payload):
        total = payload[0] if isinstance(payload, (tuple, list)) else self.total_tasks
        self._finish()
        ok = max(0, total - self.failed_tasks)
        self.lbl_state.configure(
            text="队列完成 · 成功 %d / %d" % (ok, total),
            text_color=GREEN if self.failed_tasks == 0 else "#ffb648")
        self._append_log("\n[✓] 队列结束：成功 %d / %d，失败 %d\n" % (ok, total, self.failed_tasks))
        if self.failed_tasks:
            self._append_log("[!] 失败任务的堆栈已写入 crash_log.txt，请查看日志。\n")

    def _show_error_dialog(self, title, message):
        """红色错误弹窗：优先 CTkMessagebox，未安装则用同色系 Toplevel 兜底。"""
        try:
            from CTkMessagebox import CTkMessagebox
            CTkMessagebox(title=title, message=message, icon="cancel", option_1="确定")
            return
        except Exception:
            pass
        top = ctk.CTkToplevel(self)
        top.title(title)
        top.geometry("480x210")
        top.configure(fg_color="#2a0f14")
        top.transient(self)
        top.grab_set()
        ctk.CTkLabel(top, text=title, font=("Microsoft YaHei UI", 16, "bold"),
                     text_color="#ff6b6b").pack(anchor="w", padx=24, pady=(22, 8))
        ctk.CTkLabel(top, text=message, justify="left", wraplength=420,
                     font=("Microsoft YaHei UI", 11), text_color="#ffd7d7"
                     ).pack(anchor="w", padx=24)
        ctk.CTkButton(top, text="确定", width=96, height=32, fg_color="#e5484d",
                      hover_color="#c93b40", command=top.destroy
                      ).pack(anchor="e", padx=24, pady=(16, 12))
        top.after(30, top.lift)

    # ------------------------------------------------------------ 预览

    def _on_preview_resize(self, _event):
        if self._preview_job:
            self.after_cancel(self._preview_job)
        self._preview_job = self.after(220, lambda: self._show_preview(self.preview_path))

    def _apply_preview_image(self, img):
        """把 PIL 图缩放到 preview_frame 并替换旧 CTkImage，先断引用再 GC。"""
        w = max(self.preview_frame.winfo_width() - 24, 120)
        h = max(self.preview_frame.winfo_height() - 60, 90)
        img.thumbnail((w, h), Image.LANCZOS)
        self.preview_image = None
        gc.collect()
        self.preview_image = ctk.CTkImage(light_image=img, dark_image=img,
                                          size=(img.width, img.height))
        self.preview_label.configure(image=self.preview_image, text="")
        self.preview_label.grid(row=0, column=0, pady=(8, 4))

    def _show_preview(self, path):
        if not path or not os.path.exists(path) or Image is None:
            return
        try:
            img = Image.open(path)
            img.load()
        except Exception:
            return
        self._apply_preview_image(img)

    def _refresh_progress_preview(self):
        """轮询 core 写出的进度缩略图；只有 mtime 变化才重新解码。"""
        path = self.progress_path
        if not path or Image is None or not os.path.exists(path):
            return
        try:
            mtime = os.path.getmtime(path)
        except Exception:
            return
        if mtime <= self._progress_mtime:
            return
        try:
            img = Image.open(path)
            img.load()
        except Exception:
            return
        self._progress_mtime = mtime
        self._apply_preview_image(img)

    # ------------------------------------------------------------ 系统操作

    def _open_folder(self):
        path = os.path.abspath(os.path.expanduser(self.v_save.get().strip()))
        try:
            if platform.system() == "Windows":
                os.startfile(path)
            elif platform.system() == "Darwin":
                subprocess.Popen(["open", path])
            else:
                subprocess.Popen(["xdg-open", path])
        except Exception as exc:
            messagebox.showwarning("打不开", "无法打开文件夹：\n%s" % exc)

    def _open_game(self):
        try:
            if platform.system() == "Windows":
                os.startfile("minecraft://")
            elif platform.system() == "Darwin":
                subprocess.Popen(["open", "minecraft://"])
            else:
                subprocess.Popen(["xdg-open", "minecraft://"])
        except Exception:
            messagebox.showinfo("未找到启动器", "系统里没有注册 minecraft:// 协议，请手动打开启动器。")

    # ------------------------------------------------------------ 检查更新

    def _check_update(self):
        if self._checking_update:
            return
        self._checking_update = True
        try:
            self.btn_update.configure(text="检查中…", state="disabled")
        except Exception:
            pass

        def worker():
            err = None
            tag = ""
            url = GITHUB_URL
            try:
                if requests is not None:
                    resp = requests.get(RELEASE_API, timeout=8, headers={
                        "User-Agent": "MC-OSM-Generator/%s" % CURRENT_VERSION,
                        "Accept": "application/vnd.github+json"})
                    resp.raise_for_status()
                    data = resp.json()
                else:
                    req = urllib.request.Request(RELEASE_API, headers={
                        "User-Agent": "MC-OSM-Generator/%s" % CURRENT_VERSION,
                        "Accept": "application/vnd.github+json"})
                    with urllib.request.urlopen(req, timeout=8) as fp:
                        data = json.loads(fp.read().decode("utf-8"))
                tag = str(data.get("tag_name") or "")
                url = str(data.get("html_url") or GITHUB_URL)
            except Exception as exc:
                err = "%s: %s" % (type(exc).__name__, str(exc)[:160])
            self.after(0, lambda: self._on_update_result(tag, url, err))

        threading.Thread(target=worker, daemon=True).start()

    def _on_update_result(self, tag, url, err):
        self._checking_update = False
        try:
            self.btn_update.configure(text="检查更新", state="normal")
        except Exception:
            pass
        if err:
            messagebox.showwarning(
                "检查更新失败",
                "无法访问 GitHub Release API。\n\n%s" % err)
            return
        latest = _version_tuple(tag)
        current = _version_tuple(CURRENT_VERSION)
        if latest > current:
            top = ctk.CTkToplevel(self)
            top.title("发现新版本")
            top.geometry("460x210")
            top.configure(fg_color=PANEL)
            top.transient(self)
            top.grab_set()
            ctk.CTkLabel(top, text="发现新版本 %s" % tag,
                         font=("Microsoft YaHei UI", 16, "bold"),
                         text_color=CYAN).pack(anchor="w", padx=24, pady=(22, 8))
            ctk.CTkLabel(top, text="当前版本 %s。Release 页面包含更新说明和下载入口。"
                         % CURRENT_VERSION, justify="left", wraplength=410,
                         font=("Microsoft YaHei UI", 11), text_color=TEXT
                         ).pack(anchor="w", padx=24)
            btns = ctk.CTkFrame(top, fg_color="transparent")
            btns.pack(fill="x", padx=24, pady=(18, 12))
            ctk.CTkButton(btns, text="打开 Release", width=120, height=32,
                          fg_color=CYAN, hover_color="#67f2ff", text_color="#031018",
                          command=lambda: webbrowser.open(url)).pack(side="right")
            ctk.CTkButton(btns, text="稍后", width=76, height=32,
                          fg_color=CARD, hover_color="#1b2836",
                          border_width=1, border_color="#233043",
                          command=top.destroy).pack(side="right", padx=(0, 8))
            top.after(30, top.lift)
        else:
            messagebox.showinfo("已是最新", "当前版本 %s 已是最新版本。" % CURRENT_VERSION)

    # ------------------------------------------------------------ 重置 / 关闭

    def _reset_defaults(self):
        if self.busy:
            messagebox.showinfo("正在生成", "生成过程中不能重置参数。")
            return
        if not messagebox.askyesno("恢复默认值", "将清空 config.json 并恢复全部默认参数，确定吗？"):
            return
        self.cfg = self.cfgm.reset()
        self._load_into_ui()
        self.tasks = []
        self.task_states = []
        self.current_task = 0
        self._save_task_queue()
        self._refresh_queue()
        self.btn_run.set_enabled(True, "🚀  开始生成")
        self._set_log("[i] 已恢复默认值\n")
        self.lbl_state.configure(text="已恢复默认值", text_color=DIM)

    def _on_close(self):
        if self.busy:
            ok = messagebox.askyesno(
                "任务正在运行",
                "任务正在运行，强退会损坏存档，确定退出？\n\n"
                "建议等待当前任务完成；退出后队列已持久化到 task_queue.json。")
            if not ok:
                return
        try:
            self.cfgm.save(self._collect())
            self._save_task_queue()
        except Exception:
            pass
        self.destroy()


def main():
    import multiprocessing
    multiprocessing.freeze_support()
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()
