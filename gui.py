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
import hashlib
import json
import math
import os
import platform
import posixpath
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
import threading
import time
import traceback
import urllib.parse
import urllib.request
import webbrowser

import customtkinter as ctk
import tkinter as tk
from tkinter import filedialog, messagebox

try:
    from PIL import Image, ImageDraw, ImageTk
except ImportError:  # pragma: no cover
    Image = None
    ImageDraw = None
    ImageTk = None

try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None

try:
    import paramiko
except ImportError:  # pragma: no cover
    paramiko = None

import core

# ---------------------------------------------------------------- 常量

# PyInstaller 单文件模式下 __file__ 位于临时解压目录 _MEIPASS，
# 配置和插件目录必须放回 exe 所在目录，避免退出后配置丢失。
if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
    BUNDLE_DIR = getattr(sys, "_MEIPASS", APP_DIR)
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
    BUNDLE_DIR = APP_DIR
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
QUEUE_PATH = os.path.join(APP_DIR, "task_queue.json")
CRASH_LOG = os.path.join(APP_DIR, "crash_log.txt")

# 插件市场：插件装到 exe / 项目同级的 plugins/，索引缓存也在同级，
# 这样 PyInstaller 单文件模式不会把插件写进 _MEIPASS 临时目录。
PLUGIN_DIR = os.path.join(APP_DIR, "plugins")
PLUGIN_BUNDLED_DIR = os.path.join(BUNDLE_DIR, "plugins")
PLUGIN_INDEX_CACHE = os.path.join(APP_DIR, "plugins.json")
PLUGIN_INDEX_BUNDLED = os.path.join(BUNDLE_DIR, "plugins.json")
PLUGIN_INDEX_URL = "https://raw.githubusercontent.com/cyrus8765/MC-OSM-Plugins/main/plugins.json"
PLUGIN_REPO_URL = "https://github.com/cyrus8765/MC-OSM-Plugins"
PLUGIN_INDEX_TIMEOUT = 8
PLUGIN_MAX_BYTES = 2 * 1024 * 1024

GITHUB_URL = "https://github.com/cyrus8765/MC-OSM-Generator"
PROJECT_NAME = "MC-OSM-Generator"
VERSION = "v2.1.5 · TRANSLATE & BUNDLE"
CURRENT_VERSION = "2.1.5"
RELEASE_API = "https://api.github.com/repos/cyrus8765/MC-OSM-Generator/releases/latest"

_APP_INSTANCE = None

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

# 尺寸模板：一键把地图边长调到适合的规模
TEMPLATES = {
    "小村落 · 64": 64,
    "小镇 · 128": 128,
    "大城市 · 256": 256,
    "超大城市 · 384": 384,
    "巨无霸 · 1024": 1024,
    "极限 · 2048": 2048,
}

# GUI 没有 Leaflet，但提供同样语义的智能地名联想。F5 前先搜地点，
# 点击结果会自动填入 200m x 200m 的经纬度框。
PLACE_PRESETS = [
    {"name": "鞍山", "lat": 41.1075, "lon": 122.9917,
     "address": "辽宁省鞍山市 · 城市中心", "icon": "🏙️", "kind": "city"},
    {"name": "鞍山站", "lat": 41.1170, "lon": 122.9940,
     "address": "辽宁省鞍山市铁东区 · 火车站", "icon": "🚆", "kind": "station"},
    {"name": "辽宁科技大学", "lat": 41.1054, "lon": 123.0072,
     "address": "辽宁省鞍山市立山区 · 学校", "icon": "🎓", "kind": "school"},
    {"name": "上海外滩", "lat": 31.2397, "lon": 121.4900,
     "address": "上海市黄浦区 · 外滩", "icon": "🏙️", "kind": "city"},
    {"name": "北京天安门", "lat": 39.9087, "lon": 116.3975,
     "address": "北京市东城区 · 天安门广场", "icon": "🏛️", "kind": "landmark"},
    {"name": "苏黎世", "lat": 47.3769, "lon": 8.5417,
     "address": "瑞士苏黎世州 · 老城", "icon": "🏙️", "kind": "city"},
    {"name": "东京", "lat": 35.6812, "lon": 139.7671,
     "address": "日本东京都千代田区 · 东京站", "icon": "🚆", "kind": "station"},
]


def _minecraft_saves_root():
    """返回当前系统最可能的 Minecraft Java 存档根目录（saves/）。"""
    system = platform.system()
    if system == "Windows":
        roaming = os.environ.get("APPDATA") or os.path.expanduser("~")
        primary = os.path.join(roaming, ".minecraft", "saves")
        candidates = [primary]
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(os.path.join(local, ".minecraft", "saves"))
    elif system == "Darwin":
        primary = os.path.join(
            os.path.expanduser("~"), "Library", "Application Support",
            "minecraft", "saves")
        candidates = [primary]
    else:
        primary = os.path.join(os.path.expanduser("~"), ".minecraft", "saves")
        candidates = [primary]
    for path in candidates:
        if os.path.isdir(path):
            return path
    return primary


def _default_save_path():
    return os.path.join(_minecraft_saves_root(), "OSMWorld")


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
        "export_schem": False,
        "export_nbt": False,
        "export_obj": False,
        "datapack_on": True,
        "create_on": True,
        "bridge_on": True,
        "metro_on": True,
        "tree_on": True,
        "incremental": False,
        "geojson_path": "",
        "local_osm_path": "",
        "palette_path": "",
        "workers": "1",
        "incremental_overwrite": False,
        "proxy": "",
        "south": "47.3720",
        "west": "8.5380",
        "north": "47.3760",
        "east": "8.5420",
        "backup_on": True,
        "biome_on": True,
        "translate_on": False,
        "translate_target": "zh",
        "translate_provider": "auto",
        "translate_source": "auto",
        "translate_engine": "bing",
        "translate_model": "",
        "translate_endpoint": "",
        "translate_api_key": "",
        "translate_max_items": "80",
        "sftp_host": "",
        "sftp_port": "22",
        "sftp_user": "root",
        "sftp_password": "",
        "sftp_key": "",
        "sftp_remote_dir": "/root/server/world",
        "sftp_auto": False,
        "enabled_plugins": [],
        "plugin_settings": {},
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




