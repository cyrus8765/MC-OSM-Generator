# -*- coding: utf-8 -*-
"""
app.py —— Minecraft 地图生成器的 Streamlit 前端。

它只做三件事：
1. 用 folium + Draw 画一个可以框选矩形的地图，把选区换算成 (south, west, north, east)；
2. 收集存档路径、世界名、map_size、use_osm、fit_existing 这些参数；
3. 调 core.generate_world，把 status_callback 接到 st.empty() 上实时刷日志。

界面走赛博朋克深色主题：一次性注入 CSS（横幅、指标卡、发光进度条），业务逻辑仍是纯 Streamlit 组件。
运行：streamlit run app.py
"""

import math
import os
import re
import shutil
import tempfile
import traceback

import folium
import streamlit as st
from folium.plugins import Draw
from streamlit_folium import st_folium

import core
import translation


def _env_int(name, default, minimum, maximum):
    """读取整数环境变量，非法值回退默认值，并夹到安全区间。"""
    try:
        value = int(os.getenv(name, str(default)) or default)
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


def _env_float(name, default, minimum, maximum):
    """读取浮点环境变量，非法值回退默认值，并夹到安全区间。"""
    try:
        value = float(os.getenv(name, str(default)) or default)
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


# Streamlit 公共演示默认只开放 128 格；本地可用环境变量放宽到 512。
DEMO_MAX_MAP_SIZE = _env_int("MC_OSM_DEMO_MAX_SIZE", 128, 64, 512)
# 选区面积上限，默认 400 km²（约 20 km × 20 km），防止超大 bbox 拉爆 Overpass。
DEMO_MAX_BBOX_KM2 = _env_float("MC_OSM_DEMO_MAX_BBOX_KM2", 400.0, 1.0, 50000.0)

TRANSLATE_TARGETS = [
    ("zh", "简体中文"),
    ("en", "English"),
    ("ja", "日本語"),
]
TRANSLATE_PROVIDERS = [
    ("auto", "自动（离线优先）"),
    ("argos", "Argos（离线）"),
    ("translators", "Translators（在线）"),
    ("ollama", "Ollama（本地模型）"),
    ("openai", "OpenAI 兼容 / Hy-MT3"),
    ("libretranslate", "LibreTranslate"),
    ("off", "关闭"),
]


def _demo_password():
    """优先读环境变量，其次读 Streamlit secrets；没配置就返回空字符串。"""
    password = os.getenv("MC_OSM_DEMO_PASSWORD", "")
    if password:
        return password
    try:
        return str(st.secrets.get("DEMO_PASSWORD", "") or "")
    except Exception:
        return ""



