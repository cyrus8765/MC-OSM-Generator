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


def _choose_points(api):
    for road in api.roads or []:
        line = road.get("line") or []
        if len(line) >= 2:
            pts = [(int(x), int(z)) for x, z in line]
            sampled = _interpolate(pts, _STEP)
            if sampled:
                return sampled, str(road.get("name") or road.get("kind") or "道路")
    cells = sorted((int(x), int(z)) for x, z in (api.road_cells or set()))
    return cells[::_STEP], "道路格"


def run(api):
    if api.stage != "after_buildings":
        return
    if api.H is None:
        api.log("没有高度图，跳过跑酷路线", "warn")
        return

    points, source = _choose_points(api)
    if not points:
        api.log("没有找到可用的道路线，跳过跑酷路线", "warn")
        return

    placed = 0
    checkpoints = 0
    used = set()
    for index, (x, z) in enumerate(points):
        if placed >= _MAX_BLOCKS:
            break
        if not api.in_bounds(x, z) or (x, z) in used:
            continue
        ground = api.height(x, z)
        if ground is None:
            continue
        y = int(ground) + _HEIGHT_ABOVE_GROUND
        if y >= 318:
            continue
        used.add((x, z))
        api.add_block(x, y, z, "minecraft:slime_block")
        placed += 1
        if index % 14 == 0:
            api.add_block(x, y + 2, z, "minecraft:sea_lantern")
            checkpoints += 1

    api.log("街道跑酷：沿 %s 生成 %d 块粘液块，%d 个 checkpoint" % (
        source, placed, checkpoints))
