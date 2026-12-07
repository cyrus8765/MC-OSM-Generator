# -*- coding: utf-8 -*-
"""
gui.py —— MC-OSM-Generator 原生桌面客户端（CustomTkinter）。

界面分三块：
    左侧  参数面板：bbox 经纬度、存档路径、世界名、地图尺寸、开关项；
    右侧  实时日志：core.generate_world 的 status_callback 通过 queue 送到这里；
    底部  进度条 + 百分比 + 「开始生成」按钮。

生成跑在 threading.Thread 里，UI 线程每 120ms 轮询一次队列，
所以日志再密集也不会卡住窗口；百分比由日志内容经验换算而来，单调递增。

运行：
    pip install customtkinter
    python gui.py
"""

import os
import queue
import re
import subprocess
import sys
import threading
import traceback

import customtkinter as ctk
from tkinter import filedialog, messagebox

import core

BG = "#070b14"
PANEL = "#0c1321"
CARD = "#0a1120"
CYAN = "#22e6ff"
VIOLET = "#a855f7"
PINK = "#ff4ecd"
TEXT = "#dbe7f3"
DIM = "#8ea7c4"
MONO = ("JetBrains Mono", 12)

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("dark-blue")

BUILD_RE = re.compile(r"生成建筑\s*(\d+)\s*/\s*(\d+)")


def percent_from_logs(logs):
    """把日志翻成 0~99 的百分比；只认关键节点，保证单调不回退。"""
    pct = 3.0
    for text in logs:
        text = str(text)
        hit = BUILD_RE.search(text)
        if hit:
            done, total = int(hit.group(1)), int(hit.group(2))
            if total > 0:
                pct = max(pct, 8.0 + 62.0 * done / total)
        if "生态分区" in text:
            pct = max(pct, 12.0)
        if "水系" in text:
            pct = max(pct, 16.0)
        if "道路" in text:
            pct = max(pct, 24.0)
        if "桥梁" in text:
            pct = max(pct, 34.0)
        if "地铁" in text:
            pct = max(pct, 42.0)
        if "建筑：" in text:
            pct = max(pct, 72.0)
        if "植被" in text or "行道树" in text:
            pct = max(pct, 80.0)
        if "写入区块" in text or "编码区块" in text:
            pct = max(pct, 88.0)
        if "俯视预览图" in text:
            pct = max(pct, 94.0)
        if "自检" in text:
            pct = max(pct, 97.0)
    return max(0, min(99, pct))


def open_folder(path):
    """跳平台打开目录。"""
    if not path or not os.path.isdir(path):
        return
    try:
        if sys.platform.startswith("win"):
            os.startfile(path)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception:
        pass