# ============================================================================
# 赛博朋克深色主题（纯 CSS 注入，不改任何业务逻辑）
# ============================================================================
CYBER_CSS = """
<style>
:root {
  --cy-bg: #070b14;
  --cy-panel: rgba(12, 19, 33, 0.82);
  --cy-cyan: #22e6ff;
  --cy-purple: #a855f7;
  --cy-pink: #ff4ecd;
  --cy-text: #dbe7f3;
  --cy-dim: #8ea7c4;
}

.stApp {
  background:
    radial-gradient(1100px 520px at 8% -12%, rgba(168, 85, 247, 0.22), transparent 62%),
    radial-gradient(900px 460px at 96% 0%, rgba(34, 230, 255, 0.16), transparent 58%),
    linear-gradient(180deg, #070b14 0%, #05080f 100%);
  color: var(--cy-text);
}

header[data-testid="stHeader"] { background: transparent; }
#MainMenu, footer, [data-testid="stDecoration"] { visibility: hidden; }
.block-container { padding-top: 2.0rem; padding-bottom: 2.5rem; max-width: 1500px; }

html, body, [class*="css"], textarea, input {
  font-family: "JetBrains Mono", "SF Mono", "Cascadia Code", Consolas, monospace;
}

/* ---- 顶部横幅 ---- */
.cyber-banner {
  position: relative;
  padding: 26px 30px 22px 30px;
  border-radius: 18px;
  border: 1px solid rgba(34, 230, 255, 0.28);
  background:
    linear-gradient(120deg, rgba(34, 230, 255, 0.10), rgba(168, 85, 247, 0.12) 60%, rgba(255, 78, 205, 0.08)),
    rgba(8, 13, 24, 0.9);
  box-shadow: 0 0 40px rgba(34, 230, 255, 0.10), inset 0 0 60px rgba(168, 85, 247, 0.06);
  overflow: hidden;
}
.cyber-banner::after {
  content: "";
  position: absolute;
  left: 0; right: 0; bottom: 0;
  height: 2px;
  background: linear-gradient(90deg, transparent, var(--cy-cyan), var(--cy-purple), var(--cy-pink), transparent);
  background-size: 200% 100%;
  animation: cyber-scan 4.5s linear infinite;
}
@keyframes cyber-scan { 0% { background-position: 0% 0; } 100% { background-position: 200% 0; } }

.cyber-banner h1 {
  margin: 0;
  font-size: 2.05rem;
  letter-spacing: 0.02em;
  background: linear-gradient(92deg, var(--cy-cyan) 0%, #7dd3fc 32%, var(--cy-purple) 66%, var(--cy-pink) 100%);
  -webkit-background-clip: text;
  background-clip: text;
  color: transparent;
  filter: drop-shadow(0 0 14px rgba(34, 230, 255, 0.25));
}
.cyber-banner p {
  margin: 8px 0 0 0;
  color: var(--cy-dim);
  font-size: 0.88rem;
  letter-spacing: 0.04em;
}
.cyber-tags { margin-top: 12px; display: flex; gap: 8px; flex-wrap: wrap; }
.cyber-tag {
  font-size: 0.72rem;
  padding: 3px 10px;
  border-radius: 999px;
  color: var(--cy-cyan);
  border: 1px solid rgba(34, 230, 255, 0.35);
  background: rgba(34, 230, 255, 0.07);
  letter-spacing: 0.06em;
}
.cyber-tag.violet { color: #d8b4fe; border-color: rgba(168, 85, 247, 0.4); background: rgba(168, 85, 247, 0.08); }

/* ---- 小标题 ---- */
.stMarkdown h3, [data-testid="stMarkdownContainer"] h3 {
  color: #cfe9ff;
  font-size: 1.04rem !important;
  font-weight: 600 !important;
  letter-spacing: 0.14em;
  border-left: 3px solid var(--cy-cyan);
  padding-left: 10px;
  margin: 6px 0 10px 0;
  text-shadow: 0 0 12px rgba(34, 230, 255, 0.25);
}
[data-testid="stWidgetLabel"] p { color: var(--cy-dim); font-size: 0.8rem; letter-spacing: 0.04em; }

/* ---- 指标卡 ---- */
div[data-testid="stMetric"] {
  background: var(--cy-panel);
  border: 1px solid rgba(34, 230, 255, 0.22);
  border-radius: 14px;
  padding: 12px 14px;
  box-shadow: 0 0 20px rgba(34, 230, 255, 0.07);
}
div[data-testid="stMetricValue"] { color: var(--cy-cyan); font-size: 1.35rem; }
div[data-testid="stMetricLabel"] p { color: var(--cy-dim); font-size: 0.74rem; letter-spacing: 0.06em; }

/* ---- 按钮 ---- */
.stButton > button, .stDownloadButton > button {
  width: 100%;
  border: none;
  border-radius: 12px;
  font-weight: 700;
  letter-spacing: 0.06em;
  color: #04121a;
  background: linear-gradient(92deg, var(--cy-cyan), var(--cy-purple));
  transition: transform 0.18s ease, box-shadow 0.18s ease, filter 0.18s ease;
}
.stButton > button:hover, .stDownloadButton > button:hover {
  transform: translateY(-1px);
  filter: brightness(1.08);
  box-shadow: 0 10px 26px rgba(168, 85, 247, 0.35);
}
.stButton > button[kind="secondary"] {
  color: #cfe9ff;
  background: rgba(34, 230, 255, 0.08);
  border: 1px solid rgba(34, 230, 255, 0.35);
}

/* ---- 输入控件 ---- */
.stTextInput input, .stNumberInput input, .stTextArea textarea, .stSelectbox div[data-baseweb="select"] > div {
  background: #0a1120 !important;
  color: var(--cy-text) !important;
  border: 1px solid rgba(34, 230, 255, 0.22) !important;
  border-radius: 10px !important;
}
.stTextInput input:focus, .stNumberInput input:focus {
  border-color: var(--cy-cyan) !important;
  box-shadow: 0 0 0 2px rgba(34, 230, 255, 0.15) !important;
}

/* ---- 代码块 / 日志 ---- */
pre, .stCode, code {
  background: #060a12 !important;
  border: 1px solid rgba(34, 230, 255, 0.16) !important;
  border-radius: 12px !important;
}
pre code { color: #9ef0ff !important; font-size: 0.78rem !important; line-height: 1.55 !important; }

/* ---- 进度条 ---- */
.cyber-progress-label {
  display: flex; justify-content: space-between; align-items: baseline;
  font-size: 0.74rem; letter-spacing: 0.1em; color: var(--cy-dim); margin: 4px 0 7px 0;
}
.cyber-progress-label b { color: var(--cy-cyan); font-size: 0.92rem; letter-spacing: 0.04em; }
.cyber-progress {
  height: 14px; border-radius: 999px; overflow: hidden;
  background: #0a1120; border: 1px solid rgba(34, 230, 255, 0.25);
  box-shadow: inset 0 0 12px rgba(0, 0, 0, 0.6);
}
.cyber-progress > i {
  display: block; height: 100%; width: 0%;
  background: linear-gradient(90deg, #22e6ff, #7dd3fc 35%, #a855f7 75%, #ff4ecd);
  background-size: 200% 100%;
  transition: width 0.45s cubic-bezier(0.2, 0.8, 0.2, 1);
  animation: cyber-flow 2.4s linear infinite;
  box-shadow: 0 0 18px rgba(34, 230, 255, 0.55);
}
@keyframes cyber-flow { 0% { background-position: 0% 0; } 100% { background-position: 200% 0; } }

/* ---- 地图容器 ---- */
iframe[title="streamlit_folium.st_folium"] {
  border-radius: 16px !important;
  border: 1px solid rgba(34, 230, 255, 0.3) !important;
  box-shadow: 0 0 34px rgba(34, 230, 255, 0.12);
}

/* ---- 提示条 ---- */
div[data-testid="stAlert"], [data-testid="stNotification"] {
  border-radius: 12px !important;
  border: 1px solid rgba(34, 230, 255, 0.28) !important;
  background: rgba(10, 17, 32, 0.9) !important;
  color: #cfe9ff !important;
}
div[data-testid="stAlert"] p, div[data-testid="stAlert"] div,
[data-testid="stNotification"] p { color: #cfe9ff !important; }
div[data-testid="stAlert"] svg { fill: var(--cy-cyan) !important; }
[data-testid="stAlertContainer"] {
  background: rgba(10, 17, 32, 0.92) !important;
  border: 1px solid rgba(34, 230, 255, 0.3) !important;
  border-radius: 12px !important;
  box-shadow: 0 0 18px rgba(34, 230, 255, 0.08);
}
[data-testid="stAlertContainer"] * { color: #cfe9ff !important; }
[data-testid="stAlertContainer"] svg { fill: var(--cy-cyan) !important; }

/* ---- 上传控件 ---- */
[data-testid="stFileUploaderDropzone"] {
  background: rgba(10, 17, 32, 0.9) !important;
  border: 1px dashed rgba(34, 230, 255, 0.4) !important;
  border-radius: 12px !important;
}
[data-testid="stFileUploaderDropzone"] span,
[data-testid="stFileUploaderDropzone"] small,
[data-testid="stFileUploaderDropzone"] div { color: #8ea7c4 !important; }
[data-testid="stFileUploaderDropzone"] button {
  background: rgba(34, 230, 255, 0.12) !important;
  color: #bff3ff !important;
  border: 1px solid rgba(34, 230, 255, 0.4) !important;
  border-radius: 10px !important;
}

/* ---- 折叠面板 ---- */
[data-testid="stExpander"] details {
  border: 1px solid rgba(34, 230, 255, 0.22) !important;
  border-radius: 12px !important;
  background: rgba(10, 17, 32, 0.55) !important;
}
[data-testid="stExpander"] summary { color: #cfe9ff !important; }

/* ---- 分隔线 / 滚动条 ---- */
hr { border-color: rgba(34, 230, 255, 0.16); }
::-webkit-scrollbar { width: 9px; height: 9px; }
::-webkit-scrollbar-track { background: #070b14; }
::-webkit-scrollbar-thumb {
  border-radius: 999px;
  background: linear-gradient(180deg, rgba(34, 230, 255, 0.55), rgba(168, 85, 247, 0.55));
}
</style>
"""


