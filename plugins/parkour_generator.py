# -*- coding: utf-8 -*-
"""
parkour_generator.py —— 官方插件：街道跑酷路线

作用
----
读取已生成的道路线（OSM highway），沿道路每隔几格放置一块悬浮的粘液块，
在街道上方形成一条可跳跃的跑酷路线；每隔一段放一盏海晶灯作为 checkpoint。

设计原则
--------
1. 只读取 api.roads / api.H，不修改主程序的道路与建筑；
2. 所有方块都通过 api.add_block 写入，普通模式和流式 ChunkSpool 都能工作；
3. 最多生成 700 个方块，避免在 2048 大地图上无意中制造巨型结构。
"""

import math

PLUGIN_ID = "parkour_generator"
PLUGIN_NAME = "街道跑酷生成器"
PLUGIN_AUTHOR = "MC-OSM-Generator"
PLUGIN_VERSION = "1.0.0"
PLUGIN_DESCRIPTION = "沿街道上空生成粘液块跑酷路线，适合跑酷地图和城市探索。"
PLUGIN_API_VERSION = "1.0"
PLUGIN_STAGES = ("after_buildings",)

# GUI 会根据这个定义自动生成「⚙️ 设置」弹窗。
PLUGIN_CONFIG = [
    {
        "key": "block", "label": "方块类型", "type": "choice",
        "default": "minecraft:slime_block",
        "choices": [
            {"value": "minecraft:slime_block", "label": "粘液块（弹性）"},
            {"value": "minecraft:honey_block", "label": "蜂蜜块（缓慢）"},
            {"value": "minecraft:packed_ice", "label": "浮冰（滑行）"},
            {"value": "minecraft:sea_lantern", "label": "海晶灯（发光）"},
            {"value": "minecraft:gold_block", "label": "金块（醒目）"},
        ],
        "help": "跑酷路线的主方块；海晶灯会额外发光，适合夜景。",
    },
    {
        "key": "step", "label": "间隔距离", "type": "int",
        "default": 3, "min": 1, "max": 12, "step": 1,
        "help": "沿道路每隔多少格放一块；越大越难跳。",
    },
    {
        "key": "height", "label": "离地高度", "type": "int",
        "default": 4, "min": 2, "max": 20, "step": 1,
        "help": "路线相对地面的高度（格）。",
    },
    {
        "key": "max_blocks", "label": "最大方块数", "type": "int",
        "default": 700, "min": 100, "max": 3000, "step": 50,
        "help": "防止在超大地图上生成过多跑酷方块。",
    },
    {
        "key": "checkpoint_every", "label": "检查点间隔", "type": "int",
        "default": 14, "min": 4, "max": 50, "step": 1,
        "help": "每隔多少个采样点放一盏海晶灯 checkpoint。",
    },
]

_MAX_BLOCKS = 700
_STEP = 3
_HEIGHT_ABOVE_GROUND = 4


def _interpolate(points, step):
    """把折线按固定水平间距采样；返回去重后的 (x, z) 列表。"""
    result = []
    seen = set()
    for i in range(len(points) - 1):
        x0, z0 = points[i]
        x1, z1 = points[i + 1]
        dx, dz = x1 - x0, z1 - z0
        distance = math.hypot(dx, dz)
        count = max(1, int(distance // step))
        for n in range(count):
            t = n / float(count)
            x = int(round(x0 + dx * t))
            z = int(round(z0 + dz * t))
            key = (x, z)
            if key not in seen:
                seen.add(key)
                result.append(key)
    return result


def _choose_points(api, step):
    for road in api.roads or []:
        line = road.get("line") or []
        if len(line) >= 2:
            pts = [(int(x), int(z)) for x, z in line]
            sampled = _interpolate(pts, step)
            if sampled:
                return sampled, str(road.get("name") or road.get("kind") or "道路")
    cells = sorted((int(x), int(z)) for x, z in (api.road_cells or set()))
    return cells[::step], "道路格"


def run(api):
    if api.stage != "after_buildings":
        return
    if api.H is None:
        api.log("没有高度图，跳过跑酷路线", "warn")
        return

    block = str(api.setting("block", "minecraft:slime_block") or "minecraft:slime_block")
    if api.block_id(block) is None:
        block = "minecraft:slime_block"
    step = max(1, int(api.setting("step", _STEP) or _STEP))
    height = max(2, int(api.setting("height", _HEIGHT_ABOVE_GROUND)
                     or _HEIGHT_ABOVE_GROUND))
    max_blocks = max(1, int(api.setting("max_blocks", _MAX_BLOCKS) or _MAX_BLOCKS))
    checkpoint_every = max(1, int(api.setting("checkpoint_every", 14) or 14))

    points, source = _choose_points(api, step)
    if not points:
        api.log("没有找到可用的道路线，跳过跑酷路线", "warn")
        return

    placed = 0
    checkpoints = 0
    used = set()
    for index, (x, z) in enumerate(points):
        if placed >= max_blocks:
            break
        if not api.in_bounds(x, z) or (x, z) in used:
            continue
        ground = api.height(x, z)
        if ground is None:
            continue
        y = int(ground) + height
        if y >= 318:
            continue
        used.add((x, z))
        api.add_block(x, y, z, block)
        placed += 1
        if index % checkpoint_every == 0:
            api.add_block(x, y + 2, z, "minecraft:sea_lantern")
            checkpoints += 1

    api.log("街道跑酷：沿 %s 生成 %d 块 %s，%d 个 checkpoint（间隔 %d 格，离地 %d 格）" % (
        source, placed, block, checkpoints, step, height))
