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

PLUGIN_CONFIG = [
    {
        "key": "max_chests", "label": "战利品箱数量", "type": "int",
        "default": 5, "min": 1, "max": 12, "step": 1,
        "help": "除最高楼信标外，随机楼顶最多放置多少个战利品箱。",
    },
    {
        "key": "beacon_on", "label": "最高楼信标", "type": "bool",
        "default": True,
        "help": "关闭后只生成战利品箱，不放置最高楼信标。",
    },
    {
        "key": "loot_theme", "label": "战利品主题", "type": "choice",
        "default": "mixed",
        "choices": [
            {"value": "mixed", "label": "混合（地牢/矿洞/村庄）"},
            {"value": "military", "label": "军事（掠夺者前哨）"},
            {"value": "village", "label": "村庄（武器匠）"},
        ],
        "help": "控制箱子使用的原版战利品表类型。",
    },
]

_MAX_CHESTS = 5
_LOOT_TABLES = (
    "minecraft:chests/simple_dungeon",
    "minecraft:chests/abandoned_mineshaft",
    "minecraft:chests/village/village_weaponsmith",
    "minecraft:chests/pillager_outpost",
)
_LOOT_THEMES = {
    "mixed": _LOOT_TABLES,
    "military": ("minecraft:chests/pillager_outpost",),
    "village": ("minecraft:chests/village/village_weaponsmith",),
}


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
    beacon_on = bool(api.setting("beacon_on", True))
    if beacon_on:
        api.add_beacon(tx, top_y, tz)
        api.log("最高楼顶信标：%s（%d, %d, %d）" % (
            top.get("name") or top.get("type") or "未命名建筑", tx, top_y, tz))
    else:
        api.log("已关闭最高楼信标", "info")

    max_chests = max(0, int(api.setting("max_chests", _MAX_CHESTS) or 0))
    theme = str(api.setting("loot_theme", "mixed") or "mixed")
    loot_tables = _LOOT_THEMES.get(theme, _LOOT_TABLES)
    candidates = [b for b in ordered[1:] if b is not top]
    rng.shuffle(candidates)
    placed = 0
    used = {(int(tx), int(tz))}
    for b in candidates:
        if placed >= max_chests:
            break
        bx, bz = b.get("center") or (0, 0)
        key = (int(bx), int(bz))
        if key in used:
            continue
        used.add(key)
        by = min(318, int(b.get("roof_y", 0)) + 1)
        loot = loot_tables[(placed + int(api.seed or 0)) % len(loot_tables)]
        api.add_chest(bx, by, bz, loot_table=loot)
        placed += 1

    api.log("楼顶大逃杀：最高楼信标 %s，战利品箱 %d 个（主题 %s）" % (
        "已生成" if beacon_on else "已关闭", placed, theme))