class App(ctk.CTk):

    def __init__(self):
        super().__init__()

        self.title("MC-OSM-Generator · 现实世界转 Minecraft")
        self.geometry("1240x780")
        self.minsize(1080, 700)
        self.configure(fg_color=BG)

        self.queue = queue.Queue()
        self.logs = []
        self.running = False
        self.result = None

        self.grid_columnconfigure(0, weight=0, minsize=380)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        self._build_left()
        self._build_right()
        self._build_bottom()

        self.after(120, self._poll)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------------------------------------------------------------- 左侧
    def _build_left(self):
        left = ctk.CTkFrame(self, fg_color=PANEL, corner_radius=0, width=380)
        left.grid(row=0, column=0, rowspan=2, sticky="nsew", padx=(0, 1))
        left.grid_propagate(False)

        ctk.CTkLabel(left, text="MC-OSM-GENERATOR",
                     font=("JetBrains Mono", 20, "bold"),
                     text_color=CYAN).pack(anchor="w", padx=22, pady=(22, 0))
        ctk.CTkLabel(left, text="现实世界 → 体素存档 · 原生客户端",
                     font=(MONO[0], 11), text_color=DIM).pack(anchor="w", padx=22, pady=(2, 16))

        ctk.CTkLabel(left, text="BBOX 经纬度", font=(MONO[0], 12, "bold"),
                     text_color=TEXT).pack(anchor="w", padx=22)

        grid = ctk.CTkFrame(left, fg_color="transparent")
        grid.pack(fill="x", padx=18, pady=(6, 10))
        grid.grid_columnconfigure((0, 1), weight=1)

        self.var_south = ctk.StringVar(value="47.3720")
        self.var_west = ctk.StringVar(value="8.5380")
        self.var_north = ctk.StringVar(value="47.3800")
        self.var_east = ctk.StringVar(value="8.5480")

        for idx, (label, var) in enumerate((("south 南", self.var_south),
                                           ("north 北", self.var_north),
                                           ("west 西", self.var_west),
                                           ("east 东", self.var_east))):
            cell = ctk.CTkFrame(grid, fg_color="transparent")
            cell.grid(row=idx // 2, column=idx % 2, sticky="ew", padx=4, pady=4)
            ctk.CTkLabel(cell, text=label, font=(MONO[0], 10),
                         text_color=DIM).pack(anchor="w")
            ctk.CTkEntry(cell, textvariable=var, height=32, corner_radius=8,
                         fg_color=CARD, border_color="#1e3a52",
                         text_color=TEXT, font=MONO).pack(fill="x")

        ctk.CTkLabel(left, text="存档目录", font=(MONO[0], 12, "bold"),
                     text_color=TEXT).pack(anchor="w", padx=22, pady=(8, 4))
        path_row = ctk.CTkFrame(left, fg_color="transparent")
        path_row.pack(fill="x", padx=18)
        self.var_dir = ctk.StringVar(value=self._default_saves_dir())
        ctk.CTkEntry(path_row, textvariable=self.var_dir, height=32, corner_radius=8,
                     fg_color=CARD, border_color="#1e3a52", text_color=TEXT,
                     font=(MONO[0], 11)).pack(side="left", fill="x", expand=True, padx=(4, 6))
        ctk.CTkButton(path_row, text="浏览", width=62, height=32, corner_radius=8,
                      fg_color="#12263a", hover_color="#1b3a55",
                      text_color=CYAN, font=(MONO[0], 12),
                      command=self._choose_dir).pack(side="left", padx=(0, 4))

        ctk.CTkLabel(left, text="世界名称", font=(MONO[0], 12, "bold"),
                     text_color=TEXT).pack(anchor="w", padx=22, pady=(12, 4))
        self.var_name = ctk.StringVar(value="OSMWorld")
        ctk.CTkEntry(left, textvariable=self.var_name, height=32, corner_radius=8,
                     fg_color=CARD, border_color="#1e3a52", text_color=TEXT,
                     font=MONO).pack(fill="x", padx=22)

        ctk.CTkLabel(left, text="地图尺寸（方块边长）", font=(MONO[0], 12, "bold"),
                     text_color=TEXT).pack(anchor="w", padx=22, pady=(12, 4))
        self.var_size = ctk.StringVar(value="128")
        ctk.CTkEntry(left, textvariable=self.var_size, height=32, corner_radius=8,
                     fg_color=CARD, border_color="#1e3a52", text_color=TEXT,
                     font=MONO).pack(fill="x", padx=22)

        ctk.CTkLabel(left, text="选项", font=(MONO[0], 12, "bold"),
                     text_color=TEXT).pack(anchor="w", padx=22, pady=(14, 2))
        self.var_road = ctk.BooleanVar(value=True)
        self.var_water = ctk.BooleanVar(value=True)
        self.var_tree = ctk.BooleanVar(value=True)
        self.var_schem = ctk.BooleanVar(value=False)
        for text, var in (("铺道路 highway", self.var_road),
                          ("放水系 waterway", self.var_water),
                          ("种树 leisure=park", self.var_tree),
                          ("导出投影 .schem", self.var_schem)):
            ctk.CTkCheckBox(left, text=text, variable=var, font=(MONO[0], 12),
                            text_color=TEXT, fg_color=CYAN, hover_color=VIOLET,
                            checkmark_color=BG, border_color="#26506b",
                            checkbox_width=18, checkbox_height=18,
                            corner_radius=5).pack(anchor="w", padx=24, pady=3)

        ctk.CTkLabel(left, text="OSM 数据：在线 Overpass（失败自动回退演示地形）",
                     font=(MONO[0], 10), text_color=DIM,
                     wraplength=330, justify="left").pack(anchor="w", padx=22, pady=(14, 0))

        self.btn_open = ctk.CTkButton(left, text="打开输出目录", height=34, corner_radius=9,
                                      fg_color="transparent", border_width=1,
                                      border_color="#26506b", text_color=CYAN,
                                      hover_color="#12263a", font=(MONO[0], 12),
                                      command=self._open_output)
        self.btn_open.pack(fill="x", padx=22, pady=(16, 20), side="bottom")

    # ---------------------------------------------------------------- 右侧
    def _build_right(self):
        right = ctk.CTkFrame(self, fg_color=BG, corner_radius=0)
        right.grid(row=0, column=1, sticky="nsew", padx=(10, 10), pady=(12, 0))
        right.grid_rowconfigure(1, weight=1)
        right.grid_columnconfigure(0, weight=1)

        head = ctk.CTkFrame(right, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", pady=(4, 8))
        ctk.CTkLabel(head, text="运行日志", font=(MONO[0], 14, "bold"),
                     text_color=TEXT).pack(side="left")
        self.lbl_state = ctk.CTkLabel(head, text="● 待命", font=(MONO[0], 12),
                                      text_color=DIM)
        self.lbl_state.pack(side="right")

        self.log_box = ctk.CTkTextbox(right, fg_color=CARD, text_color="#9ef0ff",
                                      font=(MONO[0], 12), corner_radius=12,
                                      border_width=1, border_color="#152b3d",
                                      wrap="none")
        self.log_box.grid(row=1, column=0, sticky="nsew")
        self.log_box.insert("end", "> 等待开始。填好 bbox 与存档目录，点底部「开始生成」。\n")
        self.log_box.configure(state="disabled")

    # ---------------------------------------------------------------- 底部
    def _build_bottom(self):
        bottom = ctk.CTkFrame(self, fg_color=PANEL, corner_radius=0, height=104)
        bottom.grid(row=1, column=1, sticky="ew", padx=(10, 10), pady=(8, 10))
        bottom.grid_columnconfigure(0, weight=1)

        row = ctk.CTkFrame(bottom, fg_color="transparent")
        row.grid(row=0, column=0, sticky="ew", padx=6, pady=(10, 2))
        row.grid_columnconfigure(0, weight=1)
        self.progress = ctk.CTkProgressBar(row, height=14, corner_radius=8,
                                           progress_color=CYAN, fg_color="#0a1120")
        self.progress.grid(row=0, column=0, sticky="ew")
        self.progress.set(0)
        self.lbl_pct = ctk.CTkLabel(row, text="0%", font=(MONO[0], 14, "bold"),
                                    text_color=CYAN, width=56)
        self.lbl_pct.grid(row=0, column=1, padx=(10, 4))

        row2 = ctk.CTkFrame(bottom, fg_color="transparent")
        row2.grid(row=1, column=0, sticky="ew", padx=6, pady=(2, 10))
        row2.grid_columnconfigure(0, weight=1)
        self.lbl_hint = ctk.CTkLabel(row2, text="待命 · 等待开始",
                                     font=(MONO[0], 11), text_color=DIM,
                                     anchor="w")
        self.lbl_hint.grid(row=0, column=0, sticky="w")

        self.btn_start = ctk.CTkButton(row2, text="开始生成", width=180, height=38,
                                       corner_radius=10, font=(MONO[0], 14, "bold"),
                                       fg_color=VIOLET, hover_color=CYAN,
                                       text_color="#04121a",
                                       command=self._start)
        self.btn_start.grid(row=0, column=1, padx=(10, 0))

    # ---------------------------------------------------------------- 逻辑
    @staticmethod
    def _default_saves_dir():
        home = os.path.expanduser("~")
        return os.path.join(home, ".minecraft", "saves")

    def _choose_dir(self):
        picked = filedialog.askdirectory(initialdir=os.path.expanduser("~"))
        if picked:
            self.var_dir.set(picked)

    def _open_output(self):
        base = self.var_dir.get().strip()
        name = self.var_name.get().strip() or "OSMWorld"
        open_folder(os.path.join(base, name) if base else base)

    def _append_log(self, text):
        self.logs.append(text)
        self.log_box.configure(state="normal")
        self.log_box.insert("end", text + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _set_state(self, text, color):
        self.lbl_state.configure(text="● " + text, text_color=color)

    def _start(self):
        if self.running:
            return
        try:
            bbox = (float(self.var_south.get()), float(self.var_west.get()),
                    float(self.var_north.get()), float(self.var_east.get()))
        except ValueError:
            messagebox.showerror("参数错误", "bbox 四个角必须是数字，例如 47.3720")
            return
        south, west, north, east = bbox
        if not (south < north and west < east):
            messagebox.showerror("参数错误", "要求 south < north 且 west < east")
            return
        base = self.var_dir.get().strip()
        if not base:
            messagebox.showerror("参数错误", "请选择存档目录")
            return
        try:
            size = int(float(self.var_size.get()))
        except ValueError:
            messagebox.showerror("参数错误", "地图尺寸必须是整数")
            return
        size = max(64, min(256, size))
        name = (self.var_name.get().strip() or "OSMWorld")
        save_path = os.path.join(base, name)

        self.running = True
        self.logs = []
        self.result = None
        self.btn_start.configure(state="disabled", text="生成中…")
        self.progress.set(0)
        self.lbl_pct.configure(text="0%")
        self.lbl_hint.configure(text="正在准备…")
        self._set_state("运行中", CYAN)
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

        args = dict(bbox=bbox, save_path=save_path, status_callback=None,
                    map_size=size, road_on=bool(self.var_road.get()),
                    water_on=bool(self.var_water.get()),
                    tree_on=bool(self.var_tree.get()),
                    schematic=bool(self.var_schem.get()))
        threading.Thread(target=self._work, args=(args,), daemon=True).start()

    def _work(self, args):
        """后台线程：只往队列里塞消息，绝不碰任何控件。"""
        def cb(msg):
            self.queue.put(("log", str(msg), None))

        args = dict(args)
        args["status_callback"] = cb
        try:
            result = core.generate_world(**args)
            self.queue.put(("done", "生成结束", result))
        except Exception:
            self.queue.put(("error", traceback.format_exc(), None))

    def _poll(self):
        drain = 0
        while drain < 200:
            try:
                kind, payload, extra = self.queue.get_nowait()
            except queue.Empty:
                break
            drain += 1
            if kind == "log":
                self._append_log(payload)
                pct = percent_from_logs(self.logs)
                self.progress.set(pct / 100.0)
                self.lbl_pct.configure(text="%d%%" % int(pct))
                self.lbl_hint.configure(text=payload[:60])
            elif kind == "done":
                self._finish(extra)
            elif kind == "error":
                self._fail(payload)
        self.after(120, self._poll)

    def _finish(self, result):
        self.running = False
        self.result = result
        self.progress.set(1.0)
        self.lbl_pct.configure(text="100%")
        self.btn_start.configure(state="normal", text="开始生成")

        if not result:
            self._set_state("结束", DIM)
            self.lbl_hint.configure(text="没有拿到结果对象，请查看日志")
            return

        ok = bool(result.get("ok"))
        problems = 0
        if isinstance(result.get("verify"), dict):
            problems = result["verify"].get("problems", 0)
        self._set_state("完成" if ok else "有警告", CYAN if ok else PINK)
        self._append_log("")
        self._append_log("===== 结果 =====")
        self._append_log("存档：%s" % result.get("world_dir"))
        self._append_log("自检：%s（问题 %d 处）" % ("通过" if ok else "未通过", problems))
        self._append_log("耗时 %.2fs · 建筑 %s · 道路格 %s · 树 %s · 宝箱 %s" % (
            result.get("elapsed", 0), result.get("buildings", 0),
            result.get("roads", 0), result.get("trees", 0), result.get("chests", 0)))
        self._append_log("面积 %.0f m² · 道路 %.0f m² · 投影 %s" % (
            result.get("floor_area", 0), result.get("road_area", 0),
            "已导出" if result.get("schematic") else "未导出"))
        self.lbl_hint.configure(text="完成 · 自检问题 %d 处" % problems)

        if messagebox.askyesno("生成完成", "存档已写入：\n%s\n\n现在打开目录？"
                               % result.get("world_dir")):
            open_folder(os.path.dirname(result.get("world_dir") or ""))

    def _fail(self, tb):
        self.running = False
        self.btn_start.configure(state="normal", text="开始生成")
        self.progress.set(0)
        self.lbl_pct.configure(text="0%")
        self._set_state("失败", PINK)
        self.lbl_hint.configure(text="失败 · 详见日志")
        self._append_log("")
        self._append_log("===== 失败 =====")
        for line in str(tb).splitlines():
            self._append_log(line)

    def _on_close(self):
        if self.running and not messagebox.askyesno("正在生成", "生成还没结束，确定要退出？"):
            return
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