def apply_theme():
    """注入一次性 CSS（每次 rerun 都要重发，Streamlit 不会记忆）。"""
    st.markdown(CYBER_CSS, unsafe_allow_html=True)


def render_banner():
    st.markdown(
        '<div class="cyber-banner">'
        '<h1>MC-OSM-GENERATOR · 现实世界转 Minecraft</h1>'
        '<p>框住一块真实地块，直接编译成 1.20.4 可加载存档 · 路网 / 水系 / 桥梁 / 建筑 / 地铁 / 生物群系由 OSM 数据长出</p>'
        '<div class="cyber-tags">'
        '<span class="cyber-tag">REAL-WORLD → VOXEL</span>'
        '<span class="cyber-tag">1.20.4</span>'
        '<span class="cyber-tag violet">SELF-VERIFIED</span>'
        '<span class="cyber-tag violet">.SCHEM EXPORT</span>'
        '</div></div>',
        unsafe_allow_html=True,
    )


_BUILD_RE = re.compile(r"生成建筑\s*(\d+)\s*/\s*(\d+)")


def percent_from_logs(logs):
    """把日志翻译成一个单调递增的百分比，纯经验权重，够用就好。"""
    pct = 4.0
    for line in logs:
        text = str(line)
        hit = _BUILD_RE.search(text)
        if hit:
            done, total = int(hit.group(1)), int(hit.group(2))
            if total > 0:
                pct = max(pct, 8.0 + 62.0 * done / total)
        if "水系" in text:
            pct = max(pct, 16.0)
        if "道路" in text:
            pct = max(pct, 24.0)
        if "桥梁" in text:
            pct = max(pct, 34.0)
        if "地铁" in text:
            pct = max(pct, 42.0)
        if "生态分区" in text:
            pct = max(pct, 12.0)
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