class ComparisonViewer(tk.Toplevel):
    """生成图 / 真实卫星图对比窗，中间分割线可拖动。"""

    def __init__(self, master, generated_path, satellite_path, title="卫星对比"):
        super().__init__(master)
        self.title(title)
        self.geometry("960x650")
        self.minsize(640, 420)
        self.configure(bg="#05070a")
        self._ratio = 0.5
        self._photo = None
        self._drag = False
        self._gen = None
        self._sat = None
        try:
            self._gen = Image.open(generated_path).convert("RGB")
            self._sat = Image.open(satellite_path).convert("RGB")
        except Exception as exc:
            ctk.CTkLabel(self, text="对比图读取失败：\n%s" % exc,
                         text_color="#ff8a8a", justify="left").pack(padx=24, pady=24)
            return
        self.canvas = tk.Canvas(self, bg="#05070a", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda _e: self._render())
        self.canvas.bind("<Button-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", lambda _e: setattr(self, "_drag", False))
        foot = ctk.CTkLabel(
            self, text="左：生成图（灰度高度 + 材质预览）    右：真实卫星底图    "
                      "拖动中间青色分割线对比",
            font=("Microsoft YaHei UI", 10), text_color=DIM)
        foot.pack(fill="x", pady=(0, 8))
        self.after(60, self._render)

    def _on_press(self, event):
        self._drag = True
        self._set_ratio(event.x)

    def _on_drag(self, event):
        if self._drag:
            self._set_ratio(event.x)

    def _set_ratio(self, x):
        try:
            w = max(1, self.canvas.winfo_width())
            self._ratio = max(0.02, min(0.98, float(x) / w))
            self._render()
        except Exception:
            pass

    def _render(self):
        if self._gen is None or self._sat is None or ImageTk is None:
            return
        try:
            w = max(320, self.canvas.winfo_width())
            h = max(220, self.canvas.winfo_height())
            gen = self._gen.resize((w, h), Image.LANCZOS)
            sat = self._sat.resize((w, h), Image.LANCZOS)
            split = int(w * self._ratio)
            out = gen.copy()
            if 0 < split < w:
                out.paste(sat.crop((split, 0, w, h)), (split, 0))
            elif split >= w:
                out = sat.copy()
            draw = ImageDraw.Draw(out)
            draw.line((split, 0, split, h), fill=(34, 230, 255), width=3)
            draw.rectangle((split - 13, h // 2 - 16, split + 13, h // 2 + 16),
                           fill=(5, 7, 10), outline=(34, 230, 255), width=2)
            draw.text((split - 4, h // 2 - 6), "||", fill=(34, 230, 255))
            draw.rectangle((12, 12, 142, 38), fill=(5, 7, 10))
            draw.text((18, 18), "GENERATED", fill=(84, 255, 159))
            draw.rectangle((w - 132, 12, w - 12, 38), fill=(5, 7, 10))
            draw.text((w - 124, 18), "SATELLITE", fill=(34, 230, 255))
            self._photo = ImageTk.PhotoImage(out)
            self.canvas.delete("all")
            self.canvas.create_image(0, 0, image=self._photo, anchor="nw")
            self.canvas.create_line(split, 0, split, h, fill=CYAN, width=2)
        except Exception:
            pass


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
        self.log_records = []
        self._log_filter = "全部"
        self.busy = False
        self.skip_current = False
        self.queue_paused = False
        self.pause_event = threading.Event()
        self.pause_event.set()
        self.skipped_tasks = 0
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
        self._place_job = None
        self.search_popup = None
        self._compare_loading = False
        self._compare_win = None
        self._voice_done = False
        self.last_world_dir = ""
        self.last_cfg = None
        self.enabled_plugins = set(self.cfg.get("enabled_plugins") or [])
        self.plugin_index = []
        self.plugin_index_source = "本地"
        self.plugin_downloading = set()
        self.plugin_manager = None
        self._market_loading = False
        self._market_last_error = ""

        self._build_layout()
        self._load_into_ui()
        self._init_plugin_manager()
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
                if "export_schem" not in item and item.get("schematic"):
                    cfg["export_schem"] = True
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
        bar = ctk.CTkFrame(self, fg_color="#05070a", corner_radius=0, height=27)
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
        self.status_eta.grid(row=0, column=2, sticky="e", padx=(12, 8), pady=1)
        self.btn_status_folder = ctk.CTkButton(
            bar, text="📂 打开存档目录", width=116, height=20,
            fg_color="transparent", hover_color="#162335",
            border_width=1, border_color="#233043", text_color=CYAN,
            font=("Microsoft YaHei UI", 8),
            command=self._open_current_world)
        self.btn_status_folder.grid(row=0, column=3, sticky="e", padx=(0, 6), pady=2)
        self.btn_pause_queue = ctk.CTkButton(
            bar, text="⏸️ 暂停队列", width=104, height=20,
            fg_color="transparent", hover_color="#162335",
            border_width=1, border_color="#233043", text_color="#ffb648",
            font=("Microsoft YaHei UI", 8), state="disabled",
            command=self._toggle_queue_pause)
        self.btn_pause_queue.grid(row=0, column=4, sticky="e", padx=(0, 12), pady=2)
        self.transfer_bar = ctk.CTkProgressBar(
            bar, height=3, corner_radius=0, progress_color=CYAN,
            fg_color="#111827")
        self.transfer_bar.set(0)
        self.transfer_bar.grid(row=1, column=0, columnspan=5, sticky="ew",
                               padx=12, pady=(0, 3))
        self.transfer_bar.grid_remove()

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

    def _on_sftp_progress(self, payload):
        pct, speed, eta, msg = payload
        try:
            if pct is None:
                self.transfer_bar.grid_remove()
                self.status_eta.configure(text="ETA: --")
                return
            self.transfer_bar.grid()
            self.transfer_bar.set(max(0.0, min(1.0, float(pct) / 100.0)))
            eta_txt = self._fmt_eta(eta).replace("ETA: ", "")
            self.status_eta.configure(
                text="SFTP %d%% · %.2f MB/s · ETA %s" % (int(pct), float(speed), eta_txt))
        except Exception:
            pass

    def _bind_shortcuts(self):
        self.bind("<F5>", self._on_start_click)
        self.bind("<Control-o>", self._on_open_dir_shortcut)
        self.bind("<Escape>", lambda _e: self._clear_log())

    def _on_start_click(self, _event=None):
        self.start_generate()

    def _on_open_dir_shortcut(self, _event=None):
        self._open_current_world()

    def _clear_log(self):
        try:
            self.log_records = []
            self.log.configure(state="normal")
            self.log.delete("1.0", "end")
            self.log.configure(state="disabled")
            self._log_lines_added = 0
        except Exception:
            pass

    def _build_left(self):
        left = ctk.CTkFrame(self, fg_color=PANEL, corner_radius=0)
        left.grid(row=0, column=0, sticky="nsew")
        left.grid_rowconfigure(2, weight=1)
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

        self._build_search_bar(left)

        self.tabs = ctk.CTkTabview(
            left, fg_color=PANEL_2, segmented_button_fg_color=CARD,
            segmented_button_selected_color=CYAN, segmented_button_selected_hover_color=CYAN,
            segmented_button_unselected_color=CARD, text_color=TEXT,
            corner_radius=12, border_width=1, border_color="#1e2b3d",
        )
        self.tabs.grid(row=2, column=0, sticky="nsew", padx=14, pady=6)
        for name in ("基础配置", "高级生成", "网络", "插件市场", "关于"):
            self.tabs.add(name)

        self._build_tab_basic(self.tabs.tab("基础配置"))
        self._build_tab_advanced(self.tabs.tab("高级生成"))
        self._build_tab_network(self.tabs.tab("网络"))
        self._build_tab_plugins(self.tabs.tab("插件市场"))
        self._build_tab_about(self.tabs.tab("关于"))

        foot = ctk.CTkFrame(left, fg_color="transparent")
        foot.grid(row=3, column=0, sticky="ew", padx=14, pady=(6, 16))
        foot.grid_columnconfigure(0, weight=2)
        foot.grid_columnconfigure(1, weight=3)

        self.btn_demo = ctk.CTkButton(
            foot, text="⚡ 一键体验", height=38, corner_radius=10,
            fg_color="#10212b", hover_color="#163441", border_width=1,
            border_color="#1f5a69", text_color=GREEN,
            font=("Microsoft YaHei UI", 11, "bold"), command=self._one_click_demo)
        self.btn_demo.grid(row=0, column=0, sticky="ew", pady=(0, 8), padx=(0, 6))
        self.btn_add = ctk.CTkButton(
            foot, text="＋  加入队列", height=38, corner_radius=10,
            fg_color=CARD, hover_color="#1b2836", border_width=1, border_color="#233043",
            text_color=CYAN, font=("Microsoft YaHei UI", 12, "bold"),
            command=self.add_to_queue)
        self.btn_add.grid(row=0, column=1, sticky="ew", pady=(0, 8))

        self.btn_run = GradientButton(foot, "🚀  开始生成", self.start_generate, height=58, bg=PANEL)
        self.btn_run.grid(row=1, column=0, columnspan=2, sticky="ew")
        self.lbl_state = ctk.CTkLabel(foot, text="就绪 · 等待参数", font=("Microsoft YaHei UI", 11),
                                      text_color=DIM, anchor="w")
        self.lbl_state.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(6, 0))

    # ------------------------------------------------------------ 智能地名搜索

    def _build_search_bar(self, parent):
        wrap = ctk.CTkFrame(parent, fg_color="transparent")
        wrap.grid(row=1, column=0, sticky="ew", padx=18, pady=(4, 2))
        wrap.grid_columnconfigure(0, weight=1)
        self.v_place = tk.StringVar()
        self.ent_place = ctk.CTkEntry(
            wrap, textvariable=self.v_place, height=34,
            placeholder_text="搜索地名 / 车站 / 学校，如：鞍山", fg_color=CARD,
            border_color="#233043", text_color=TEXT, corner_radius=8,
            font=("Microsoft YaHei UI", 11))
        self.ent_place.grid(row=0, column=0, sticky="ew")
        self.ent_place.bind("<KeyRelease>", self._schedule_place_search)
        self.ent_place.bind("<Escape>", lambda _e: self._hide_place_popup())
        self.btn_place = ctk.CTkButton(
            wrap, text="定位", width=54, height=34, fg_color="#10212b",
            hover_color="#163441", border_width=1, border_color="#1f5a69",
            text_color=GREEN, font=("Microsoft YaHei UI", 10, "bold"),
            command=self._search_place_now)
        self.btn_place.grid(row=0, column=1, padx=(8, 0))
        ToolTip(self.ent_place,
                "输入 500ms 后自动联想；点击结果会把 200m × 200m 的经纬度框填入下方。")

    def _schedule_place_search(self, _event=None):
        if self._place_job:
            try:
                self.after_cancel(self._place_job)
            except Exception:
                pass
            self._place_job = None
        q = self.v_place.get().strip()
        if not q:
            self._hide_place_popup()
            return
        self._place_job = self.after(500, lambda: self._do_place_search(q))

    def _search_place_now(self):
        q = self.v_place.get().strip()
        if not q:
            self.ent_place.focus_set()
            return
        self._do_place_search(q)

    def _do_place_search(self, q):
        self._place_job = None
        local = self._local_place_hits(q)
        self._show_place_popup(local, loading=True)
        threading.Thread(target=self._place_search_worker,
                         args=(q,), daemon=True).start()

    def _place_search_worker(self, q):
        hits = []
        err = ""
        try:
            hits = self._fetch_place_hits(q)
        except Exception as exc:
            err = "%s: %s" % (type(exc).__name__, str(exc)[:120])
        if not hits:
            hits = self._local_place_hits(q)
        try:
            self.after(0, lambda: self._on_place_results(q, hits, err))
        except Exception:
            pass

    def _on_place_results(self, q, hits, err=""):
        if self.v_place.get().strip() != q:
            return
        if err:
            self._append_log("[!] 地名联想网络不可用，使用本地预设：%s\n" % err)
        self._show_place_popup(hits, loading=False)

    @staticmethod
    def _fetch_place_hits(q):
        url = ("https://photon.komoot.io/api/?limit=6&lang=zh&q="
               + urllib.parse.quote(q))
        headers = {"User-Agent": "MC-OSM-Generator/1.7",
                   "Accept": "application/json"}
        if requests is not None:
            resp = requests.get(url, timeout=8, headers=headers)
            resp.raise_for_status()
            data = resp.json()
        else:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=8) as fp:
                data = json.loads(fp.read().decode("utf-8"))
        out = []
        for feat in (data.get("features") or [])[:6]:
            if not isinstance(feat, dict):
                continue
            geom = feat.get("geometry") or {}
            coords = geom.get("coordinates") or []
            if len(coords) < 2:
                continue
            try:
                lon, lat = float(coords[0]), float(coords[1])
            except (TypeError, ValueError):
                continue
            props = feat.get("properties") or {}
            name = (props.get("name") or props.get("street")
                    or props.get("city") or q)
            address = App._place_address(props)
            out.append({"name": str(name), "lat": lat, "lon": lon,
                        "address": address,
                        "icon": App._place_icon(props),
                        "kind": str(props.get("osm_value") or props.get("type") or "")})
        return out

    @staticmethod
    def _place_address(props):
        parts = []
        street = props.get("street") or ""
        number = props.get("housenumber") or ""
        if street:
            parts.append((street + (" " + number if number else "")).strip())
        for key in ("district", "city", "state", "country"):
            value = props.get(key)
            if value and value not in parts:
                parts.append(str(value))
        if not parts:
            value = props.get("osm_value") or props.get("type") or "OSM 地点"
            parts.append(str(value))
        return " · ".join(parts[:4])

    @staticmethod
    def _place_icon(props):
        key = str(props.get("osm_key") or "").lower()
        value = str(props.get("osm_value") or props.get("type") or "").lower()
        text = (key + " " + value).lower()
        if any(w in text for w in ("station", "halt", "subway", "train", "railway",
                                   "bus", "airport")):
            return "🚆"
        if any(w in text for w in ("school", "university", "college", "kindergarten")):
            return "🎓"
        if any(w in text for w in ("city", "town", "village", "administrative")):
            return "🏙️"
        if any(w in text for w in ("park", "garden", "forest", "wood")):
            return "🌳"
        if any(w in text for w in ("hospital", "clinic", "pharmacy")):
            return "🏥"
        if any(w in text for w in ("museum", "attraction", "monument", "tourism")):
            return "🏛️"
        return "📍"

    @staticmethod
    def _local_place_hits(q):
        low = q.lower()
        out = []
        for item in PLACE_PRESETS:
            text = (item.get("name", "") + " " + item.get("address", "")).lower()
            if low in text or any(part and part in low for part in item.get("name", "").split()):
                out.append(dict(item))
        return out

    def _show_place_popup(self, items, loading=False):
        self._hide_place_popup()
        if not self.winfo_exists():
            return
        try:
            width = max(320, self.ent_place.winfo_width())
            height = 44 if loading else min(360, 14 + max(1, len(items)) * 54)
            x = self.ent_place.winfo_rootx()
            y = self.ent_place.winfo_rooty() + self.ent_place.winfo_height() + 4
            top = tk.Toplevel(self)
            top.overrideredirect(True)
            top.transient(self)
            top.attributes("-topmost", True)
            top.geometry("%dx%d+%d+%d" % (width, height, x, y))
            top.configure(bg="#05070a")
            frame = ctk.CTkFrame(top, fg_color="#0d1420", corner_radius=10,
                                 border_width=1, border_color="#2a3a50")
            frame.pack(fill="both", expand=True)
            self.search_popup = top
            if loading:
                ctk.CTkLabel(frame, text="正在联想地点…", text_color=DIM,
                             font=("Microsoft YaHei UI", 10),
                             anchor="w").pack(fill="x", padx=12, pady=10)
            elif not items:
                ctk.CTkLabel(frame, text="没有找到地点；可继续输入更具体的地名",
                             text_color=DIM, font=("Microsoft YaHei UI", 10),
                             anchor="w").pack(fill="x", padx=12, pady=10)
            else:
                for item in items[:6]:
                    text = "%s  %s\n    %s" % (
                        item.get("icon", "📍"), item.get("name", "未命名"),
                        self._place_line(item))
                    ctk.CTkButton(
                        frame, text=text, anchor="w", height=50,
                        fg_color="transparent", hover_color="#162335",
                        text_color=TEXT, font=("Microsoft YaHei UI", 10),
                        command=lambda h=item: self._apply_place_hit(h)
                    ).pack(fill="x", padx=4, pady=1)
        except Exception:
            self.search_popup = None

    def _place_line(self, item):
        try:
            s, w = float(self.v_south.get()), float(self.v_west.get())
            n, e = float(self.v_north.get()), float(self.v_east.get())
            lat0, lon0 = (s + n) / 2.0, (w + e) / 2.0
            d = self._haversine_m(lat0, lon0, item.get("lat"), item.get("lon"))
            dist = ("%.0f m" % d) if d < 1000 else ("%.1f km" % (d / 1000.0))
        except Exception:
            dist = "距离未知"
        return "%s · %s" % (dist, item.get("address", "OSM 地点"))

    @staticmethod
    def _haversine_m(lat1, lon1, lat2, lon2):
        r = 6371000.0
        p1, p2 = math.radians(float(lat1)), math.radians(float(lat2))
        dp = p2 - p1
        dl = math.radians(float(lon2) - float(lon1))
        a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
        return 2 * r * math.asin(min(1.0, math.sqrt(a)))

    def _hide_place_popup(self):
        if self.search_popup is not None:
            try:
                self.search_popup.destroy()
            except Exception:
                pass
            self.search_popup = None

    def _apply_place_hit(self, hit):
        try:
            lat = float(hit.get("lat")); lon = float(hit.get("lon"))
            dlat = 100.0 / 111320.0
            dlon = 100.0 / (111320.0 * max(0.05, math.cos(math.radians(lat))))
            self.v_south.set("%.6f" % (lat - dlat))
            self.v_north.set("%.6f" % (lat + dlat))
            self.v_west.set("%.6f" % (lon - dlon))
            self.v_east.set("%.6f" % (lon + dlon))
            self.v_place.set(str(hit.get("name") or ""))
            self._hide_place_popup()
            self._append_log("[+] 已定位：%s（200m 选区）\n" % hit.get("name", ""))
            self.lbl_state.configure(text="已定位 · %s" % hit.get("name", ""),
                                     text_color=CYAN)
        except Exception as exc:
            messagebox.showwarning("定位失败", str(exc))

    def _one_click_demo(self):
        if self.busy:
            return
        if self.tasks:
            if not messagebox.askyesno(
                    "队列不为空", "一键体验会清空当前任务队列并立即生成鞍山示例，继续吗？"):
                return
            self.tasks = []
            self.task_states = []
            self._save_task_queue()
            self._refresh_queue()
        preset = PLACE_PRESETS[0]
        self.v_save.set(os.path.join(
            os.path.dirname(_default_save_path()), "AnshanDemo"))
        self.v_world.set("Anshan Demo")
        self.v_size.set("128")
        self.v_osm.set(True)
        self.v_fit.set(False)
        self.v_cache.set(True)
        self.v_incremental.set(False)
        self.v_workers.set(str(min(4, max(1, os.cpu_count() or 1))))
        self._apply_place_hit(preset)
        self._append_log("[i] 一键体验：鞍山 200m 选区 / 128 格 / OSM 建筑\n")
        self.start_generate()

    _tab_scroll_marker_placeholder = None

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
        ctk.CTkButton(row, text="自动定位", width=74, height=34, fg_color="#10212b",
                      hover_color="#163441", border_width=1, border_color="#1f5a69",
                      text_color=GREEN, command=self._auto_locate_save
                      ).grid(row=0, column=2, padx=(6, 0))

        self._label(f, "世界名称").grid(row=2, column=0, sticky="w", **pad)
        self.v_world = tk.StringVar()
        self._entry(f, self.v_world, "OSM World").grid(row=3, column=0, sticky="ew", pady=(0, 12))

        self._label(f, "地图尺寸（方块） / 尺寸模板").grid(row=4, column=0, sticky="w", **pad)
        sizerow = ctk.CTkFrame(f, fg_color="transparent")
        sizerow.grid(row=5, column=0, sticky="ew", pady=(0, 12))
        sizerow.grid_columnconfigure(0, weight=3)
        sizerow.grid_columnconfigure(1, weight=2)
        self.v_size = tk.StringVar()
        ctk.CTkOptionMenu(sizerow, values=["64", "128", "256", "384"], variable=self.v_size,
                          height=34, fg_color=CARD, button_color="#1b2836",
                          button_hover_color="#243448", text_color=TEXT,
                          dropdown_fg_color=PANEL, dropdown_text_color=TEXT,
                          corner_radius=8).grid(row=0, column=0, sticky="ew", padx=(0, 6))
        self.v_template = tk.StringVar(value="尺寸模板")
        self.opt_template = ctk.CTkOptionMenu(
            sizerow, values=["尺寸模板"] + list(TEMPLATES), variable=self.v_template,
            height=34, fg_color=CARD, button_color="#1b2836",
            button_hover_color="#243448", text_color=CYAN,
            dropdown_fg_color=PANEL, dropdown_text_color=TEXT,
            corner_radius=8, command=self._apply_template)
        self.opt_template.grid(row=0, column=1, sticky="ew")
        ToolTip(self.opt_template, "小村落 64 格、 小镇 128 格、 大城市 256 格。")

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

    def _apply_template(self, value):
        size = TEMPLATES.get(value)
        if size:
            self.v_size.set(str(size))
            self._append_log("[i] 尺寸模板：%s（%d × %d 格）\n" % (value, size, size))
            self.lbl_state.configure(text="已套用模板 · %s" % value, text_color=CYAN)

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

        self._label(f, "本地 OSM（.pbf / .json / .osm / .xml，优先于 GeoJSON）").grid(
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
            f, text="增量安全生成（只填空气，保护已有方块）", variable=self.v_incremental,
            onvalue=True, offvalue=False, fg_color=CYAN, hover_color=CYAN,
            border_color="#2a3a50", checkmark_color="#031018",
            text_color=TEXT, font=("Microsoft YaHei UI", 11))
        self.chk_incremental.grid(row=12, column=0, sticky="w", pady=(8, 6))
        ToolTip(self.chk_incremental,
                "读取旧区块后只把新非空气方块填入旧空气格；玩家基地、箱子、床、熔炉全部保留。")

        opts = ctk.CTkFrame(f, fg_color="transparent")
        opts.grid(row=13, column=0, sticky="ew", pady=(0, 4))
        self.v_backup = tk.BooleanVar(value=True)
        self.v_biome = tk.BooleanVar(value=True)
        ctk.CTkSwitch(opts, text="时光机备份", variable=self.v_backup,
                      progress_color=CYAN, text_color=TEXT,
                      font=("Microsoft YaHei UI", 9)).grid(row=0, column=0, sticky="w")
        ctk.CTkSwitch(opts, text="真实气候群系", variable=self.v_biome,
                      progress_color=CYAN, text_color=TEXT,
                      font=("Microsoft YaHei UI", 9)).grid(row=0, column=1, sticky="w", padx=(8, 0))
        ToolTip(opts, "时光机：覆盖 region 前自动备份到 .backup（最多 5 份）。\n"
                      "真实气候群系：按纬度 + DEM 海拔映射雪原/热带/温带。")

        work = ctk.CTkFrame(f, fg_color="transparent")
        work.grid(row=14, column=0, sticky="ew", pady=(0, 6))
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

        ctk.CTkLabel(f, text="增量：只填空气格，已有方块和玩家基地绝不覆盖。\n"
                             "本地 OSM：.pbf / XML / JSON 一旦选择就跳过 Overpass。\n"
                             "GeoJSON / PBF / OSM 都走同一套栅格化流程。\n"
                             "进程数建议不超过物理核心数。",
                     justify="left", font=("Microsoft YaHei UI", 9), text_color=DIM
                     ).grid(row=15, column=0, sticky="w", pady=(2, 6))

        self._label(f, "告示牌翻译（可选）").grid(
            row=16, column=0, sticky="w", **pad)
        tr_box = ctk.CTkFrame(f, fg_color="transparent")
        tr_box.grid(row=17, column=0, sticky="ew", pady=(0, 4))
        self.v_translate = tk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            tr_box, text="翻译建筑 / 地铁站名称", variable=self.v_translate,
            onvalue=True, offvalue=False, fg_color=CYAN, hover_color=CYAN,
            border_color="#2a3a50", checkmark_color="#031018",
            text_color=TEXT, font=("Microsoft YaHei UI", 11)
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 3))
        self.v_translate_target = tk.StringVar(value="zh")
        self.v_translate_provider = tk.StringVar(value="auto")
        ctk.CTkOptionMenu(
            tr_box, variable=self.v_translate_target,
            values=["zh", "en", "ja"], width=72, height=28,
            fg_color=CARD, button_color="#1b2836", button_hover_color="#233043",
            text_color=CYAN, font=("Consolas", 10)
        ).grid(row=1, column=0, sticky="w")
        ctk.CTkOptionMenu(
            tr_box, variable=self.v_translate_provider,
            values=["auto", "argos", "translators", "ollama", "openai",
                    "libretranslate", "off"],
            width=132, height=28, fg_color=CARD, button_color="#1b2836",
            button_hover_color="#233043", text_color=CYAN,
            font=("Consolas", 10)
        ).grid(row=1, column=1, sticky="w", padx=(6, 0))
        self.v_translate_model = tk.StringVar(value="")
        self._entry(tr_box, self.v_translate_model,
                    "模型：qwen2.5:7b / hunyuan-mt3").grid(
                        row=2, column=0, columnspan=2, sticky="ew", pady=(3, 0))
        ToolTip(tr_box,
                "优先读 OSM 的 name:zh / name:en 标签，缺标签才调用翻译器。\n"
                "auto：Argos 离线 → Ollama 本地 → Translators 在线；都可失败保留原文。\n"
                "默认关闭。公开演示不建议启用在线 provider。")

        self._label(f, "导出格式（生成完成后异步执行）").grid(
            row=18, column=0, sticky="w", **pad)
        export_box = ctk.CTkFrame(f, fg_color="transparent")
        export_box.grid(row=19, column=0, sticky="ew", pady=(0, 4))
        self.chk_export_schem = ctk.BooleanVar(value=False)
        self.chk_export_nbt = ctk.BooleanVar(value=False)
        self.chk_export_obj = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            export_box, text="创世神投影 (.schem)", variable=self.chk_export_schem,
            onvalue=True, offvalue=False, fg_color=CYAN, hover_color=CYAN,
            border_color="#2a3a50", checkmark_color="#031018",
            text_color=TEXT, font=("Microsoft YaHei UI", 11)
        ).grid(row=0, column=0, sticky="w", pady=(0, 3))
        ctk.CTkCheckBox(
            export_box, text="原版结构 (.nbt)", variable=self.chk_export_nbt,
            onvalue=True, offvalue=False, fg_color=CYAN, hover_color=CYAN,
            border_color="#2a3a50", checkmark_color="#031018",
            text_color=TEXT, font=("Microsoft YaHei UI", 11)
        ).grid(row=1, column=0, sticky="w", pady=(0, 3))
        ctk.CTkCheckBox(
            export_box, text="3D 模型 (.obj + .mtl)", variable=self.chk_export_obj,
            onvalue=True, offvalue=False, fg_color=CYAN, hover_color=CYAN,
            border_color="#2a3a50", checkmark_color="#031018",
            text_color=TEXT, font=("Microsoft YaHei UI", 11)
        ).grid(row=2, column=0, sticky="w", pady=(0, 3))
        self.chk_datapack = ctk.BooleanVar(value=True)
        self.chk_create = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            export_box, text="DataPack（/locate 城市）", variable=self.chk_datapack,
            onvalue=True, offvalue=False, fg_color=CYAN, hover_color=CYAN,
            border_color="#2a3a50", checkmark_color="#031018",
            text_color=TEXT, font=("Microsoft YaHei UI", 11)
        ).grid(row=3, column=0, sticky="w", pady=(0, 3))
        ctk.CTkCheckBox(
            export_box, text="Create 静态工厂（man_made=works）", variable=self.chk_create,
            onvalue=True, offvalue=False, fg_color=CYAN, hover_color=CYAN,
            border_color="#2a3a50", checkmark_color="#031018",
            text_color=TEXT, font=("Microsoft YaHei UI", 11)
        ).grid(row=4, column=0, sticky="w", pady=(0, 3))
        ToolTip(export_box,
                "导出到存档所在 saves 目录，不写入 world 内部；\n"
                "生成结束后在后台线程执行，UI 不会卡死。")

    def _build_tab_network(self, tab):
        f = self._tab_scroll(tab)
        pad = {"padx": 4, "pady": (0, 4)}

        self._label(f, "HTTP / HTTPS 代理（可留空）").grid(row=0, column=0, sticky="w", **pad)
        row = ctk.CTkFrame(f, fg_color="transparent")
        row.grid(row=1, column=0, sticky="ew", pady=(0, 4))
        row.grid_columnconfigure(0, weight=1)
        self.v_proxy = tk.StringVar()
        self._entry(row, self.v_proxy, "http://127.0.0.1:7890").grid(row=0, column=0, sticky="ew")
        ctk.CTkButton(row, text="自动探测", width=70, height=32, fg_color=CARD,
                      hover_color="#1b2836", border_width=1, border_color="#233043",
                      text_color=CYAN, command=self._auto_detect_proxy).grid(
                          row=0, column=1, padx=(6, 0))
        self.lbl_proxy_status = ctk.CTkLabel(
            f, text="代理只注入本次生成，退出后恢复系统环境。",
            font=("Microsoft YaHei UI", 9), text_color=DIM, anchor="w")
        self.lbl_proxy_status.grid(row=2, column=0, sticky="w", pady=(0, 8))

        self._label(f, "远程服务器直传（SFTP）").grid(row=3, column=0, sticky="w", **pad)
        server = ctk.CTkFrame(f, fg_color="transparent")
        server.grid(row=4, column=0, sticky="ew", pady=(0, 4))
        server.grid_columnconfigure(0, weight=1)
        self.v_sftp_host = tk.StringVar()
        self.v_sftp_port = tk.StringVar(value="22")
        self.v_sftp_user = tk.StringVar(value="root")
        ctk.CTkEntry(server, textvariable=self.v_sftp_host, placeholder_text="服务器 IP",
                     height=30, fg_color=CARD, border_color="#233043",
                     text_color=TEXT).grid(row=0, column=0, sticky="ew")
        ctk.CTkEntry(server, textvariable=self.v_sftp_port, width=52, height=30,
                     fg_color=CARD, border_color="#233043",
                     text_color=TEXT).grid(row=0, column=1, padx=(4, 0))
        ctk.CTkEntry(server, textvariable=self.v_sftp_user, width=86, height=30,
                     fg_color=CARD, border_color="#233043",
                     text_color=TEXT).grid(row=0, column=2, padx=(4, 0))

        self.v_sftp_password = tk.StringVar()
        self.v_sftp_key = tk.StringVar()
        keyrow = ctk.CTkFrame(f, fg_color="transparent")
        keyrow.grid(row=5, column=0, sticky="ew", pady=(0, 4))
        keyrow.grid_columnconfigure(0, weight=1)
        ctk.CTkEntry(keyrow, textvariable=self.v_sftp_password, placeholder_text="密码（不填则用密钥）",
                     show="*", height=30, fg_color=CARD, border_color="#233043",
                     text_color=TEXT).grid(row=0, column=0, sticky="ew")
        ctk.CTkButton(keyrow, text="密钥", width=54, height=30, fg_color=CARD,
                      hover_color="#1b2836", border_width=1, border_color="#233043",
                      text_color=CYAN, command=self._browse_sftp_key).grid(
                          row=0, column=1, padx=(4, 0))

        self.v_sftp_remote = tk.StringVar(value="/root/server/world")
        ctk.CTkEntry(f, textvariable=self.v_sftp_remote,
                     placeholder_text="远程 MC 存档目录 /root/server/world",
                     height=30, fg_color=CARD, border_color="#233043",
                     text_color=TEXT).grid(row=6, column=0, sticky="ew", pady=(0, 4))

        sfrow = ctk.CTkFrame(f, fg_color="transparent")
        sfrow.grid(row=7, column=0, sticky="ew", pady=(0, 2))
        sfrow.grid_columnconfigure(0, weight=1)
        self.v_sftp_auto = tk.BooleanVar(value=False)
        ctk.CTkSwitch(sfrow, text="生成后自动上传", variable=self.v_sftp_auto,
                      progress_color=CYAN, text_color=TEXT,
                      font=("Microsoft YaHei UI", 9)).grid(row=0, column=0, sticky="w")
        ctk.CTkButton(sfrow, text="测试连接", width=70, height=28, fg_color=CARD,
                      hover_color="#1b2836", border_width=1, border_color="#233043",
                      text_color=GREEN, command=self._test_sftp).grid(row=0, column=1, padx=(4, 0))
        self.lbl_sftp_status = ctk.CTkLabel(
            f, text="支持断点续传；只上传 zip 压缩包，不执行远端解压、重启或接管命令。大文件失败会保留 .part。",
            font=("Microsoft YaHei UI", 8), text_color=DIM, anchor="w")
        self.lbl_sftp_status.grid(row=8, column=0, sticky="w", pady=(0, 6))

        self._label(f, "Overpass 缓存").grid(row=9, column=0, sticky="w", **pad)
        cache_row = ctk.CTkFrame(f, fg_color="transparent")
        cache_row.grid(row=10, column=0, sticky="ew", pady=(0, 4))
        cache_row.grid_columnconfigure(0, weight=1)
        self.lbl_cache = ctk.CTkLabel(
            cache_row, text="缓存目录：跟随存档父目录", text_color=DIM,
            font=("Microsoft YaHei UI", 8), anchor="w")
        self.lbl_cache.grid(row=0, column=0, sticky="w")
        ctk.CTkButton(cache_row, text="清理缓存", width=78, height=28,
                      fg_color="#2a1c22", hover_color="#3a252c",
                      text_color="#ff9b9b", command=self._clear_cache).grid(
                          row=0, column=1, padx=(6, 0))
        ctk.CTkButton(f, text="打开 plugins 插件目录", height=30,
                      fg_color=CARD, hover_color="#1b2836", border_width=1,
                      border_color="#233043", text_color=VIOLET,
                      command=self._open_plugins).grid(row=11, column=0,
                                                       sticky="ew", pady=(0, 4))

    def _auto_detect_proxy(self):
        self.lbl_proxy_status.configure(text="正在探测本机代理端口…", text_color=CYAN)
        def worker():
            try:
                urls = core.detect_proxy_candidates()
            except Exception:
                urls = []
            self.after(0, lambda: self._on_proxy_detected(urls))
        threading.Thread(target=worker, daemon=True).start()

    def _on_proxy_detected(self, urls):
        if urls:
            self.v_proxy.set(urls[0])
            self.lbl_proxy_status.configure(
                text="发现代理：%s（已填入，可手动修改）" % urls[0], text_color=GREEN)
            self._append_log("[+] 自动探测代理：%s\n" % ", ".join(urls[:4]))
        else:
            self.lbl_proxy_status.configure(text="没有探测到常见本地代理端口。",
                                            text_color="#ffb648")

    def _clear_cache(self):
        save_path = self.v_save.get().strip()
        cache_dir = os.path.dirname(os.path.abspath(os.path.expanduser(save_path))) if save_path else APP_DIR
        if not messagebox.askyesno("清理缓存", "将删除目录中的 osm_v2_*.json 缓存：\n%s\n继续吗？" % cache_dir):
            return
        count, total = core.clear_osm_cache(cache_dir,
                                            emit=lambda msg: self._append_log(msg + "\n"))
        messagebox.showinfo("清理完成", "删除 %d 个缓存文件，释放 %.1f KB。" % (count, total / 1024.0))

    def _open_plugins(self):
        path = os.path.join(APP_DIR, "plugins")
        try:
            os.makedirs(path, exist_ok=True)
        except Exception as exc:
            messagebox.showwarning("打不开", str(exc))
            return
        self._open_path(path)

    def _browse_sftp_key(self):
        path = filedialog.askopenfilename(
            title="选择 SSH 私钥",
            filetypes=[("私钥", "*.*"), ("所有文件", "*.*")])
        if path:
            self.v_sftp_key.set(path)

    def _sftp_values(self):
        return {
            "host": self.v_sftp_host.get().strip(),
            "port": int(self.v_sftp_port.get().strip() or 22),
            "user": self.v_sftp_user.get().strip() or "root",
            "password": self.v_sftp_password.get(),
            "key": self.v_sftp_key.get().strip(),
            "remote": self.v_sftp_remote.get().strip() or "/root/server/world",
            "sftp_remote_dir": self.v_sftp_remote.get().strip() or "/root/server/world",
            "auto": bool(self.v_sftp_auto.get()),
            "sftp_auto": bool(self.v_sftp_auto.get()),
        }

    def _sftp_client(self, cfg):
        if paramiko is None:
            raise RuntimeError("未安装 paramiko，请先执行：pip install paramiko")
        host = cfg.get("host") or ""
        if not host:
            raise ValueError("服务器 IP 不能为空")
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        pkey = None
        key_path = cfg.get("key") or ""
        if key_path:
            for cls in (getattr(paramiko, "RSAKey", None),
                        getattr(paramiko, "Ed25519Key", None),
                        getattr(paramiko, "ECDSAKey", None),
                        getattr(paramiko, "DSSKey", None)):
                if cls is None:
                    continue
                try:
                    pkey = cls.from_private_key_file(key_path)
                    break
                except Exception:
                    pkey = None
            if pkey is None and not cfg.get("password"):
                raise RuntimeError("私钥读取失败，且没有填写密码")
        client.connect(
            hostname=host, port=int(cfg.get("port") or 22),
            username=cfg.get("user") or "root",
            password=cfg.get("password") or None,
            pkey=pkey, timeout=15, banner_timeout=15, auth_timeout=15,
            look_for_keys=not bool(pkey), allow_agent=not bool(pkey))
        return client, client.open_sftp()

    @staticmethod
    def _sftp_makedirs(sftp, remote_dir):
        """只用 SFTP 协议逐级建目录，不执行任何远端 shell 命令。"""
        remote_dir = str(remote_dir or "/").replace("\\", "/")
        if not remote_dir.startswith("/"):
            remote_dir = "/" + remote_dir
        current = ""
        for part in [p for p in remote_dir.split("/") if p]:
            current += "/" + part
            try:
                sftp.stat(current)
            except IOError:
                try:
                    sftp.mkdir(current)
                except IOError:
                    # 并发/权限场景再 stat 一次，仍失败就交给后续上传报错
                    sftp.stat(current)

    def _sftp_progress(self, pct, speed, eta, msg=""):
        self.log_queue.put(("__sftp_progress__", (pct, speed, eta, msg)))

    def _test_sftp(self):
        try:
            cfg = self._sftp_values()
        except Exception as exc:
            messagebox.showwarning("参数错误", str(exc))
            return
        self.lbl_sftp_status.configure(text="正在连接 %s…" % cfg["host"], text_color=CYAN)
        def worker():
            err = ""
            detail = ""
            client = None
            try:
                client, sftp = self._sftp_client(cfg)
                try:
                    st = sftp.stat(cfg["remote"])
                    detail = "目录存在，可写测试需生成时验证"
                except IOError:
                    detail = "目录不存在，上传时会自动 mkdir -p"
                sftp.close()
            except Exception as exc:
                err = "%s: %s" % (type(exc).__name__, str(exc)[:180])
            finally:
                if client is not None:
                    try: client.close()
                    except Exception: pass
            self.after(0, lambda: self._on_sftp_test(err, detail, cfg["remote"]))
        threading.Thread(target=worker, daemon=True).start()

    def _on_sftp_test(self, err, detail, remote):
        if err:
            self.lbl_sftp_status.configure(text="连接失败：%s" % err, text_color="#ff7a7a")
        else:
            self.lbl_sftp_status.configure(text="连接成功 · %s · %s" % (remote, detail),
                                           text_color=GREEN)

    def _sftp_upload(self, cfg, result):
        """把 result.world_dir/region 压缩后 SFTP 上传，支持 .part 断点续传与 3 次重试。"""
        world_dir = result.get("world_dir") or ""
        region_dir = os.path.join(world_dir, "region")
        if not os.path.isdir(region_dir):
            raise RuntimeError("找不到 region 目录：%s" % region_dir)
        remote_dir = cfg.get("sftp_remote_dir") or cfg.get("remote") or "/root/server/world"
        archive = tempfile.mktemp(prefix="mc_osm_region_", suffix=".zip")
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
            for root, _dirs, files in os.walk(region_dir):
                for name in files:
                    src = os.path.join(root, name)
                    arc = os.path.relpath(src, world_dir)
                    zf.write(src, arc)
        local_size = max(1, os.path.getsize(archive))
        remote_zip = posixpath.join(remote_dir, ".mc_osm_upload_%d.zip" % int(time.time()))
        remote_part = remote_zip + ".part"
        last_err = None
        self._sftp_progress(0, 0.0, 0, "准备上传")
        try:
            for attempt in range(3):
                client = None
                sftp = None
                try:
                    client, sftp = self._sftp_client(cfg)
                    self._sftp_makedirs(sftp, remote_dir)
                    try:
                        offset = int(sftp.stat(remote_part).st_size)
                    except IOError:
                        offset = 0
                    if offset > local_size:
                        sftp.remove(remote_part)
                        offset = 0
                    start = time.time()
                    sent = offset
                    with open(archive, "rb") as fp:
                        fp.seek(offset)
                        with sftp.open(remote_part, "ab") as rf:
                            try:
                                rf.set_pipelined(True)
                            except Exception:
                                pass
                            while True:
                                chunk = fp.read(512 * 1024)
                                if not chunk:
                                    break
                                rf.write(chunk)
                                sent += len(chunk)
                                elapsed = max(0.001, time.time() - start)
                                speed = (sent - offset) / elapsed / (1024.0 * 1024.0)
                                eta = (local_size - sent) / max(0.01, speed * 1024.0 * 1024.0)
                                self._sftp_progress(
                                    sent * 100.0 / local_size, speed, eta)
                    try:
                        sftp.remove(remote_zip)
                    except IOError:
                        pass
                    sftp.rename(remote_part, remote_zip)
                    # 纯 SFTP：只上传 zip，不执行远端解压、重启或任何接管命令
                    self._sftp_progress(100, 0.0, 0, "上传完成（纯 SFTP，未执行远端命令）")
                    self.log_queue.put("[+] SFTP 上传完成：%s（仅上传压缩包，"
                                       "不执行远端解压/重启）\n" % remote_zip)
                    return {"remote": remote_dir, "zip": remote_zip,
                            "bytes": local_size, "attempts": attempt + 1,
                            "remote_commands": False}
                except Exception as exc:
                    last_err = exc
                    if attempt < 2:
                        wait = 2 ** attempt
                        self.log_queue.put("[!] SFTP 第 %d 次失败：%s；%ds 后续传 .part\n"
                                           % (attempt + 1, str(exc)[:180], wait))
                        time.sleep(wait)
                finally:
                    if sftp is not None:
                        try: sftp.close()
                        except Exception: pass
                    if client is not None:
                        try: client.close()
                        except Exception: pass
            raise RuntimeError("SFTP 上传失败（已重试 3 次）：%s" % last_err)
        finally:
            self._sftp_progress(None, 0.0, 0, "")
            try:
                os.remove(archive)
            except OSError:
                pass

    def _open_path(self, path):
        try:
            if platform.system() == "Windows":
                os.startfile(path)
            elif platform.system() == "Darwin":
                subprocess.Popen(["open", path])
            else:
                subprocess.Popen(["xdg-open", path])
        except Exception as exc:
            messagebox.showwarning("打不开", "无法打开：\n%s" % exc)

    # ------------------------------------------------------------ 插件市场

    def _ensure_bundled_plugins(self):
        """
        单文件 EXE 首次启动时，把 _MEIPASS/plugins 中的官方插件释放到
        exe 同级 plugins/；同时把内置 plugins.json 复制成可写的本地缓存。
        这样用户下载 EXE 后即使完全断网，插件市场也能看到并启用官方插件。
        """
        if os.path.abspath(PLUGIN_BUNDLED_DIR) == os.path.abspath(PLUGIN_DIR):
            return
        try:
            os.makedirs(PLUGIN_DIR, exist_ok=True)
        except Exception as exc:
            self._append_log("[!] 无法创建插件目录，内置插件暂不可用：%s\n" % exc)
            return
        try:
            if os.path.isdir(PLUGIN_BUNDLED_DIR):
                for fn in sorted(os.listdir(PLUGIN_BUNDLED_DIR)):
                    if fn == "config.json":
                        src = os.path.join(PLUGIN_BUNDLED_DIR, fn)
                        dst = os.path.join(PLUGIN_DIR, fn)
                        if os.path.isfile(src) and not os.path.isfile(dst):
                            shutil.copy2(src, dst)
                        continue
                    if (not fn.endswith(".py") or fn == "plugin_template.py"
                            or fn.startswith("_")):
                        continue
                    src = os.path.join(PLUGIN_BUNDLED_DIR, fn)
                    dst = os.path.join(PLUGIN_DIR, fn)
                    if os.path.isfile(src) and not os.path.isfile(dst):
                        shutil.copy2(src, dst)
        except Exception as exc:
            self._append_log("[!] 释放内置插件失败：%s\n" % exc)
        try:
            if (os.path.isfile(PLUGIN_INDEX_BUNDLED)
                    and not os.path.isfile(PLUGIN_INDEX_CACHE)):
                shutil.copy2(PLUGIN_INDEX_BUNDLED, PLUGIN_INDEX_CACHE)
        except Exception as exc:
            self._append_log("[!] 写入本地插件索引缓存失败：%s\n" % exc)

    def _init_plugin_manager(self):
        """在主线程初始化插件管理器；扫描异常不会拖垮主窗口。"""
        if self.plugin_manager is not None:
            return
        self._ensure_bundled_plugins()
        try:
            os.makedirs(PLUGIN_DIR, exist_ok=True)
        except Exception as exc:
            self._append_log("[!] 无法创建插件目录：%s\n" % exc)
        enabled = self.cfg.get("enabled_plugins")
        if enabled is not None:
            enabled = [str(v) for v in enabled]
        try:
            self.plugin_manager = core.PluginManager(
                plugin_dir=PLUGIN_DIR, enabled=enabled,
                emit=lambda msg: self.log_queue.put(str(msg) + "\n"))
        except Exception:
            self.plugin_manager = None
            self._append_log("[x] 插件管理器初始化失败：\n%s\n" % traceback.format_exc())
        if enabled is not None:
            self.enabled_plugins = set(enabled)

    def _build_tab_plugins(self, tab):
        outer = ctk.CTkFrame(tab, fg_color="transparent")
        outer.pack(fill="both", expand=True, padx=4, pady=4)
        outer.grid_columnconfigure(0, weight=1)
        outer.grid_rowconfigure(4, weight=1)

        head = ctk.CTkFrame(outer, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", pady=(2, 4))
        head.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(head, text="插件市场", anchor="w",
                     font=("Microsoft YaHei UI", 16, "bold"),
                     text_color=CYAN).grid(row=0, column=0, sticky="w")
        ctk.CTkButton(head, text="GitHub", width=58, height=26,
                      fg_color=CARD, hover_color="#1b2836", border_width=1,
                      border_color="#233043", text_color=DIM,
                      font=("Microsoft YaHei UI", 9),
                      command=lambda: webbrowser.open(PLUGIN_REPO_URL)
                      ).grid(row=0, column=1, sticky="e")

        self.market_search_var = tk.StringVar()
        search = ctk.CTkEntry(outer, textvariable=self.market_search_var,
                              placeholder_text="搜索插件名 / 作者 / 描述…",
                              height=32, fg_color=CARD, border_color="#233043",
                              text_color=TEXT, corner_radius=8)
        search.grid(row=1, column=0, sticky="ew", pady=(0, 5))

        filter_row = ctk.CTkFrame(outer, fg_color="transparent")
        filter_row.grid(row=2, column=0, sticky="ew", pady=(0, 4))
        filter_row.grid_columnconfigure(0, weight=1)
        self.market_filter_var = tk.StringVar(value="全部")
        self.market_filter = ctk.CTkOptionMenu(
            filter_row, values=["全部", "已安装", "未安装"],
            variable=self.market_filter_var, width=100, height=30,
            fg_color=CARD, button_color="#1b2836", button_hover_color="#233043",
            text_color=CYAN, font=("Microsoft YaHei UI", 10),
            command=lambda _v: self._refresh_market_cards())
        self.market_filter.grid(row=0, column=0, sticky="w")
        self.market_status_var = tk.StringVar(value="等待同步插件索引…")
        ctk.CTkLabel(filter_row, textvariable=self.market_status_var, anchor="e",
                     font=("Microsoft YaHei UI", 9), text_color=DIM
                     ).grid(row=0, column=1, sticky="e")

        self.market_scroll = ctk.CTkScrollableFrame(
            outer, fg_color=PANEL_2, corner_radius=10,
            border_width=1, border_color="#1e2b3d")
        self.market_scroll.grid(row=4, column=0, sticky="nsew", pady=(2, 4))
        self.market_scroll.grid_columnconfigure(0, weight=1)

        foot = ctk.CTkFrame(outer, fg_color="transparent")
        foot.grid(row=5, column=0, sticky="ew", pady=(2, 2))
        foot.grid_columnconfigure(0, weight=1)
        self.market_count_label = ctk.CTkLabel(
            foot, text="0 个插件", anchor="w",
            font=("Microsoft YaHei UI", 9), text_color=DIM)
        self.market_count_label.grid(row=0, column=0, sticky="w")
        ctk.CTkButton(foot, text="🔄 刷新索引", width=92, height=26,
                      fg_color=CARD, hover_color="#1b2836", border_width=1,
                      border_color="#233043", text_color=CYAN,
                      font=("Microsoft YaHei UI", 9),
                      command=self._refresh_market_index
                      ).grid(row=0, column=1, padx=(4, 0))
        ctk.CTkButton(foot, text="插件目录", width=70, height=26,
                      fg_color=CARD, hover_color="#1b2836", border_width=1,
                      border_color="#233043", text_color=CYAN,
                      font=("Microsoft YaHei UI", 9),
                      command=lambda: self._open_path(PLUGIN_DIR)
                      ).grid(row=0, column=2, padx=(4, 0))

        ToolTip(search, "支持搜索插件 ID、名称、作者和描述。")
        self.market_search_var.trace_add(
            "write", lambda *_args: self._refresh_market_cards())
        self.plugin_index = self._read_local_plugin_index()
        self.after(350, self._refresh_market_cards)
        self.after(900, self._load_plugin_index_async)

    @staticmethod
    def _read_json_file(path):
        try:
            with open(path, "r", encoding="utf-8") as fp:
                return json.load(fp)
        except Exception:
            return None

    @staticmethod
    def _write_json_file(path, data):
        try:
            parent = os.path.dirname(os.path.abspath(path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fp:
                json.dump(data, fp, ensure_ascii=False, indent=2)
                fp.write("\n")
            os.replace(tmp, path)
            return True
        except Exception:
            return False

    @staticmethod
    def _normalize_index_payload(raw):
        if isinstance(raw, dict):
            raw = raw.get("plugins") or raw.get("data") or []
        if not isinstance(raw, list):
            return []
        out = []
        for item in raw:
            if isinstance(item, dict) and item.get("id"):
                out.append(dict(item))
        return out

    def _read_local_plugin_index(self):
        for path in (PLUGIN_INDEX_CACHE, PLUGIN_INDEX_BUNDLED):
            raw = self._read_json_file(path)
            entries = self._normalize_index_payload(raw)
            if entries:
                self.plugin_index_source = "本地索引"
                return entries
        return []

    def _refresh_market_index(self):
        """刷新按钮入口：任何异常都回退到本地缓存，不弹错误框。"""
        try:
            self._load_plugin_index_async(force=True)
        except Exception as exc:
            self._market_loading = False
            entries = self._read_local_plugin_index()
            try:
                self._apply_plugin_index(
                    entries, "本地缓存" if entries else "本地",
                    "%s: %s" % (type(exc).__name__, str(exc)[:160]))
            except Exception:
                pass
            self._append_log("[!] 刷新索引异常，已静默回退本地缓存：%s\n" % exc)

    def _load_plugin_index_async(self, force=False):
        if self._market_loading:
            return
        if not force and self.plugin_index:
            # 已有本地缓存也仍然尝试一次后台刷新；这里只防止重复点按钮。
            pass
        self._market_loading = True
        self.market_status_var.set("正在同步云端插件索引…")

        def worker():
            entries = []
            source = "本地"
            error = ""
            try:
                if requests is not None:
                    resp = requests.get(
                        PLUGIN_INDEX_URL, timeout=PLUGIN_INDEX_TIMEOUT,
                        headers={"User-Agent": "%s/%s" % (PROJECT_NAME, CURRENT_VERSION)})
                    resp.raise_for_status()
                    raw = resp.json()
                else:
                    req = urllib.request.Request(
                        PLUGIN_INDEX_URL,
                        headers={"User-Agent": "%s/%s" % (PROJECT_NAME, CURRENT_VERSION)})
                    with urllib.request.urlopen(req, timeout=PLUGIN_INDEX_TIMEOUT) as resp:
                        raw = json.loads(resp.read().decode("utf-8"))
                entries = self._normalize_index_payload(raw)
                if not entries:
                    raise ValueError("plugins.json 没有有效插件条目")
                source = "云端索引"
                self._write_json_file(PLUGIN_INDEX_CACHE, raw)
            except Exception as exc:
                error = "%s: %s" % (type(exc).__name__, str(exc)[:180])
                raw = self._read_json_file(PLUGIN_INDEX_CACHE)
                if raw is None:
                    raw = self._read_json_file(PLUGIN_INDEX_BUNDLED)
                entries = self._normalize_index_payload(raw)
                source = "本地缓存" if entries else "本地"
            try:
                self.after(0, lambda: self._apply_plugin_index(entries, source, error))
            except Exception:
                # 窗口已关闭或 Tk 主循环已退出时不再尝试更新 UI。
                pass

        try:
            threading.Thread(target=worker, daemon=True).start()
        except Exception as exc:
            self._market_loading = False
            entries = self._read_local_plugin_index()
            try:
                self._apply_plugin_index(
                    entries, "本地缓存" if entries else "本地",
                    "%s: %s" % (type(exc).__name__, str(exc)[:160]))
            except Exception:
                pass

    def _apply_plugin_index(self, entries, source, error=""):
        self._market_loading = False
        self.plugin_index = entries or []
        self.plugin_index_source = source
        self._market_last_error = error
        if self.plugin_manager is not None:
            try:
                self.plugin_manager.scan(force=False)
            except Exception:
                self._append_log("[x] 插件目录扫描失败：\n%s\n" % traceback.format_exc())
        if error and not entries:
            self.market_status_var.set("离线模式 · 只显示本地插件")
        elif error:
            self.market_status_var.set("%s · %d 个" % (source, len(entries)))
        else:
            self.market_status_var.set("%s · %d 个" % (source, len(entries)))
        if error:
            self._append_log("[!] 插件索引同步失败，已回退%s：%s\n" % (source, error))
        self._refresh_market_cards()

    def _plugin_file_name(self, entry):
        name = os.path.basename(str(entry.get("file") or "").replace("\\", "/"))
        if not name:
            name = str(entry.get("id") or "plugin") + ".py"
        if not name.lower().endswith(".py"):
            name += ".py"
        name = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
        return name or "plugin.py"

    def _plugin_path(self, entry):
        return os.path.join(PLUGIN_DIR, self._plugin_file_name(entry))

    def _plugin_key(self, entry):
        return os.path.splitext(self._plugin_file_name(entry))[0]

    def _plugin_installed(self, entry):
        return os.path.isfile(self._plugin_path(entry))

    def _plugin_entry_enabled(self, entry):
        if self.cfg.get("enabled_plugins") is None:
            return True
        pid = str(entry.get("id") or "")
        key = self._plugin_key(entry)
        return pid in self.enabled_plugins or key in self.enabled_plugins

    def _market_entries(self):
        entries = []
        seen = set()
        for raw in list(self.plugin_index or []):
            if not isinstance(raw, dict):
                continue
            entry = dict(raw)
            entry["id"] = str(entry.get("id") or self._plugin_key(entry))
            entry["file"] = self._plugin_file_name(entry)
            key = self._plugin_key(entry)
            if key in seen:
                continue
            seen.add(key)
            entries.append(entry)
        # 索引里没有、但用户手工放进 plugins/ 的本地插件也要显示。
        try:
            for fn in sorted(os.listdir(PLUGIN_DIR)):
                if not fn.endswith(".py") or fn == "plugin_template.py" or fn.startswith("_"):
                    continue
                stem = os.path.splitext(fn)[0]
                if stem in seen:
                    continue
                entries.append({
                    "id": stem, "name": stem, "author": "本地",
                    "version": "local", "description": "本地插件文件，未在云端索引中登记。",
                    "file": fn, "download_url": "", "category": "本地",
                })
                seen.add(stem)
        except Exception:
            pass
        for entry in entries:
            entry["installed"] = self._plugin_installed(entry)
            entry["enabled"] = self._plugin_entry_enabled(entry)
        return entries

    def _refresh_market_cards(self):
        if not hasattr(self, "market_scroll"):
            return
        try:
            for child in list(self.market_scroll.winfo_children()):
                child.destroy()
        except Exception:
            return
        query = (self.market_search_var.get() if hasattr(self, "market_search_var")
                 else "").strip().lower()
        mode = self.market_filter_var.get() if hasattr(self, "market_filter_var") else "全部"
        all_entries = self._market_entries()
        shown = []
        for entry in all_entries:
            haystack = " ".join(str(entry.get(k, "")) for k in
                                ("id", "name", "author", "description", "category")).lower()
            if query and query not in haystack:
                continue
            if mode == "已安装" and not entry.get("installed"):
                continue
            if mode == "未安装" and entry.get("installed"):
                continue
            shown.append(entry)
        if not shown:
            tip = ("没有匹配的插件。" if all_entries else
                   "还没有插件索引。点击“刷新索引”，或把 .py 放进插件目录。")
            ctk.CTkLabel(self.market_scroll, text=tip, text_color=DIM,
                         font=("Microsoft YaHei UI", 10)).pack(pady=24)
        for entry in shown:
            self._build_market_card(entry)
        try:
            self.market_count_label.configure(
                text="%d / %d 个插件 · %s" % (len(shown), len(all_entries),
                                              self.plugin_index_source))
        except Exception:
            pass

    def _build_market_card(self, entry):
        card = ctk.CTkFrame(self.market_scroll, fg_color=CARD, corner_radius=10,
                            border_width=1, border_color="#1e2b3d")
        card.pack(fill="x", padx=2, pady=4)
        card.grid_columnconfigure(0, weight=1)
        card.grid_columnconfigure(1, weight=0)

        info = ctk.CTkFrame(card, fg_color="transparent")
        info.grid(row=0, column=0, sticky="nsew", padx=(10, 4), pady=8)
        info.grid_columnconfigure(0, weight=1)
        title = "%s  ·  v%s" % (entry.get("name") or entry.get("id"),
                                entry.get("version") or "?")
        ctk.CTkLabel(info, text=title, anchor="w",
                     font=("Microsoft YaHei UI", 11, "bold"),
                     text_color=TEXT).grid(row=0, column=0, sticky="w")
        meta = "by %s  ·  %s" % (entry.get("author") or "unknown",
                                 entry.get("category") or "其他")
        ctk.CTkLabel(info, text=meta, anchor="w",
                     font=("Microsoft YaHei UI", 9), text_color=DIM
                     ).grid(row=1, column=0, sticky="w", pady=(1, 2))
        desc = str(entry.get("description") or "").strip()
        if len(desc) > 120:
            desc = desc[:117] + "…"
        ctk.CTkLabel(info, text=desc or "（暂无描述）", anchor="w", justify="left",
                     wraplength=215, font=("Microsoft YaHei UI", 9),
                     text_color=DIM).grid(row=2, column=0, sticky="w")

        action = ctk.CTkFrame(card, fg_color="transparent")
        action.grid(row=0, column=1, sticky="e", padx=(2, 8), pady=8)
        if entry.get("installed"):
            var = tk.BooleanVar(value=bool(entry.get("enabled")))
            switch = ctk.CTkSwitch(
                action, text="启用", variable=var, width=76, height=26,
                progress_color=CYAN, text_color=TEXT,
                font=("Microsoft YaHei UI", 9))
            switch.configure(command=lambda e=entry, v=var: self._on_market_toggle(e, v))
            switch.grid(row=0, column=0, sticky="e")
            schema = []
            if self.plugin_manager is not None:
                try:
                    schema = self.plugin_manager.get_config_schema(self._plugin_key(entry))
                except Exception:
                    schema = []
            if schema:
                ctk.CTkButton(
                    action, text="⚙️ 设置", width=66, height=24,
                    fg_color=CARD, hover_color="#1b2836", border_width=1,
                    border_color="#233043", text_color=CYAN,
                    font=("Microsoft YaHei UI", 9),
                    command=lambda e=entry: self._open_plugin_settings(e)
                ).grid(row=1, column=0, sticky="e", pady=(4, 0))
            if self.plugin_manager is not None:
                err = self.plugin_manager.errors.get(self._plugin_key(entry))
                if err:
                    ctk.CTkLabel(action, text="加载失败", text_color="#ff7a7a",
                                 font=("Microsoft YaHei UI", 8)
                                 ).grid(row=2, column=0, sticky="e", pady=(2, 0))
        else:
            key = self._plugin_key(entry)
            busy = key in self.plugin_downloading
            btn = ctk.CTkButton(
                action, text="下载中…" if busy else "下载", width=64, height=28,
                fg_color=CYAN if not busy else "#2a3a50",
                hover_color="#67f2ff", text_color="#031018",
                font=("Microsoft YaHei UI", 9, "bold"),
                state="disabled" if busy else "normal",
                command=lambda e=entry: self._download_plugin(e))
            btn.grid(row=0, column=0, sticky="e")

    def _open_plugin_settings(self, entry):
        """根据插件 PLUGIN_CONFIG / plugins/config.json 动态生成参数弹窗。"""
        key = self._plugin_key(entry)
        if self.plugin_manager is None:
            messagebox.showwarning("插件未就绪", "插件管理器还没有初始化，请稍后重试。")
            return
        try:
            schema = self.plugin_manager.get_config_schema(key)
            values = self.plugin_manager.get_settings(key)
        except Exception as exc:
            messagebox.showerror("参数读取失败", str(exc))
            return
        if not schema:
            messagebox.showinfo("没有参数", "插件 %s 没有声明可配置参数。" % key)
            return

        top = ctk.CTkToplevel(self)
        top.title("⚙️ %s · 插件参数" % (entry.get("name") or key))
        top.geometry("548x%d" % min(720, 210 + len(schema) * 86))
        top.minsize(480, 300)
        top.configure(fg_color=PANEL)
        top.transient(self)
        top.grab_set()
        top.protocol("WM_DELETE_WINDOW", top.destroy)

        ctk.CTkLabel(top, text=entry.get("name") or key,
                     font=("Microsoft YaHei UI", 16, "bold"),
                     text_color=CYAN).pack(anchor="w", padx=22, pady=(18, 2))
        ctk.CTkLabel(
            top, text="参数会写入 plugins/config.json，并在生成世界时传给插件。",
            font=("Microsoft YaHei UI", 9), text_color=DIM, anchor="w",
            wraplength=500, justify="left").pack(anchor="w", padx=22, pady=(0, 8))

        form = ctk.CTkScrollableFrame(top, fg_color=PANEL_2, corner_radius=10,
                                      border_width=1, border_color="#1e2b3d")
        form.pack(fill="both", expand=True, padx=18, pady=(0, 8))
        form.grid_columnconfigure(0, weight=1)

        variables = {}
        choice_maps = {}
        for row, spec in enumerate(schema):
            key_name = spec.get("key")
            kind = spec.get("type", "str")
            default = spec.get("default")
            current = values.get(key_name, default)
            box = ctk.CTkFrame(form, fg_color="transparent")
            box.grid(row=row, column=0, sticky="ew", padx=8, pady=(8, 3))
            box.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(box, text=spec.get("label") or key_name, anchor="w",
                         font=("Microsoft YaHei UI", 11, "bold"),
                         text_color=TEXT).grid(row=0, column=0, sticky="w")
            if kind == "choice":
                labels = []
                mapping = {}
                for choice in spec.get("choices", []):
                    value = str(choice.get("value"))
                    label = str(choice.get("label") or value)
                    labels.append(label)
                    mapping[label] = value
                selected = next((label for label, value in mapping.items()
                                 if value == str(current)), labels[0] if labels else "")
                var = tk.StringVar(value=selected)
                widget = ctk.CTkOptionMenu(
                    box, values=labels or [""], variable=var, height=32,
                    fg_color=CARD, button_color="#1b2836",
                    button_hover_color="#233043", text_color=TEXT,
                    dropdown_fg_color=PANEL, dropdown_text_color=TEXT,
                    corner_radius=8)
                variables[key_name] = var
                choice_maps[key_name] = mapping
            elif kind == "bool":
                var = tk.BooleanVar(value=bool(current))
                widget = ctk.CTkSwitch(
                    box, text="开启", variable=var, progress_color=CYAN,
                    text_color=TEXT, font=("Microsoft YaHei UI", 10))
                variables[key_name] = var
            else:
                var = tk.StringVar(value="" if current is None else str(current))
                widget = ctk.CTkEntry(
                    box, textvariable=var, height=32, fg_color=CARD,
                    border_color="#233043", text_color=TEXT, corner_radius=8,
                    placeholder_text=spec.get("placeholder") or "")
                variables[key_name] = var
            widget.grid(row=1, column=0, sticky="ew", pady=(4, 0))
            help_text = spec.get("help") or ""
            if help_text:
                ctk.CTkLabel(box, text=help_text, anchor="w", justify="left",
                             wraplength=470, font=("Microsoft YaHei UI", 8),
                             text_color=DIM).grid(row=2, column=0, sticky="w", pady=(2, 0))

        def reset_defaults():
            for spec in schema:
                key_name = spec.get("key")
                default = spec.get("default")
                if spec.get("type") == "choice":
                    mapping = choice_maps.get(key_name, {})
                    for label, value in mapping.items():
                        if value == str(default):
                            variables[key_name].set(label)
                            break
                elif spec.get("type") == "bool":
                    variables[key_name].set(bool(default))
                else:
                    variables[key_name].set("" if default is None else str(default))

        def save_settings():
            payload = {}
            for spec in schema:
                key_name = spec.get("key")
                kind = spec.get("type")
                if kind == "choice":
                    payload[key_name] = choice_maps.get(key_name, {}).get(
                        variables[key_name].get(), variables[key_name].get())
                elif kind == "bool":
                    payload[key_name] = bool(variables[key_name].get())
                else:
                    payload[key_name] = variables[key_name].get()
            try:
                updated = self.plugin_manager.update_settings(key, payload)
            except Exception as exc:
                messagebox.showerror("参数无效", str(exc), parent=top)
                return
            self.cfg["plugin_settings"] = self.plugin_manager.all_settings()
            self.cfgm.save(self.cfg)
            self._append_log("[+] 插件参数已保存：%s（%s）\n" % (
                entry.get("name") or key,
                ", ".join("%s=%s" % (k, v) for k, v in updated.items())))
            top.destroy()
            self._refresh_market_cards()

        foot = ctk.CTkFrame(top, fg_color="transparent")
        foot.pack(fill="x", padx=22, pady=(0, 16))
        ctk.CTkButton(foot, text="恢复默认", width=92, height=32,
                      fg_color=CARD, hover_color="#1b2836", border_width=1,
                      border_color="#233043", text_color=VIOLET,
                      command=reset_defaults).pack(side="left")
        ctk.CTkButton(foot, text="取消", width=76, height=32,
                      fg_color=CARD, hover_color="#1b2836", border_width=1,
                      border_color="#233043", text_color=DIM,
                      command=top.destroy).pack(side="right")
        ctk.CTkButton(foot, text="保存参数", width=96, height=32,
                      fg_color=CYAN, hover_color="#67f2ff", text_color="#031018",
                      font=("Microsoft YaHei UI", 10, "bold"),
                      command=save_settings).pack(side="right", padx=(0, 8))
        top.after(40, top.lift)

    def _plugin_settings_snapshot(self):
        if self.plugin_manager is not None:
            try:
                return self.plugin_manager.all_settings()
            except Exception:
                pass
        data = self.cfg.get("plugin_settings")
        return dict(data) if isinstance(data, dict) else {}

    def _persist_plugin_state(self):
        try:
            cfg = self._collect()
        except Exception:
            cfg = dict(self.cfg)
        cfg["enabled_plugins"] = sorted(self.enabled_plugins)
        self.cfg.update(cfg)
        if not self.cfgm.save(self.cfg):
            self._append_log("[!] 插件开关已生效，但 config.json 写入失败。\n")

    def _on_market_toggle(self, entry, variable):
        key = self._plugin_key(entry)
        pid = str(entry.get("id") or key)
        enabled = bool(variable.get())
        if enabled:
            self.enabled_plugins.add(pid)
            self.enabled_plugins.add(key)
        else:
            self.enabled_plugins.discard(pid)
            self.enabled_plugins.discard(key)
        if self.plugin_manager is not None:
            self.plugin_manager.set_enabled(key, enabled)
            self.plugin_manager.set_enabled(pid, enabled)
        self._persist_plugin_state()
        self._append_log("[+] 插件 %s：%s\n" % (
            entry.get("name") or key, "已启用" if enabled else "已关闭"))
        self.after(80, self._refresh_market_cards)

    def _http_get_bytes(self, url):
        if requests is not None:
            resp = requests.get(url, timeout=20,
                                headers={"User-Agent": "%s/%s" % (
                                    PROJECT_NAME, CURRENT_VERSION)})
            resp.raise_for_status()
            data = resp.content
        else:
            req = urllib.request.Request(
                url, headers={"User-Agent": "%s/%s" % (PROJECT_NAME, CURRENT_VERSION)})
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = resp.read(PLUGIN_MAX_BYTES + 1)
        if not data:
            raise RuntimeError("下载内容为空")
        if len(data) > PLUGIN_MAX_BYTES:
            raise RuntimeError("插件文件超过 2 MB 安全上限")
        return data

    def _download_plugin(self, entry):
        key = self._plugin_key(entry)
        if key in self.plugin_downloading:
            return
        if self._plugin_installed(entry):
            self._refresh_market_cards()
            return
        url = str(entry.get("download_url") or "").strip()
        if not url:
            messagebox.showwarning(
                "没有下载地址",
                "这个插件索引没有 download_url。\n请把 .py 手动放进：\n%s" % PLUGIN_DIR)
            return
        parsed_url = urllib.parse.urlparse(url)
        if parsed_url.scheme not in ("http", "https"):
            messagebox.showerror("下载地址不安全",
                                 "插件下载地址必须是 http/https：\n%s" % url[:300])
            return
        self.plugin_downloading.add(key)
        self._append_log("[>] 下载插件 %s…\n" % (entry.get("name") or key))
        self._refresh_market_cards()

        def worker():
            dest = self._plugin_path(entry)
            tmp = dest + ".part"
            try:
                os.makedirs(PLUGIN_DIR, exist_ok=True)
                data = self._http_get_bytes(url)
                expected = str(entry.get("sha256") or "").strip().lower()
                if expected:
                    actual = hashlib.sha256(data).hexdigest().lower()
                    if actual != expected:
                        raise RuntimeError("SHA256 校验失败：期望 %s，实际 %s" % (
                            expected[:16], actual[:16]))
                text = data.decode("utf-8-sig")
                compile(text, dest, "exec")
                with open(tmp, "wb") as fp:
                    fp.write(data)
                os.replace(tmp, dest)
            except Exception as exc:
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass
                self.after(0, lambda e=exc: self._finish_plugin_download(entry, dest, e))
                return
            self.after(0, lambda: self._finish_plugin_download(entry, dest, None))

        threading.Thread(target=worker, daemon=True).start()

    def _finish_plugin_download(self, entry, path, error=None):
        key = self._plugin_key(entry)
        self.plugin_downloading.discard(key)
        if error is not None:
            self._append_log("[x] 插件下载失败 %s：%s\n" % (
                entry.get("name") or key, error))
            messagebox.showerror("插件下载失败", "%s\n\n%s" % (
                entry.get("name") or key, str(error)[:300]))
            self._refresh_market_cards()
            return
        if self.plugin_manager is not None:
            try:
                self.plugin_manager.reload()
            except Exception:
                self._append_log("[x] 插件热加载失败：\n%s\n" % traceback.format_exc())
        pid = str(entry.get("id") or key)
        self.enabled_plugins.add(pid)
        self.enabled_plugins.add(key)
        if self.plugin_manager is not None:
            self.plugin_manager.set_enabled(key, True)
            self.plugin_manager.set_enabled(pid, True)
        self._persist_plugin_state()
        self._append_log("[+] 插件下载完成并已启用：%s（%s）\n" % (
            entry.get("name") or key, path))
        self._refresh_market_cards()
        messagebox.showinfo("插件已安装", "%s 已下载到：\n%s\n\n已自动启用，可直接生成世界。" % (
            entry.get("name") or key, path))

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
            "· 桌面增强：智能地名 / PBF / 增量保护 / 多进程 / 灰度切片\n"
            "· 生成后：卫星对比滑块 / 语音播报 / 队列持久化 / 代理管家\n"
            "· 网页控制台：demo/app.html（联想搜索 + 200m 选区 + Data Console）\n"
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
        ctk.CTkLabel(bar, text="日志过滤", font=("Microsoft YaHei UI", 9),
                     text_color=DIM).pack(side="right", padx=(0, 5))
        self.log_filter_var = tk.StringVar(value="全部")
        self.log_filter = ctk.CTkOptionMenu(
            bar, values=["全部", "成功", "警告", "错误"],
            variable=self.log_filter_var, width=88, height=28,
            fg_color=CARD, button_color="#1b2836", button_hover_color="#233043",
            text_color=CYAN, dropdown_fg_color=PANEL, dropdown_text_color=TEXT,
            font=("Microsoft YaHei UI", 9),
            command=self._on_log_filter_change)
        self.log_filter.pack(side="right", padx=(0, 8))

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

        self.preview_tabs = ctk.CTkTabview(
            self.preview_frame, fg_color=PANEL_2,
            segmented_button_fg_color=CARD, segmented_button_selected_color=CYAN,
            segmented_button_selected_hover_color=CYAN,
            segmented_button_unselected_color=CARD, text_color=TEXT,
            corner_radius=8, border_width=1, border_color="#1b2738")
        self.preview_tabs.pack(fill="both", expand=True, padx=2, pady=2)
        tab_2d = self.preview_tabs.add("2D 预览")
        tab_time = self.preview_tabs.add("时光机")

        self.preview_2d = ctk.CTkFrame(tab_2d, fg_color="transparent")
        self.preview_2d.pack(fill="both", expand=True)
        self.preview_2d.grid_rowconfigure(0, weight=1)
        self.preview_2d.grid_columnconfigure(0, weight=1)

        self.preview_label = ctk.CTkLabel(self.preview_2d, text="等待生成...",
                                          font=("Microsoft YaHei UI", 13), text_color=DIM)
        self.preview_label.grid(row=0, column=0)

        self.actions = ctk.CTkFrame(self.preview_2d, fg_color="transparent")
        self.actions.grid(row=1, column=0, pady=(0, 4))
        self.btn_folder = ctk.CTkButton(self.actions, text="打开存档", width=96, height=28,
                                        fg_color=CARD, hover_color="#1b2836",
                                        border_width=1, border_color="#233043",
                                        text_color=CYAN, command=self._open_folder)
        self.btn_folder.pack(side="left", padx=3)
        self.btn_game = ctk.CTkButton(self.actions, text="打开游戏", width=92, height=28,
                                      fg_color=CARD, hover_color="#1b2836",
                                      border_width=1, border_color="#233043",
                                      text_color=VIOLET, command=self._open_game)
        self.btn_game.pack(side="left", padx=3)
        self.btn_bundle = ctk.CTkButton(
            self.actions, text="⬇ 一键打包", width=96, height=28,
            fg_color="#10212b", hover_color="#163441",
            border_width=1, border_color="#1f5a69",
            text_color=GREEN, command=self._bundle_last_world)
        self.btn_bundle.pack(side="left", padx=3)
        ToolTip(self.btn_bundle, "把存档、preview.png、可选 .schem 和安装说明打成一个 zip。")
        self.btn_compare = ctk.CTkButton(
            self.actions, text="🛰 卫星对比", width=108, height=28,
            fg_color="#10212b", hover_color="#163441",
            border_width=1, border_color="#1f5a69",
            text_color=GREEN, command=lambda: self._open_comparison())
        self.btn_compare.pack(side="left", padx=3)
        ToolTip(self.btn_compare, "下载真实卫星图，与生成图重叠；中间线可拖动。")
        self.actions.grid_remove()

        self._build_time_tab(tab_time)
        self.preview_2d.bind("<Configure>", self._on_preview_resize)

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

    def _build_time_tab(self, tab):
        f = ctk.CTkFrame(tab, fg_color="transparent")
        f.pack(fill="both", expand=True, padx=2, pady=2)
        head = ctk.CTkFrame(f, fg_color="transparent")
        head.pack(fill="x")
        ctk.CTkLabel(head, text="存档时光机", font=("Microsoft YaHei UI", 11, "bold"),
                     text_color=CYAN).pack(side="left")
        ctk.CTkButton(head, text="刷新", width=48, height=22, fg_color=CARD,
                      hover_color="#1b2836", border_width=1, border_color="#233043",
                      text_color=DIM, font=("Microsoft YaHei UI", 9),
                      command=self._refresh_backups).pack(side="right")
        self.lbl_backup_world = ctk.CTkLabel(
            f, text="尚无备份目录", font=("Consolas", 8), text_color=DIM,
            anchor="w", wraplength=620)
        self.lbl_backup_world.pack(fill="x", pady=(1, 2))
        try:
            self.backup_scroll = ctk.CTkScrollableFrame(
                f, fg_color="transparent", corner_radius=6,
                scrollbar_button_color="#243448",
                scrollbar_button_hover_color="#315068")
        except Exception:
            self.backup_scroll = ctk.CTkFrame(f, fg_color="transparent")
        self.backup_scroll.pack(fill="both", expand=True)
        self._selected_backup = None
        self.btn_rollback = ctk.CTkButton(
            f, text="回滚到选中备份", height=26, fg_color="#2a1c22",
            hover_color="#3a252c", text_color="#ffb648",
            font=("Microsoft YaHei UI", 9), command=self._rollback_selected)
        self.btn_rollback.pack(fill="x", pady=(3, 0))
        self._refresh_backups()

    def _time_world_dir(self):
        world = self.last_world_dir
        if not world:
            raw = self.v_save.get().strip() if hasattr(self, "v_save") else ""
            world = os.path.abspath(os.path.expanduser(raw)) if raw else ""
        return world

    def _refresh_backups(self):
        if not hasattr(self, "backup_scroll"):
            return
        world = self._time_world_dir()
        self.lbl_backup_world.configure(
            text=("世界：%s" % world) if world else "先生成一个世界，再查看备份")
        for child in self.backup_scroll.winfo_children():
            child.destroy()
        self._selected_backup = None
        self.btn_rollback.configure(state="disabled", text="回滚到选中备份")
        if not world:
            ctk.CTkLabel(self.backup_scroll, text="还没有可回滚的世界。",
                         text_color=DIM, font=("Microsoft YaHei UI", 9)).pack(
                             anchor="w", padx=6, pady=8)
            return
        try:
            items = core.list_backups(world)
        except Exception:
            items = []
        if not items:
            ctk.CTkLabel(self.backup_scroll,
                         text="没有备份。开启“时光机备份”后，每次覆盖 region 会自动留档。",
                         text_color=DIM, font=("Microsoft YaHei UI", 9),
                         wraplength=540, justify="left").pack(anchor="w", padx=6, pady=8)
            return
        for item in items:
            stamp = time.strftime("%m-%d %H:%M:%S", time.localtime(item["mtime"]))
            size = item["size"] / (1024.0 * 1024.0)
            btn = ctk.CTkButton(
                self.backup_scroll,
                text="%s    %.1f MB    %s" % (stamp, size, item["name"]),
                anchor="w", height=27, fg_color=CARD, hover_color="#162335",
                text_color=TEXT, font=("Consolas", 9),
                command=lambda p=item["path"]: self._select_backup(p))
            btn.pack(fill="x", padx=3, pady=1)

    def _select_backup(self, path):
        self._selected_backup = path
        self.btn_rollback.configure(
            state="normal", text="回滚到选中备份 · %s" % os.path.basename(path)[-15:])

    def _rollback_selected(self):
        path = self._selected_backup
        if not path:
            return
        world = self._time_world_dir()
        if not world:
            return
        if not messagebox.askyesno(
                "回滚存档",
                "将用以下备份覆盖当前 region：\n%s\n\n建议先退出 Minecraft 服务器/游戏，继续吗？"
                % os.path.basename(path)):
            return
        try:
            target = core.restore_backup(world, path)
            self._append_log("[+] 时光机回滚完成：%s\n" % target)
            self._refresh_backups()
            messagebox.showinfo("回滚完成", "已恢复到：\n%s" % target)
        except Exception as exc:
            messagebox.showerror("回滚失败", str(exc))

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
        legacy_schem = bool(c.get("schematic", False))
        self.chk_export_schem.set(bool(c.get("export_schem", legacy_schem)))
        self.chk_export_nbt.set(bool(c.get("export_nbt", False)))
        self.chk_export_obj.set(bool(c.get("export_obj", False)))
        self.chk_datapack.set(bool(c.get("datapack_on", True)))
        self.chk_create.set(bool(c.get("create_on", True)))
        self.v_bridge.set(bool(c.get("bridge_on", True)))
        self.v_metro.set(bool(c.get("metro_on", True)))
        self.v_tree.set(bool(c.get("tree_on", True)))
        self.v_incremental.set(bool(c.get("incremental", False)))
        if hasattr(self, "v_proxy"):
            self.v_proxy.set(c.get("proxy") or "")
        if hasattr(self, "v_sftp_host"):
            self.v_sftp_host.set(c.get("sftp_host") or "")
            self.v_sftp_port.set(str(c.get("sftp_port") or "22"))
            self.v_sftp_user.set(c.get("sftp_user") or "root")
            self.v_sftp_password.set(c.get("sftp_password") or "")
            self.v_sftp_key.set(c.get("sftp_key") or "")
            self.v_sftp_remote.set(c.get("sftp_remote_dir") or "/root/server/world")
            self.v_sftp_auto.set(bool(c.get("sftp_auto", False)))
        if hasattr(self, "v_backup"):
            self.v_backup.set(bool(c.get("backup_on", True)))
        if hasattr(self, "v_biome"):
            self.v_biome.set(bool(c.get("biome_on", True)))
        if hasattr(self, "v_translate"):
            self.v_translate.set(bool(c.get("translate_on", False)))
            self.v_translate_target.set(str(c.get("translate_target") or "zh"))
            self.v_translate_provider.set(str(c.get("translate_provider") or "auto"))
            self.v_translate_source = str(c.get("translate_source") or "auto")
            self.v_translate_engine = str(c.get("translate_engine") or "bing")
            self.v_translate_model.set(str(c.get("translate_model") or ""))
            self.v_translate_endpoint = str(c.get("translate_endpoint") or "")
            self.v_translate_api_key = str(c.get("translate_api_key") or "")
            self.v_translate_max_items = str(c.get("translate_max_items") or "80")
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
        if hasattr(self, "enabled_plugins"):
            self.enabled_plugins = set(c.get("enabled_plugins") or [])

    def _collect(self):
        return {
            "save_path": self.v_save.get().strip(),
            "world_name": self.v_world.get().strip() or "OSM World",
            "map_size": str(self.v_size.get()),
            "use_osm": bool(self.v_osm.get()),
            "fit_existing": bool(self.v_fit.get()),
            "use_cache": bool(self.v_cache.get()),
            "heightmap_path": self.v_height.get().strip(),
            "schematic": False,
            "export_schem": bool(self.chk_export_schem.get()),
            "export_nbt": bool(self.chk_export_nbt.get()),
            "export_obj": bool(self.chk_export_obj.get()),
            "datapack_on": bool(self.chk_datapack.get()),
            "create_on": bool(self.chk_create.get()),
            "bridge_on": bool(self.v_bridge.get()),
            "metro_on": bool(self.v_metro.get()),
            "tree_on": bool(self.v_tree.get()),
            "incremental": bool(self.v_incremental.get()),
            "incremental_overwrite": False,
            "proxy": self.v_proxy.get().strip() if hasattr(self, "v_proxy") else "",
            "backup_on": bool(self.v_backup.get()) if hasattr(self, "v_backup") else True,
            "biome_on": bool(self.v_biome.get()) if hasattr(self, "v_biome") else True,
            "translate_on": bool(self.v_translate.get()) if hasattr(self, "v_translate") else False,
            "translate_target": self.v_translate_target.get() if hasattr(self, "v_translate_target") else "zh",
            "translate_provider": self.v_translate_provider.get() if hasattr(self, "v_translate_provider") else "auto",
            "translate_source": getattr(self, "v_translate_source", "auto"),
            "translate_engine": getattr(self, "v_translate_engine", "bing"),
            "translate_model": self.v_translate_model.get() if hasattr(self, "v_translate_model") else "",
            "translate_endpoint": getattr(self, "v_translate_endpoint", ""),
            "translate_api_key": getattr(self, "v_translate_api_key", ""),
            "translate_max_items": getattr(self, "v_translate_max_items", "80"),
            "sftp_host": self.v_sftp_host.get().strip() if hasattr(self, "v_sftp_host") else "",
            "sftp_port": self.v_sftp_port.get().strip() if hasattr(self, "v_sftp_port") else "22",
            "sftp_user": self.v_sftp_user.get().strip() if hasattr(self, "v_sftp_user") else "root",
            "sftp_password": self.v_sftp_password.get() if hasattr(self, "v_sftp_password") else "",
            "sftp_key": self.v_sftp_key.get().strip() if hasattr(self, "v_sftp_key") else "",
            "sftp_remote_dir": self.v_sftp_remote.get().strip() if hasattr(self, "v_sftp_remote") else "",
            "sftp_auto": bool(self.v_sftp_auto.get()) if hasattr(self, "v_sftp_auto") else False,
            "enabled_plugins": sorted(self.enabled_plugins),
            "plugin_settings": self._plugin_settings_snapshot(),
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

    def _auto_locate_save(self):
        """按当前系统定位 Minecraft Java 的 saves/ 并拼上世界名。"""
        root = _minecraft_saves_root()
        raw_name = self.v_world.get().strip() or "OSMWorld"
        safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", raw_name).strip(" .")
        safe_name = (safe_name or "OSMWorld")[:80]
        target = os.path.join(root, safe_name)
        self.v_save.set(target)
        if os.path.isdir(root):
            self._append_log("[+] 已定位 Minecraft 存档根目录：%s\n" % root)
            self.lbl_state.configure(text="存档路径已自动定位", text_color=GREEN)
        else:
            self._append_log("[!] 没有找到 %s，已填入推荐路径；首次生成会自动创建。\n" % root)
            self.lbl_state.configure(text="已填入推荐存档路径", text_color="#ffb648")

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
            filetypes=[("OSM / PBF / JSON", "*.osm *.xml *.pbf *.json"),
                       ("所有文件", "*.*")])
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
            tags.append("本地PBF" if str(cfg.get("local_osm_path", "")).lower().endswith(".pbf")
                        else "本地OSM")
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

        colors = {"pending": DIM, "running": CYAN, "skipping": "#ffb648",
                  "skipped": "#ffb648", "done": GREEN, "error": "#ff7a7a"}
        marks = {"pending": "·", "running": "▶", "skipping": "⏹",
                 "skipped": "⏭", "done": "✓", "error": "!"}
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
            if self.busy and state in ("running", "skipping"):
                if state == "skipping":
                    ctk.CTkButton(
                        row, text="跳过中…", width=70, height=26, state="disabled",
                        fg_color=CARD, text_color="#ffb648",
                        font=("Microsoft YaHei UI", 9)
                    ).grid(row=0, column=2, rowspan=2, padx=(2, 6))
                else:
                    ctk.CTkButton(
                        row, text="⏹️ 跳过", width=66, height=26,
                        fg_color="#2a2114", hover_color="#3a2d17",
                        border_width=1, border_color="#6b4d1f", text_color="#ffb648",
                        font=("Microsoft YaHei UI", 9),
                        command=lambda idx=i: self._skip_task(idx)
                    ).grid(row=0, column=2, rowspan=2, padx=(2, 6))
            elif not self.busy:
                ctk.CTkButton(row, text="×", width=26, height=26, fg_color="transparent",
                              hover_color="#2a1c22", text_color=DIM,
                              font=("Consolas", 13, "bold"),
                              command=lambda idx=i: self.remove_task(idx)
                              ).grid(row=0, column=2, rowspan=2, padx=(2, 6))

    def _skip_task(self, index):
        """请求中断当前正在运行的任务；真正中断由 core 的取消回调完成。"""
        if not self.busy or index != self.current_task - 1:
            return
        self.skip_current = True
        if index < len(self.task_states):
            self.task_states[index] = "skipping"
        self._refresh_queue()
        self._append_log("[!] 已请求跳过任务 %d，正在安全中断……\n" % (index + 1))
        self.lbl_state.configure(text="正在跳过任务 %d…" % (index + 1),
                                 text_color="#ffb648")

    def _toggle_queue_pause(self):
        if not self.busy:
            return
        if self.queue_paused:
            self.queue_paused = False
            self.pause_event.set()
            self.btn_pause_queue.configure(text="⏸️ 暂停队列")
            self.lbl_state.configure(text="队列已恢复", text_color=CYAN)
            self._append_log("[>] 队列已恢复。\n")
        else:
            self.queue_paused = True
            self.pause_event.clear()
            self.btn_pause_queue.configure(text="▶️ 恢复队列")
            self.lbl_state.configure(text="队列已暂停（当前任务完成后挂起）",
                                     text_color="#ffb648")
            self._append_log("[!] 队列已暂停；再次点击恢复。\n")

    def _wait_queue_resume(self):
        while self.queue_paused and not self.skip_current:
            self.pause_event.wait(0.2)

    def _open_current_world(self):
        """打开当前/最近一次生成的世界目录。"""
        raw = self.v_save.get().strip()
        path = self.last_world_dir or (
            os.path.abspath(os.path.expanduser(raw)) if raw else "")
        if path and os.path.isdir(path):
            self._open_path(path)
            return
        parent = os.path.dirname(path.rstrip(os.sep)) if path else ""
        if parent and os.path.isdir(parent):
            self._open_path(parent)
            return
        messagebox.showinfo("还没有世界", "当前还没有生成世界，也没有可打开的存档目录。")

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
        self.skipped_tasks = 0
        self.skip_current = False
        self.queue_paused = False
        self.pause_event.set()
        self._voice_done = False
        self.total_tasks = len(tasks)
        self.current_task = 0
        self.task_states = ["pending"] * self.total_tasks
        self._save_task_queue()
        self.task_queue = queue.Queue()
        for idx, cfg in enumerate(tasks, 1):
            self.task_queue.put((idx, cfg))

        self.btn_add.configure(state="disabled")
        self.btn_run.set_enabled(False, "准备队列…")
        self.btn_pause_queue.configure(state="normal", text="⏸️ 暂停队列")
        self.lbl_state.configure(text="队列启动中…", text_color=CYAN)
        self.actions.grid_remove()
        self._set_log("")
        self._refresh_queue()

        self.worker = threading.Thread(target=self._queue_worker,
                                       args=(self.total_tasks,), daemon=True)
        self.worker.start()

    def _queue_worker(self, total):
        """子线程：FIFO 串行执行；支持暂停、恢复和协作式跳过当前任务。"""
        while True:
            try:
                idx, cfg = self.task_queue.get_nowait()
            except queue.Empty:
                break
            self._wait_queue_resume()
            if self.skip_current:
                self.skip_current = False
                self.log_queue.put(("__task_skipped__", (idx, total, "启动前已跳过")))
                continue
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
            except core.GenerationCancelled:
                self.log_queue.put(("__task_skipped__", (idx, total, "用户跳过")))
            except Exception:
                self.log_queue.put(("__task_error__", (idx, total, traceback.format_exc())))
            finally:
                self.skip_current = False
            self._wait_queue_resume()
        self.log_queue.put(("__all_done__", (total,)))

    def _run_task(self, cfg, idx, total):
        bbox = (float(cfg["south"]), float(cfg["west"]),
                float(cfg["north"]), float(cfg["east"]))
        save_path = os.path.abspath(os.path.expanduser(cfg["save_path"]))
        callback = lambda msg: self.log_queue.put("[任务 %d/%d] %s" % (idx, total, msg))
        result = core.generate_world(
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
            schematic=False,
            incremental=cfg.get("incremental", False),
            incremental_overwrite=bool(cfg.get("incremental_overwrite", False)),
            proxy=cfg.get("proxy") or None,
            custom_geojson_path=cfg.get("geojson_path") or None,
            local_osm_path=cfg.get("local_osm_path") or None,
            palette_path=cfg.get("palette_path") or None,
            progress_preview_path=self.progress_path,
            max_workers=int(cfg.get("workers") or 1),
            road_on=True,
            water_on=True,
            run_verify=True,
            backup_on=bool(cfg.get("backup_on", True)),
            biome_on=bool(cfg.get("biome_on", True)),
            translate_on=bool(cfg.get("translate_on", False)),
            translate_target=str(cfg.get("translate_target") or "zh"),
            translate_provider=str(cfg.get("translate_provider") or "auto"),
            translate_source=str(cfg.get("translate_source") or "auto"),
            translate_engine=str(cfg.get("translate_engine") or "bing"),
            translate_model=str(cfg.get("translate_model") or ""),
            translate_endpoint=str(cfg.get("translate_endpoint") or ""),
            translate_api_key=str(cfg.get("translate_api_key") or ""),
            translate_max_items=int(cfg.get("translate_max_items") or 80),
            datapack_on=bool(cfg.get("datapack_on", True)),
            create_on=bool(cfg.get("create_on", True)),
            plugins_enabled=cfg.get("enabled_plugins", sorted(self.enabled_plugins)),
            plugin_dir=PLUGIN_DIR,
            plugin_settings=cfg.get("plugin_settings") or self._plugin_settings_snapshot(),
            cancel_callback=lambda: bool(self.skip_current),
        )

        # ---------- 额外格式导出：生成成功后，在当前任务线程里串行执行 ----------
        want_schem = bool(cfg.get("export_schem", False))
        want_nbt = bool(cfg.get("export_nbt", False))
        want_obj = bool(cfg.get("export_obj", False))
        if want_schem or want_nbt or want_obj:
            self.log_queue.put("[任务 %d/%d] [>] 正在生成额外格式...\n" % (idx, total))
            self.log_queue.put(("__status__", "[任务 %d/%d] 正在生成额外格式..." % (idx, total)))
            world_dir = os.path.abspath(str(result.get("world_dir") or save_path))
            out_parent = os.path.dirname(world_dir.rstrip(os.sep)) or os.getcwd()
            raw_name = str(result.get("level_name") or cfg.get("world_name") or "OSMWorld")
            safe_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", raw_name).strip(" .")
            safe_name = (safe_name or "OSMWorld")[:80]
            os.makedirs(out_parent, exist_ok=True)

            exports = {}
            if want_schem:
                out_path = os.path.join(out_parent, safe_name + ".schem")
                self.log_queue.put("[任务 %d/%d] [>] 正在导出 .schem：%s\n"
                                   % (idx, total, out_path))
                try:
                    info = core.export_to_sponge_schem(world_dir, out_path)
                    exports["schem"] = info
                    self.log_queue.put(
                        "[任务 %d/%d] [+] 导出 .schem 成功，共 %d 个方块：%s\n"
                        % (idx, total, int(info.get("blocks", 0)), out_path))
                except Exception as exc:
                    self.log_queue.put("[任务 %d/%d] [!] 导出 .schem 失败：%s\n"
                                       % (idx, total, exc))

            if want_nbt:
                out_path = os.path.join(out_parent, safe_name + ".nbt")
                self.log_queue.put("[任务 %d/%d] [>] 正在导出 .nbt：%s\n"
                                   % (idx, total, out_path))
                try:
                    info = core.export_to_structure_nbt(world_dir, out_path)
                    exports["nbt"] = info
                    self.log_queue.put(
                        "[任务 %d/%d] [+] 导出 .nbt 成功，共 %d 个方块：%s\n"
                        % (idx, total, int(info.get("blocks", 0)), out_path))
                except Exception as exc:
                    self.log_queue.put("[任务 %d/%d] [!] 导出 .nbt 失败：%s\n"
                                       % (idx, total, exc))

            if want_obj:
                out_path = os.path.join(out_parent, safe_name + ".obj")
                self.log_queue.put("[任务 %d/%d] [>] 正在导出 .obj：%s\n"
                                   % (idx, total, out_path))
                try:
                    info = core.export_to_obj(world_dir, out_path)
                    exports["obj"] = info
                    self.log_queue.put(
                        "[任务 %d/%d] [+] 导出 .obj 成功，顶点 %d 个 / 面 %d 个：%s\n"
                        % (idx, total, int(info.get("vertices", 0)),
                           int(info.get("faces", 0)), out_path))
                except Exception as exc:
                    self.log_queue.put("[任务 %d/%d] [!] 导出 .obj 失败：%s\n"
                                       % (idx, total, exc))

            result["exports"] = exports
            self.log_queue.put("[任务 %d/%d] [+] 额外格式导出完成\n" % (idx, total))
            self.log_queue.put(("__status__", "[任务 %d/%d] 额外格式导出完成" % (idx, total)))

        if cfg.get("sftp_auto"):
            self.log_queue.put("[>] SFTP：开始上传 region 到 %s\n"
                               % cfg.get("sftp_remote_dir"))
            try:
                result["sftp"] = self._sftp_upload(cfg, result)
            except Exception as exc:
                result["sftp_error"] = str(exc)
                self.log_queue.put("[!] SFTP 上传失败（本地存档不受影响）：%s\n" % exc)
        return result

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
                elif kind == "__task_skipped__":
                    self._on_task_skipped(payload)
                elif kind == "__fatal__":
                    self._on_fatal_payload(payload)
                elif kind == "__status__":
                    self.lbl_state.configure(text=str(payload), text_color=CYAN)
                elif kind == "__all_done__":
                    self._on_all_done(payload)
                elif kind == "__sftp_progress__":
                    self._on_sftp_progress(payload)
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

    @staticmethod
    def _classify_log_line(line):
        low = str(line).lower()
        if "[x]" in low or "error" in low or "traceback" in low or "exception" in low:
            return "err"
        if "[!]" in line:
            return "warn"
        if "[+]" in line or "[✓]" in line or "[✔]" in line:
            return "ok"
        return "info"

    def _log_visible(self, tag):
        mode = getattr(self, "_log_filter", "全部")
        if mode == "全部":
            return True
        if mode == "成功":
            return tag == "ok"
        if mode == "警告":
            return tag == "warn"
        if mode == "错误":
            return tag == "err"
        return True

    def _append_log(self, text):
        try:
            self.log.configure(state="normal")
            for line in str(text).splitlines(True):
                tag = self._classify_log_line(line)
                self.log_records.append((line, tag))
                if self._log_visible(tag):
                    self.log.insert("end", line, tag)
                    self._log_lines_added += 1
                self._observe_progress(line)
            if len(self.log_records) > MAX_LOG_LINES:
                del self.log_records[:max(1, len(self.log_records) - MAX_LOG_LINES)]
            self._trim_log()
            self.log.configure(state="disabled")
            if self._log_lines_added >= 100:
                self.log.see("end")
                self._log_lines_added = 0
        except Exception:
            pass

    def _rerender_log(self):
        """按当前过滤条件重绘整个日志，不丢失原始记录。"""
        try:
            self.log.configure(state="normal")
            self.log.delete("1.0", "end")
            shown = 0
            for line, tag in self.log_records:
                if self._log_visible(tag):
                    self.log.insert("end", line, tag)
                    shown += 1
            if shown == 0 and self.log_records:
                self.log.insert("end", "[i] 当前过滤条件下没有日志。\n", "info")
            self._log_lines_added = shown
            self.log.configure(state="disabled")
            self.log.see("end")
        except Exception:
            pass

    def _on_log_filter_change(self, value):
        self._log_filter = str(value or "全部")
        self._rerender_log()
        self._append_log("[i] 日志过滤：%s\n" % self._log_filter)

    def _set_log(self, text):
        """重置日志记录与显示，用于每次队列启动/恢复默认值。"""
        self._clear_log()
        if text:
            self._append_log(text)

    def _trim_log(self):
        try:
            lines = int(self.log.index("end-1c").split(".")[0])
            if lines > MAX_LOG_LINES:
                self.log.delete("1.0", "%d.0" % (LOG_TRIM_LINES + 1))
        except Exception:
            pass

    def _finish(self):
        self.busy = False
        self.queue_paused = False
        self.pause_event.set()
        self.skip_current = False
        try:
            self.btn_pause_queue.configure(state="disabled", text="⏸️ 暂停队列")
        except Exception:
            pass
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
        self._refresh_backups()
        cfg = dict(self.tasks[idx - 1]) if 0 <= idx - 1 < len(self.tasks) else None
        if cfg:
            self.last_cfg = cfg
            self.last_world_dir = world_dir
        self._append_log("\n[✓] 任务 %d/%d 完成：%s\n" % (idx, total, world_dir))
        if world_dir and os.path.exists(os.path.join(world_dir, "preview.png")):
            self.after(600, lambda: self._open_comparison(world_dir, cfg))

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

    def _on_task_skipped(self, payload):
        idx, total, reason = payload
        if idx - 1 < len(self.task_states):
            self.task_states[idx - 1] = "skipped"
        self.skipped_tasks += 1
        self.skip_current = False
        self._save_task_queue()
        self._refresh_queue()
        self._append_log("\n[!] 任务 %d/%d 已跳过：%s\n" % (idx, total, reason))
        self.lbl_state.configure(text="[任务 %d/%d] 已跳过，继续下一条" % (idx, total),
                                 text_color="#ffb648")

    def _on_all_done(self, payload):
        total = payload[0] if isinstance(payload, (tuple, list)) else self.total_tasks
        self._finish()
        ok = max(0, total - self.failed_tasks - self.skipped_tasks)
        self.lbl_state.configure(
            text="队列完成 · 成功 %d / %d · 跳过 %d" % (ok, total, self.skipped_tasks),
            text_color=GREEN if (self.failed_tasks == 0 and self.skipped_tasks == 0) else "#ffb648")
        self._append_log(
            "\n[✓] 队列结束：成功 %d / %d，失败 %d，跳过 %d\n" % (
                ok, total, self.failed_tasks, self.skipped_tasks))
        if self.failed_tasks:
            self._append_log("[!] 失败任务的堆栈已写入 crash_log.txt，请查看日志。\n")
        self._announce_done(ok, total)

    def _on_fatal_payload(self, payload):
        source, trace = payload
        tail = trace.strip().splitlines()[-1] if trace.strip() else "未知异常"
        self._append_log("\n[x] 程序异常（%s）：%s\n" % (source, tail))
        self._show_error_dialog(
            "程序异常",
            "%s。\n\n完整堆栈已写入：\n%s\n\n%s" % (
                source, CRASH_LOG, tail[:240]))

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
        host = getattr(self, "preview_2d", self.preview_frame)
        w = max(host.winfo_width() - 24, 120)
        h = max(host.winfo_height() - 58, 80)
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

    def _bundle_last_world(self):
        """把最近一次生成的存档、预览、投影和说明打成一个 zip。"""
        world_dir = self.last_world_dir
        if not world_dir or not os.path.isdir(world_dir):
            messagebox.showinfo("还没有结果", "先生成一个世界，再一键打包。")
            return
        name = os.path.basename(world_dir.rstrip("\\/")) or "OSMWorld"
        target = filedialog.asksaveasfilename(
            title="保存一键下载包",
            defaultextension=".zip",
            initialfile="%s-bundle.zip" % name,
            filetypes=[("Zip 压缩包", "*.zip")])
        if not target:
            return
        preview = os.path.join(world_dir, "preview.png")
        schem = None
        for cand in (os.path.join(os.path.dirname(world_dir), name + ".schem"),
                     os.path.join(world_dir, name + ".schem")):
            if os.path.exists(cand):
                schem = cand
                break
        try:
            info = core.export_bundle(world_dir, target,
                                      preview_path=preview if os.path.exists(preview) else None,
                                      schematic_path=schem,
                                      level_name=name)
        except Exception as exc:
            messagebox.showerror("打包失败", str(exc))
            return
        messagebox.showinfo(
            "打包完成",
            "已生成 %s\n%d 个文件，%.1f MB。" % (
                info["bundle_path"], info["files"],
                info["bundle_bytes"] / (1024.0 * 1024.0)))

    # ------------------------------------------------------------ 卫星对比 / 语音播报

    def _open_comparison(self, world_dir=None, cfg=None):
        world_dir = world_dir or self.last_world_dir
        cfg = cfg or self.last_cfg
        if not world_dir:
            messagebox.showinfo("还没有结果", "先生成一个世界，再打开卫星对比。")
            return
        preview = os.path.join(world_dir, "preview.png")
        if not os.path.exists(preview):
            messagebox.showinfo("还没有预览", "这个目录里没有 preview.png，先生成一次世界。")
            return
        if self._compare_win is not None and self._compare_win.winfo_exists():
            try:
                self._compare_win.destroy()
            except Exception:
                pass
            self._compare_win = None
        sat = os.path.join(world_dir, "satellite.png")
        if os.path.exists(sat) and os.path.getsize(sat) > 512:
            self._show_comparison(preview, sat)
            return
        if self._compare_loading:
            return
        if not cfg:
            messagebox.showinfo("缺少坐标", "没有找到该任务的 bbox，无法下载卫星图。")
            return
        self._compare_loading = True
        self._append_log("[>] 正在下载真实卫星底图…\n")
        bbox = (float(cfg["south"]), float(cfg["west"]),
                float(cfg["north"]), float(cfg["east"]))

        def worker():
            err = ""
            try:
                core.fetch_satellite_image(
                    bbox, sat, size=768,
                    emit=lambda msg: self.log_queue.put(msg))
            except Exception as exc:
                err = "%s: %s" % (type(exc).__name__, str(exc)[:180])
            self.after(0, lambda: self._finish_comparison(preview, sat, err))

        threading.Thread(target=worker, daemon=True).start()

    def _finish_comparison(self, preview, sat, err=""):
        self._compare_loading = False
        if err:
            self._append_log("[!] 卫星底图下载失败：%s\n" % err)
            self._append_log("[i] 生成图仍在 %s；可稍后重试卫星对比。\n" % preview)
            return
        if not os.path.exists(sat):
            return
        self._show_comparison(preview, sat)

    def _show_comparison(self, preview, sat):
        try:
            self._compare_win = ComparisonViewer(self, preview, sat, "卫星对比 · 生成图 / 真实底图")
            self._compare_win.after(30, self._compare_win.lift)
        except Exception as exc:
            self._append_log("[!] 对比窗打开失败：%s\n" % exc)

    def _speak_text(self, text):
        """优先 pyttsx3；没装时回退 Windows SAPI / macOS say / Linux espeak。"""
        def worker():
            try:
                import pyttsx3
                engine = pyttsx3.init()
                engine.say(str(text))
                engine.runAndWait()
                try:
                    engine.stop()
                except Exception:
                    pass
                return
            except Exception:
                pass
            try:
                if platform.system() == "Windows":
                    safe = str(text).replace("'", "''")
                    cmd = ("Add-Type -AssemblyName System.Speech; "
                           "$s=New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                           "$s.Speak('%s')" % safe)
                    subprocess.run(["powershell", "-NoProfile", "-Command", cmd],
                                   timeout=20, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
                elif platform.system() == "Darwin":
                    subprocess.run(["say", str(text)], timeout=20,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                else:
                    subprocess.run(["espeak", str(text)], timeout=20,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pass
        threading.Thread(target=worker, daemon=True).start()

    def _announce_done(self, ok, total):
        if self._voice_done:
            return
        self._voice_done = True
        if ok >= total:
            msg = "报告老板，地图已生成完毕"
        else:
            msg = "报告老板，地图任务结束，成功%d个，失败%d个" % (ok, total - ok)
        self._speak_text(msg)
        if ok >= total:
            self.after(900, self._ask_launch_game)

    def _ask_launch_game(self):
        try:
            if not self.winfo_exists():
                return
        except Exception:
            return
        if messagebox.askyesno("地图生成完毕",
                               "报告老板，地图已生成完毕。\n\n是否立即启动 Minecraft？"):
            self._open_game()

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

    def report_callback_exception(self, exc_type, exc_value, tb):
        """Tk 主线程回调异常：写 crash_log.txt + 红色弹窗，避免界面静默卡死。"""
        trace = "".join(traceback.format_exception(exc_type, exc_value, tb))
        _append_crash_log("Tk 主线程回调", trace)
        try:
            self._on_fatal_payload(("Tk 主线程回调", trace))
        except Exception:
            try:
                sys.__excepthook__(exc_type, exc_value, tb)
            except Exception:
                pass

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
        global _APP_INSTANCE
        _APP_INSTANCE = None
        self.destroy()


def _append_crash_log(source, trace):
    """把崩溃堆栈追加到 crash_log.txt；自身绝不抛出。"""
    path = CRASH_LOG
    try:
        with open(path, "a", encoding="utf-8") as fp:
            fp.write("\n===== %s · %s =====\n%s\n" % (
                time.strftime("%Y-%m-%d %H:%M:%S"), source, trace))
    except Exception:
        try:
            fallback = os.path.join(tempfile.gettempdir(), "mc_osm_crash_log.txt")
            with open(fallback, "a", encoding="utf-8") as fp:
                fp.write("\n===== %s · %s =====\n%s\n" % (
                    time.strftime("%Y-%m-%d %H:%M:%S"), source, trace))
        except Exception:
            pass


def _global_excepthook(exc_type, exc_value, tb):
    trace = "".join(traceback.format_exception(exc_type, exc_value, tb))
    _append_crash_log("未捕获异常", trace)
    app = _APP_INSTANCE
    if app is not None:
        try:
            app.log_queue.put(("__fatal__", ("未捕获异常", trace)))
            return
        except Exception:
            pass
    try:
        sys.__excepthook__(exc_type, exc_value, tb)
    except Exception:
        pass


def _thread_excepthook(args):
    if getattr(args, "exc_type", None) is None:
        return
    trace = "".join(traceback.format_exception(
        args.exc_type, args.exc_value, args.exc_traceback))
    source = "子线程 %s" % getattr(getattr(args, "thread", None), "name", "unknown")
    _append_crash_log(source, trace)
    app = _APP_INSTANCE
    if app is not None:
        try:
            app.log_queue.put(("__fatal__", (source, trace)))
        except Exception:
            pass


def _install_exception_hooks():
    sys.excepthook = _global_excepthook
    if hasattr(threading, "excepthook"):
        threading.excepthook = _thread_excepthook


def main():
    import multiprocessing
    global _APP_INSTANCE
    _APP_INSTANCE = None
    multiprocessing.freeze_support()
    _install_exception_hooks()
    app = App()
    _APP_INSTANCE = app
    try:
        icon_path = os.path.join(BUNDLE_DIR, "assets", "mc_osm.ico")
        if os.path.exists(icon_path):
            app.iconbitmap(icon_path)
    except Exception:
        pass
    app.mainloop()


if __name__ == "__main__":
    main()
