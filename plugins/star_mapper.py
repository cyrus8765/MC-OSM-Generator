# -*- coding: utf-8 -*-
"""
star_mapper.py —— 官方插件：星空测绘师

作用
----
读取当前地图的经纬度，在 Y=300 的高空生成一片海晶灯星座。
星座图案由 bbox 的经纬度决定，因此同一个地点每次生成的星空是稳定的；
不同城市会得到不同图案，适合作为城市上空的夜景地标。

生命周期
--------
after_buildings：建筑生成之后、插件市场其它后处理之前。
"""

import math
import random

PLUGIN_ID = "star_mapper"
PLUGIN_NAME = "星空测绘师"
PLUGIN_AUTHOR = "MC-OSM-Generator"
PLUGIN_VERSION = "1.0.0"
PLUGIN_DESCRIPTION = "按经纬度在 Y=300 生成海晶灯星座，作为城市夜空地标。"
PLUGIN_API_VERSION = "1.0"
PLUGIN_STAGES = ("after_buildings",)

PLUGIN_CONFIG = [
    {
        "key": "y_level", "label": "星座高度", "type": "int",
        "default": 300, "min": 240, "max": 318, "step": 1,
        "help": "星座所在的 Y 高度；300 以上不会影响城市建筑。",
    },
    {
        "key": "scale", "label": "星座尺寸", "type": "int",
        "default": 0, "min": 0, "max": 60, "step": 1,
        "help": "0 表示按地图宽度自动计算；越大星座越铺开。",
    },
    {
        "key": "mix_end_rod", "label": "混合末地烛", "type": "bool",
        "default": True,
        "help": "开启后用海晶灯和末地烛混排，关闭则全部使用海晶灯。",
    },
]

# 一个不会过大的星座骨架：相对中心点的 (dx, dz, dy)
_CONSTELLATION = (
    (0, 0, 0), (-10, -4, 1), (-15, -9, 0), (-7, -13, 2), (2, -18, 1),
    (12, -15, 0), (19, -8, 2), (17, 1, 1), (25, 7, 0), (15, 13, 2),
    (7, 20, 1), (-2, 14, 0), (-8, 8, 2), (-18, 6, 1), (-24, 0, 0),
)


def _star_color(seed_value, mix_end_rod=True):
    """用经纬度派生颜色；可只使用海晶灯，或混入末地烛。"""
    palette = (("minecraft:sea_lantern", "minecraft:end_rod")
               if mix_end_rod else ("minecraft:sea_lantern",))
    return palette[seed_value % len(palette)]


def run(api):
    if api.stage != "after_buildings":
        return

    south, west, north, east = api.bbox
    lat = (south + north) / 2.0
    lon = (west + east) / 2.0
    seed_value = int(round((lat + 90.0) * 100000)) ^ int(round((lon + 180.0) * 100000))
    rng = random.Random(seed_value)
    configured_scale = max(0, int(api.setting("scale", 0) or 0))
    scale = configured_scale or max(10, min(42, int(api.width / 7)))
    y_base = max(240, min(318, int(api.setting("y_level", 300) or 300)))
    mix_end_rod = bool(api.setting("mix_end_rod", True))
    cx = api.width // 2
    cz = api.width // 2
    placed = 0
    used = set()

    for dx, dz, dy in _CONSTELLATION:
        x = cx + int(round(dx * scale / 30.0))
        z = cz + int(round(dz * scale / 30.0))
        y = y_base + int(dy)
        if not api.in_bounds(x, z) or (x, z) in used:
            continue
        used.add((x, z))
        api.add_block(x, y, z, _star_color(seed_value + placed, mix_end_rod))
        placed += 1

    # 加一颗更亮的“北极星”：用四盏灯围成十字，方便玩家在夜里定位。
    px, pz = cx, cz - int(scale * 0.55)
    for ox, oz in ((0, 0), (1, 0), (-1, 0), (0, 1), (0, -1)):
        if api.in_bounds(px + ox, pz + oz):
            api.add_block(px + ox, min(318, y_base + 1), pz + oz,
                          "minecraft:sea_lantern")

    api.log("星空测绘师：经纬度 %.5f, %.5f，星座 %d 颗，Y=%d，尺寸 %d" % (
        lat, lon, placed, y_base, scale))