def render_progress(slot, pct, label="待命"):
    p = max(0, min(100, int(round(pct))))
    slot.markdown(
        '<div class="cyber-progress-label"><span>%s</span><b>%d%%</b></div>'
        '<div class="cyber-progress"><i style="width:%d%%"></i></div>'
        % ((label or "待命")[:46], p, p),
        unsafe_allow_html=True,
    )


# ============================================================================
# ============================================================================
# 页面配置（必须是第一个 Streamlit 调用）
# ============================================================================
st.set_page_config(page_title="MC-OSM-Generator · 现实世界转 Minecraft",
                   page_icon="🗺️", layout="wide", initial_sidebar_state="collapsed")
apply_theme()


DEMO_PASSWORD = _demo_password()
if DEMO_PASSWORD and not st.session_state.get("demo_unlocked"):
    st.markdown("### 🔒 在线演示访问口令")
    st.caption("该公开实例已启用访问口令；口令由部署者在 `DEMO_PASSWORD` 中配置。")
    _pwd = st.text_input("访问口令", type="password", key="demo_password_input")
    if st.button("进入演示", type="primary", use_container_width=True):
        if _pwd == DEMO_PASSWORD:
            st.session_state["demo_unlocked"] = True
            st.rerun()
        else:
            st.error("口令不正确。")
    st.stop()


DEFAULT_CENTER = (47.3704, 8.5410)
DEFAULT_ZOOM = 16
LOG_KEEP = 10


# ============================================================================
# 纯函数区（不碰 Streamlit，方便单独测试）
# ============================================================================
def pack_world(world_dir, level_name=None):
    """
    用标准库 shutil 把生成好的世界文件夹压成临时 .zip。
    zip 里保留世界文件夹这一层目录，解压后整个丢进 saves 即可。
    返回 zip 的绝对路径，失败返回 None。
    """
    d = os.path.abspath(str(world_dir).rstrip("\\/"))
    if not os.path.isdir(d):
        return None
    parent = os.path.dirname(d)
    name = os.path.basename(d) or (level_name or "OSMWorld")
    out_dir = os.path.join(tempfile.gettempdir(), "mc_zip")
    os.makedirs(out_dir, exist_ok=True)
    base = os.path.join(out_dir, "%s_%d" % (name, abs(hash(d)) % 1000000))
    try:
        return shutil.make_archive(base, "zip", parent, name)
    except Exception:
        return None


def default_saves_dir():
    """Windows 上是 %APPDATA%\\.minecraft\\saves；其它系统优先用户目录，不可写则退到临时目录。"""
    appdata = os.getenv("APPDATA")
    if appdata:
        return os.path.join(appdata, ".minecraft", "saves")
    candidate = os.path.join(os.path.expanduser("~"), ".minecraft", "saves")
    try:
        os.makedirs(candidate, exist_ok=True)
        probe = os.path.join(candidate, ".mc_write_probe")
        with open(probe, "w") as fh:
            fh.write("1")
        os.remove(probe)
        return candidate
    except Exception:
        return os.path.join(tempfile.gettempdir(), "mc_saves")


def writable_root(path):
    """把用户填的目录变成一定可写的落盘根目录：写不了就退到 /tmp。"""
    path = (path or "").strip()
    try:
        if path:
            os.makedirs(path, exist_ok=True)
            probe = os.path.join(path, ".mc_write_probe")
            with open(probe, "w") as fh:
                fh.write("1")
            os.remove(probe)
            return path
    except Exception:
        pass
    fallback = os.path.join(tempfile.gettempdir(), "mc_saves")
    os.makedirs(fallback, exist_ok=True)
    return fallback


def walk_points(node, acc):
    """递归收集 GeoJSON coordinates 里的所有 [经度, 纬度]。"""
    if isinstance(node, (list, tuple)):
        if len(node) == 2 and all(isinstance(v, (int, float)) for v in node):
            acc.append((float(node[0]), float(node[1])))
            return
        for item in node:
            walk_points(item, acc)


