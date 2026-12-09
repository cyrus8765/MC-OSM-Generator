# -*- coding: utf-8 -*-
"""
battle_royale.py —— 官方插件：楼顶大逃杀

作用
----
1. 找出全城最高的一栋楼，在楼顶中心放置信标；
2. 随机挑选最多 5 栋其他建筑，在楼顶放置带原版战利品表的箱子；
3. 所有坐标来自 api.buildings，不依赖主程序内部的建筑对象。

生命周期
--------
after_buildings：建筑生成完成之后执行。
"""

import random

PLUGIN_ID = "battle_royale"
PLUGIN_NAME = "楼顶大逃杀"
PLUGIN_AUTHOR = "MC-OSM-Generator"
PLUGIN_VERSION = "1.0.0"
PLUGIN_DESCRIPTION = "最高楼顶生成信标，随机楼顶生成带战利品表的箱子，适合大逃杀玩法。"
PLUGIN_API_VERSION = "1.0"
PLUGIN_STAGES = ("after_buildings",)

_MAX_CHESTS = 5
_LOOT_TABLES = (
    "minecraft:chests/simple_dungeon",
    "minecraft:chests/abandoned_mineshaft",
    "minecraft:chests/village/village_weaponsmith",
    "minecraft:chests/pillager_outpost",
)


def _valid_buildings(api):
    out = []
    for b in api.buildings or []:
        try:
            x, z = b.get("center") or (0, 0)
            roof = int(b.get("roof_y", 0))
        except (TypeError, ValueError):
            continue
        if api.in_bounds(x, z) and 0 < roof < 318:
            out.append(b)
    return out


def run(api):
    if api.stage != "after_buildings":
        return
    buildings = _valid_buildings(api)
    if not buildings:
        api.log("没有可用的建筑摘要，跳过楼顶大逃杀", "warn")
        return

    rng = random.Random(int(api.seed or 0) ^ 0xB4771E)
    ordered = sorted(buildings, key=lambda b: int(b.get("roof_y", 0)), reverse=True)
    top = ordered[0]
    tx, tz = top.get("center")
    top_y = min(318, int(top.get("roof_y", 0)) + 1)
    api.add_beacon(tx, top_y, tz)
    api.log("最高楼顶信标：%s（%d, %d, %d）" % (
        top.get("name") or top.get("type") or "未命名建筑", tx, top_y, tz))

    candidates = [b for b in ordered[1:] if b is not top]
    rng.shuffle(candidates)
    placed = 0
    used = {(int(tx), int(tz))}
    for b in candidates:
        if placed >= _MAX_CHESTS:
            break
        bx, bz = b.get("center") or (0, 0)
        key = (int(bx), int(bz))
        if key in used:
            continue
        used.add(key)
        by = min(318, int(b.get("roof_y", 0)) + 1)
        loot = _LOOT_TABLES[(placed + int(api.seed or 0)) % len(_LOOT_TABLES)]
        api.add_chest(bx, by, bz, loot_table=loot)
        placed += 1

    api.log("楼顶大逃杀：最高楼 1 座，战利品箱 %d 个" % placed)