def bbox_from_drawings(drawings):
    """
    从 st_folium 返回的 all_drawings 里算出最小外接矩形。
    注意 GeoJSON 的顺序是 [经度, 纬度]，跟 (south, west, north, east) 是反的；
    矩形通常返回 5 个点、首尾重合，这里统一取 min/max，重合点不影响结果。
    """
    pts = []
    for feat in drawings or []:
        if not isinstance(feat, dict):
            continue
        geom = feat.get("geometry") or {}
        walk_points(geom.get("coordinates"), pts)
    if not pts:
        return None
    lngs = [p[0] for p in pts]
    lats = [p[1] for p in pts]
    south, north = min(lats), max(lats)
    west, east = min(lngs), max(lngs)
    if north - south <= 1e-9 or east - west <= 1e-9:
        return None
    return (south, west, north, east)


def same_bbox(a, b, eps=1e-9):
    if a is None or b is None:
        return a is b
    return all(abs(float(a[i]) - float(b[i])) <= eps for i in range(4))


def bbox_meters(bbox):
    """粗略换算选区实际米数，给用户一个尺寸感。"""
    south, west, north, east = bbox
    lat = math.radians((south + north) / 2.0)
    w = abs(east - west) * 111320.0 * math.cos(lat)
    h = abs(north - south) * 110540.0
    return w, h


def bbox_km2(bbox):
    """选区面积（km²），用于公开演示的配额检查。"""
    width_m, height_m = bbox_meters(bbox)
    return (width_m / 1000.0) * (height_m / 1000.0)


# ============================================================================
# 会话状态
# ============================================================================
if "bbox" not in st.session_state:
    st.session_state["bbox"] = None
if "map_epoch" not in st.session_state:
    st.session_state["map_epoch"] = 0
if "result" not in st.session_state:
    st.session_state["result"] = None
if "last_logs" not in st.session_state:
    st.session_state["last_logs"] = []
if "last_error" not in st.session_state:
    st.session_state["last_error"] = None


# ============================================================================
# 标题
# ============================================================================
render_banner()
st.link_button(
    "⬇️ 一键下载 Windows 桌面版（单包 GUI + CLI）",
    "https://github.com/cyrus8765/MC-OSM-Generator/releases/latest",
    use_container_width=False,
)

left, right = st.columns([6, 4], gap="large")


# ============================================================================
# 左列：地图框选
# ============================================================================
with left:
    m = folium.Map(location=list(DEFAULT_CENTER), zoom_start=DEFAULT_ZOOM,
                   tiles="https://{s}.tile.openstreetmap.fr/hot/{z}/{x}/{y}.png",
                   attr="© OpenStreetMap contributors · HOT", control_scale=True)

    Draw(
        export=False,
        draw_options={
            "rectangle": True,
            "polygon": False,
            "polyline": False,
            "circle": False,
            "circlemarker": False,
            "marker": False,
        },
        edit_options={"edit": True, "remove": True},
    ).add_to(m)

    _bb = st.session_state.get("bbox")
    if _bb:
        folium.Rectangle(
            bounds=[[_bb[0], _bb[1]], [_bb[2], _bb[3]]],
            color="#ff6b1a", weight=2, fill=True, fill_opacity=0.08,
            tooltip="当前选区",
        ).add_to(m)

    map_data = st_folium(
        m,
        key="osm_editor_%d" % st.session_state["map_epoch"],
        height=640,
        use_container_width=True,
        returned_objects=["all_drawings"],
    )

    _drawn = map_data.get("all_drawings") if isinstance(map_data, dict) else None
    _new_bb = bbox_from_drawings(_drawn)
    if _new_bb and not same_bbox(_new_bb, st.session_state.get("bbox")):
        st.session_state["bbox"] = _new_bb
        st.rerun()

    st.caption("用地图左上角的矩形工具框选范围；画歪了可以点撤销，或用右侧「清除选区」重来。")

    st.divider()
    st.markdown("#### 高度图（可选）")
    uploaded = st.file_uploader(
        "上传灰度 PNG 或 GeoTIFF 高程图",
        type=["png", "jpg", "jpeg", "tif", "tiff"],
        help="不上传就用内置演示高度图。上传后按灰度/海拔线性映射到 Y=-20~100；"
             "读 .tif 需要先 pip install rasterio",
    )
    if uploaded is not None:
        safe = os.path.basename(str(uploaded.name).replace("\\", "/")) or "heightmap"
        key = "%s_%d" % (safe, uploaded.size)
        if st.session_state.get("hm_key") != key:
            fd, tmp_path = tempfile.mkstemp(prefix="mc_hm_", suffix="_" + safe)
            os.close(fd)
            with open(tmp_path, "wb") as f:
                f.write(uploaded.getbuffer())
            st.session_state["hm_key"] = key
            st.session_state["hm_path"] = tmp_path
        st.success("已加载：%s（%.1f KB）" % (safe, uploaded.size / 1024.0))
        st.caption("本地路径：%s" % st.session_state.get("hm_path"))
    else:
        st.session_state["hm_key"] = None
        st.session_state["hm_path"] = None


# ============================================================================
# 右列：控制面板
# ============================================================================
with right:
    st.markdown("### ① 选区")
    bbox = st.session_state.get("bbox")

    if bbox:
        south, west, north, east = bbox
        c1, c2 = st.columns(2)
        c1.metric("south（南）", "%.6f" % south)
        c2.metric("north（北）", "%.6f" % north)
        c1.metric("west（西）", "%.6f" % west)
        c2.metric("east（东）", "%.6f" % east)
        st.code("bbox = (%.6f, %.6f, %.6f, %.6f)" % (south, west, north, east),
                language="python")
        mw, mh = bbox_meters(bbox)
        st.caption("实际约 %.0f m × %.0f m（生成时按 1 方块 ≈ 1 米铺开）" % (mw, mh))
    else:
        st.info("还没有选区。先在地图上拖一个矩形。")

    if st.button("清除选区", use_container_width=True):
        st.session_state["bbox"] = None
        st.session_state["result"] = None
        st.session_state["last_error"] = None
        st.session_state["map_epoch"] = st.session_state.get("map_epoch", 0) + 1
        st.rerun()

    st.divider()

    st.markdown("### ② 参数")
    saves_dir = st.text_input("存档路径", value=default_saves_dir(),
                              help=".minecraft/saves 目录，生成时会在这里建世界文件夹")
    world_name = st.text_input("世界名称", value="OSMWorld")

    map_size = st.number_input("地图尺寸 map_size", min_value=64,
                               max_value=DEMO_MAX_MAP_SIZE,
                               value=min(100, DEMO_MAX_MAP_SIZE), step=16,
                               help="方块边长，内部会补齐到 16 的倍数；"
                                    "在线演示上限 %d 格，本地可用 MC_OSM_DEMO_MAX_SIZE 放宽"
                                    % DEMO_MAX_MAP_SIZE)
    st.caption("演示实例上限 %d 格、选区约 %.0f km²；需要更大规模请用桌面版或 CLI。"
               % (DEMO_MAX_MAP_SIZE, DEMO_MAX_BBOX_KM2))

    use_osm = st.checkbox("生成 OSM 建筑（use_osm）", value=True)
    schem_on = st.checkbox("导出为投影文件 (.schem)", value=False,
                           help="额外导出一份 Sponge v2 结构文件，可直接用 WorldEdit / Litematica 粘贴")
    fit_existing = st.checkbox("融合已有地形（fit_existing）", value=False,
                               help="同一目录重复生成时，让新地形和旧地形在边界无缝衔接")

    translate_on = st.checkbox(
        "翻译告示牌名称",
        value=False,
        help="只翻译建筑门牌 / 地铁站名；优先使用 OSM 的 name:zh / name:en 标签，"
             "缺标签才调用翻译器。默认关闭，不影响生成速度。")
    translate_target = "zh"
    translate_provider = "auto"
    translate_source = "auto"
    translate_engine = "bing"
    translate_model = ""
    translate_endpoint = ""
    translate_max_items = 80
    if translate_on:
        tc1, tc2 = st.columns(2)
        with tc1:
            translate_target = st.selectbox(
                "目标语言", [code for code, _ in TRANSLATE_TARGETS],
                format_func=lambda code: dict(TRANSLATE_TARGETS).get(code, code),
                index=0)
        with tc2:
            translate_provider = st.selectbox(
                "翻译器", [code for code, _ in TRANSLATE_PROVIDERS],
                format_func=lambda code: dict(TRANSLATE_PROVIDERS).get(code, code),
                index=0)
        with st.expander("翻译器高级设置", expanded=False):
            translate_source = st.text_input("源语言（auto / en / de / ja …）",
                                             value="auto")
            translate_engine = st.text_input("Translators 引擎", value="bing",
                                             help="仅 provider=translators 时生效")
            translate_model = st.text_input(
                "模型名", value="",
                help="Ollama 默认 qwen2.5:7b；OpenAI 兼容 / Hy-MT3 必填")
            translate_endpoint = st.text_input(
                "服务地址", value="",
                help="Ollama 默认 127.0.0.1:11434；OpenAI 兼容默认 127.0.0.1:8000/v1")
            translate_max_items = st.number_input(
                "最多翻译名称数", min_value=1, max_value=300, value=80, step=10)
        st.caption("公开演示建议用“自动”或 Argos 离线；在线翻译可能受网络影响，"
                   "失败时自动保留原文，不会中断生成。")

    with st.expander("细节：道路 / 水系 / 公园 / 屋顶", expanded=False):
        road_on = st.checkbox("铺道路（highway）", value=True)
        water_on = st.checkbox("放水系（waterway / natural=water）", value=True)
        tree_on = st.checkbox("公园种树（leisure=park）", value=True)
        roof_style = st.selectbox("屋顶样式", ["gable", "flat"], index=0,
                                  format_func=lambda v: "人字坡（楼梯）" if v == "gable" else "平顶")

    target_dir = os.path.join(saves_dir, world_name) if saves_dir and world_name else ""
    if target_dir:
        st.caption("输出目录：%s" % os.path.abspath(target_dir))

    st.divider()

    st.markdown("### ③ 执行")
    clicked = st.button("开始生成", type="primary", use_container_width=True)

    progress_slot = st.empty()
    render_progress(progress_slot, 0, "待命 · 等待开始")
    st.caption("日志（最近 %d 条）" % LOG_KEEP)
    log_container = st.empty()
    log_container.code("\n".join(st.session_state["last_logs"]) or "尚未开始。",
                       language="text")

    if clicked:
        if not bbox:
            st.warning("请先在地图上框选一个矩形范围。")
        elif bbox_km2(bbox) > DEMO_MAX_BBOX_KM2:
            st.warning("选区约 %.0f km²，超过演示实例的 %.0f km² 上限；"
                       "请缩小范围，或改用桌面版 / CLI。"
                       % (bbox_km2(bbox), DEMO_MAX_BBOX_KM2))
        elif not (saves_dir or "").strip():
            st.warning("请填写存档路径。")
        elif not (world_name or "").strip():
            st.warning("请填写世界名称。")
        else:
            logs = []

            def on_progress(msg):
                logs.append(str(msg))
                log_container.code("\n".join(logs[-LOG_KEEP:]), language="text")
                render_progress(progress_slot, percent_from_logs(logs), str(msg))

            result = None
            err = None
            try:
                with st.spinner("正在生成地图，请稍候"):
                    result = core.generate_world(
                        bbox=bbox,
                        save_path=os.path.abspath(os.path.join(writable_root(saves_dir), world_name)),
                        status_callback=on_progress,
                        map_size=int(map_size),
                        use_osm=bool(use_osm),
                        fit_existing=bool(fit_existing),
                        heightmap_path=st.session_state.get("hm_path"),
                        road_on=bool(road_on),
                        water_on=bool(water_on),
                        tree_on=bool(tree_on),
                        roof_style=str(roof_style),
                        make_zip=False,
                        schematic=bool(schem_on),
                        translate_on=bool(translate_on),
                        translate_target=translate_target,
                        translate_provider=translate_provider,
                        translate_source=translate_source,
                        translate_engine=translate_engine,
                        translate_model=translate_model,
                        translate_endpoint=translate_endpoint,
                        translate_max_items=int(translate_max_items),
                    )
            except Exception as e:
                err = e

            st.session_state["last_logs"] = logs[-LOG_KEEP:]
            if err is None:
                render_progress(progress_slot, 100, "完成")
            else:
                render_progress(progress_slot, 0, "失败")

            if err is not None:
                st.session_state["result"] = None
                st.session_state["last_error"] = {
                    "msg": "%s: %s" % (type(err).__name__, err),
                    "tb": traceback.format_exc(),
                }
            else:
                st.session_state["result"] = result
                st.session_state["last_error"] = None
            st.rerun()

    # ---------- 结果展示 ----------
    last_error = st.session_state.get("last_error")
    if last_error:
        st.divider()
        st.markdown("### ④ 结果")
        st.error("生成失败：%s" % last_error["msg"])
        with st.expander("查看完整堆栈"):
            st.code(last_error["tb"], language="python")

    result = st.session_state.get("result")
    if result:
        st.divider()
        st.markdown("### ④ 结果")
        if result.get("ok"):
            st.success("生成成功：%s" % result["world_dir"])
        else:
            problems = 0
            if isinstance(result.get("verify"), dict):
                problems = result["verify"].get("problems", 0)
            st.error("存档已写入，但自检发现 %d 处问题，详见下方 verify.messages" % problems)

        c1, c2, c3 = st.columns(3)
        c1.metric("耗时", "%.2f s" % result["elapsed"])
        c2.metric("区块数", result["chunks"])
        c3.metric("建筑数", result["buildings"])

        c4, c5 = st.columns(2)
        c4.metric("区域文件", "%.0f KB" % (result["region_bytes"] / 1024.0))
        c5.metric("出生点", "%d, %d, %d" % result["spawn"])

        e1, e2, e3, e4 = st.columns(4)
        e1.metric("建筑面积", "%.0f m²" % result.get("floor_area", 0))
        e2.metric("道路面积", "%.0f m²" % result.get("road_area", 0))
        e3.metric("宝箱", result.get("chests", 0))
        e4.metric("门前告示牌", result.get("signs", 0))

        d1, d2, d3, d4 = st.columns(4)
        d1.metric("道路格", result.get("roads", 0))
        d2.metric("水面格", result.get("water", 0))
        d3.metric("树", result.get("trees", 0))
        d4.metric("楼梯", result.get("stairs", 0))

        tr = result.get("translation") or {}
        if tr:
            st.caption(
                "告示牌翻译：%s → %s · 成功 %d · OSM 标签命中 %d · 缓存 %d · 跳过 %d · 失败 %d"
                % (tr.get("provider", "off"), tr.get("target", "zh"),
                   tr.get("translated", 0), tr.get("tag_hits", 0),
                   tr.get("cached", 0), tr.get("skipped", 0),
                   tr.get("failed", 0)))

        preview = result.get("preview")
        if preview and os.path.exists(preview):
            st.image(preview, caption="俯视预览（world_dir/preview.png）",
                     use_container_width=True)

        if st.session_state.get("bundle_src") != result["world_dir"]:
            st.session_state["bundle_path"] = None
        bundle_path = st.session_state.get("bundle_path")
        if not bundle_path or not os.path.exists(bundle_path):
            try:
                bundle_info = core.export_bundle(
                    result["world_dir"],
                    preview_path=preview,
                    schematic_path=result.get("schematic"),
                    level_name=result["level_name"])
                bundle_path = bundle_info["bundle_path"]
            except Exception as exc:
                bundle_path = None
                st.warning("一键打包失败：%s" % exc)
            st.session_state["bundle_path"] = bundle_path
            st.session_state["bundle_src"] = result["world_dir"]

        if bundle_path and os.path.exists(bundle_path):
            with open(bundle_path, "rb") as f:
                bundle_blob = f.read()
            st.download_button(
                "⬇️ 一键下载完整包（%.1f KB）" % (len(bundle_blob) / 1024.0),
                data=bundle_blob,
                file_name="%s-bundle.zip" % result["level_name"],
                mime="application/zip",
                type="primary",
                use_container_width=True,
            )
            st.caption("完整包 = world 文件夹 + preview.png + 可选 .schem + 安装说明.txt。")
        else:
            st.warning("完整包生成失败，可退回下面的单独存档 zip。")

        if st.session_state.get("zip_src") != result["world_dir"]:
            st.session_state["zip_path"] = None
        zip_path = st.session_state.get("zip_path")
        if not zip_path or not os.path.exists(zip_path):
            zip_path = pack_world(result["world_dir"], result["level_name"])
            if not zip_path:
                zip_path = result.get("zip_path")
            st.session_state["zip_path"] = zip_path
            st.session_state["zip_src"] = result["world_dir"]

        if zip_path and os.path.exists(zip_path):
            with open(zip_path, "rb") as f:
                blob = f.read()
            st.download_button(
                "⬇️ 仅下载存档 .zip（%.1f KB）" % (len(blob) / 1024.0),
                data=blob,
                file_name="%s.zip" % result["level_name"],
                mime="application/zip",
                use_container_width=True,
            )
            st.caption("压缩包内已含 %s 文件夹，解压后整个放进 .minecraft/saves 即可。"
                       % result["level_name"])
        else:
            st.warning("打包失败，可直接把 world_dir 文件夹拷进 saves 目录。")

        schem_path = result.get("schematic")
        if schem_path and os.path.exists(schem_path):
            with open(schem_path, "rb") as f:
                schem_blob = f.read()
            st.download_button(
                "⬇️ 下载投影文件 .schem（%.1f KB）" % (len(schem_blob) / 1024.0),
                data=schem_blob,
                file_name=os.path.basename(schem_path),
                mime="application/octet-stream",
                use_container_width=True,
            )
            st.caption("WorldEdit：//schem load %s 然后 //paste；"
                       "Litematica：放进 schematics 目录即可加载。"
                       % os.path.basename(schem_path))
        elif schem_on:
            st.warning("已勾选导出投影文件，但本次没有产出 .schem，请查看日志。")

        for w in result.get("warnings", []) or []:
            st.warning(w)

        with st.expander("完整 result（含自检明细）", expanded=False):
            st.json(result)

        st.caption("把「%s」整个文件夹拷进 .minecraft/saves 就能在 1.20.4 里打开。"
                   % result["level_name"])
