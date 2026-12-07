# -*- coding: utf-8 -*-
"""
core.py —— Minecraft Java 版（1.18+ / 1.20.4）地图生成内核。

设计原则：
1. 纯标准库实现 NBT 编解码、region(.mca) 读写、位打包，不依赖 anvil-parser。
2. 只对外暴露 generate_world(bbox, save_path, status_callback)，其余全是内部实现。
3. 全文件没有任何控制台打印，所有进度都通过 status_callback 回传，方便 Streamlit 等
   前端实时刷新。
4. 三块容易出错的逻辑原样保留：
   - FIT_EXISTING：读取存档里已有区块的 WORLD_SURFACE 高度图，按距离加权融合，
     让新地形和旧地形在边界处无缝衔接；
   - PLATFORM：防虚空保底，每一列都从 BASE_Y 的基岩开始实心填充，并且写满整个
     MAP_W x MAP_W 区块范围，出生点用真实地表高度；
   - Web Mercator 投影：把经纬度映射成方块坐标，方块/米比例按 cos(纬度) 校正。

高度图约定（Minecraft Wiki, Chunk format）：
    highestBlockY = (yPos * 16) - 1 + value
    也就是写入 Heightmaps 时 value = 表层方块 Y + 65，读取时反过来减 65。
"""

import gzip
import json
import math
import os
import random
import struct
import tempfile
import threading
import time
import zipfile
import zlib
from io import BytesIO

try:
    import requests
except ImportError:
    requests = None


# ============================================================================
# 配置区（模块级默认值，generate_world 会在调用期间临时覆盖并还原）
# ============================================================================
WORLD = "TestWorld"
DVER = 3700
VER = "1.20.4"
SEED = 20261207

HEIGHTMAP = "heightmap.png"
MAP_SIZE = 100
MAP_Y_MIN = -20
MAP_Y_MAX = 100
BASE_Y = -64
MIN_SURFACE = BASE_Y + 4

FLOOR_BLOCK = "minecraft:bedrock"
SUBSURFACE_BLOCK = "minecraft:dirt"
SURFACE_BLOCK = "minecraft:grass_block"
BODY_BLOCK = "minecraft:stone"

EDGE_MODE = "taper"
TAPER = 16
BLEND_TARGET_Y = 63

FIT_EXISTING = False
FIT_RADIUS = 24

PLATFORM = True

OSM_ENABLED = True
OSM_TIMEOUT = 90
OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.osm.ch/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
]

LEVEL_HEIGHT = 3
DEFAULT_BUILDING_LEVELS = 1
MAX_BUILDING_HEIGHT = 96

WALL_STONE_BRICK = "minecraft:stone_bricks"
WALL_BRICK = "minecraft:bricks"
WALL_WHITE = "minecraft:white_concrete"
WALL_GRAY = "minecraft:light_gray_concrete"
ROOF_SLAB = "minecraft:smooth_stone_slab"
ROOF_WOOD = "minecraft:dark_oak_planks"
GLASS = "minecraft:glass_pane"

SACRED_TYPES = ("church", "cathedral", "chapel", "abbey", "monastery", "temple",
                "mosque", "synagogue", "shrine", "basilica")
HOUSE_TYPES = ("house", "residential", "apartments", "detached", "semidetached_house",
               "terrace", "dormitory", "bungalow", "cabin", "farm", "farmhouse", "villa")
SHOP_TYPES = ("retail", "commercial", "office", "supermarket", "kiosk", "shop",
              "hotel", "restaurant", "warehouse", "industrial", "garage")

ROAD_ON = True
ROAD_WIDTH_MAIN = 3
ROAD_WIDTH_WALK = 1
RIVER_WIDTH = 2
WATER_ON = True
TREE_ON = True
PARKS_ON = True
WATER_DEPTH = 2
TREE_CHANCE = 0.05
TREE_TRUNK_MIN = 3
TREE_TRUNK_MAX = 5
ROOF_STYLE = "gable"
GABLE_TYPES = HOUSE_TYPES + ("church", "chapel", "religious")
ROOF_GABLE_MAX_HEIGHT = 15
ROOF_RISE_MAX = 6
ROOF_FLIP = False
FLOOR_ON = True
FLOOR_STEP = 4
FLOOR_MIN_HEIGHT = 4
DECOR_ON = True
TALL_ROOF_HEIGHT = 30
BLOCK_ENTITIES = {}

SEA_LEVEL = 62
SEA_ON = True
BEACH_BAND = 2
VEG_CHANCE = 0.10
SNOW_LINE = 92
ROCK_LINE = 82
EDGE_STYLE = "ring"
EDGE_RING_W = 15
EDGE_RING_H = 30
EDGE_OCEAN_W = 20
SEA_FLOOR = 40
WORKERS = 1
BLOCK_M = 1.0
EDGE_OCEAN = False
SURF = {}
BIOME = {}
ZONE = {}
SUBWAY_Y = -30
WATERFALL_DROP = 7
FALL_CELLS = 0


def surf_pair(x, z, h):
    """
    某一列的地表/次表层材质。真实海平面附近给沙子当沙滩，
    高海拔先露岩再上雪，其余是草 + 泥土。
    """
    p = SURF.get((x, z))
    if p is not None:
        return p
    if SEA_ON and h <= SEA_LEVEL + BEACH_BAND:
        return (BID_SAND, BID_SAND)
    if h >= SNOW_LINE:
        return (BID_SNOW, BID_DIRT)
    if h >= ROCK_LINE:
        return (BID_BODY, BID_BODY)
    return (BID_GRASS, BID_DIRT)


def resolve_sea(H):
    """
    海平面自适应：Y=62 是原版海平面，但如果这块地形本来就是高原/内陆，
    硬灌 62 会把整座城泡进水里，所以水域超过四成就把海平面压到 5% 分位。
    """
    vals = []
    for row in H:
        vals.extend(row)
    n = len(vals)
    if n == 0:
        return SEA_LEVEL
    below = 0
    for v in vals:
        if v < SEA_LEVEL:
            below += 1
    vals.sort()
    if vals[n // 2] < SEA_LEVEL - 10:
        return None
    if below <= n * 0.15:
        return SEA_LEVEL
    cand = max(SEA_FLOOR, vals[int(n * 0.05)] - 1)
    still = 0
    for v in vals:
        if v < cand:
            still += 1
    if still > n * 0.15:
        return None
    return cand


def parse_zones(elements):
    """landuse / natural 的生态分区：森林、农田、沙地，用来改地表与群系。"""
    zones = {"sand": [], "forest": [], "farmland": [], "residential": []}
    for e in elements:
        tags = e.get("tags", {}) or {}
        lu = tags.get("landuse")
        nat = tags.get("natural")
        geom = e.get("geometry")
        rings = []
        if e.get("type") == "way" and geom:
            ring = line_of_geometry(geom, close=True)
            if len(ring) >= 4:
                rings.append(ring)
        elif e.get("type") == "relation":
            rings.extend(relation_rings(e))
        if not rings:
            continue
        if nat in ("sand", "beach"):
            zones["sand"].extend(rings)
        elif lu == "forest" or nat == "wood":
            zones["forest"].extend(rings)
        elif lu in ("farmland", "orchard", "vineyard", "meadow"):
            zones["farmland"].extend(rings)
        elif lu == "residential":
            zones["residential"].extend(rings)
    return zones


def apply_zones(zones, proj):
    """把分区多边形栅格化成每格标签；先铺沙地再铺森林，避免沙滩被树盖掉。"""
    ZONE.clear()
    for key in ("sand", "forest", "farmland", "residential"):
        for ring in zones.get(key, []):
            pts = [proj(lon, lat) for lon, lat in ring]
            for (x, z) in polygon_fill(pts):
                if 0 <= x < MAP_W and 0 <= z < MAP_W:
                    ZONE.setdefault((x, z), key)


def build_surface(H):
    """按高度 + 生态分区给每列定材质，顺便算出每个区块的主生物群系。"""
    SURF.clear()
    BIOME.clear()
    for z in range(MAP_W):
        for x in range(MAP_W):
            h = H[z][x]
            zone = ZONE.get((x, z))
            if SEA_ON and h <= SEA_LEVEL + BEACH_BAND:
                SURF[(x, z)] = (BID_SAND, BID_SAND)
            elif zone == "sand":
                SURF[(x, z)] = (BID_SAND, BID_SAND)
            elif h >= SNOW_LINE:
                SURF[(x, z)] = (BID_SNOW, BID_DIRT)
            elif h >= ROCK_LINE:
                SURF[(x, z)] = (BID_BODY, BID_BODY)
            elif zone == "farmland":
                SURF[(x, z)] = (BID_DIRT, BID_DIRT)
            else:
                SURF[(x, z)] = (BID_GRASS, BID_DIRT)
    for cz in range(0, MAP_W, 16):
        for cx in range(0, MAP_W, 16):
            water = sand = snow = grass = forest = farm = 0
            for lz in range(16):
                for lx in range(16):
                    x = cx + lx
                    z = cz + lz
                    if x >= MAP_W or z >= MAP_W:
                        continue
                    h = H[z][x]
                    if SEA_ON and h < SEA_LEVEL:
                        water += 1
                        continue
                    top = SURF[(x, z)][0]
                    zone = ZONE.get((x, z))
                    if top == BID_SAND:
                        sand += 1
                    elif top == BID_SNOW:
                        snow += 1
                    else:
                        grass += 1
                    if zone == "forest":
                        forest += 1
                    elif zone == "farmland":
                        farm += 1
            total = water + sand + snow + grass
            if total <= 0:
                name = "minecraft:plains"
            elif water * 100 >= total * 55:
                name = "minecraft:ocean"
            elif sand * 100 >= total * 45:
                name = "minecraft:beach"
            elif snow * 100 >= total * 45:
                name = "minecraft:snowy_plains"
            elif forest * 100 >= total * 40:
                name = "minecraft:forest"
            elif farm * 100 >= total * 35:
                name = "minecraft:plains"
            elif grass * 100 >= total * 60:
                name = "minecraft:plains"
            else:
                name = "minecraft:meadow"
            BIOME[(cx >> 4, cz >> 4)] = name


def apply_edge(H):
    """
    地图边缘处理：
    - ring  ：最外圈隆成环形山，山坡上种云杉；
    - ocean ：最外圈压到海平面以下，变成环岛海；
    - taper ：只做高度收敛（老行为）。
    """
    n = MAP_SIZE
    if EDGE_STYLE == "ring":
        for z in range(MAP_W):
            for x in range(MAP_W):
                d = min(x, z, n - 1 - x, n - 1 - z)
                if d < 0 or d >= EDGE_RING_W:
                    continue
                t = 1.0 - smoothstep(d / float(EDGE_RING_W))
                H[z][x] = min(Y_MAX - 10, int(round(H[z][x] + t * EDGE_RING_H)))
    elif EDGE_STYLE == "ocean" or EDGE_OCEAN:
        for z in range(MAP_W):
            for x in range(MAP_W):
                d = min(x, z, n - 1 - x, n - 1 - z)
                if d < 0 or d >= EDGE_OCEAN_W:
                    continue
                t = 1.0 - smoothstep(d / float(EDGE_OCEAN_W))
                H[z][x] = int(round(H[z][x] * (1.0 - t) + (SEA_LEVEL - 6) * t))
    return H


def ring_trees(extras, H, rnd):
    """环形山上密集撒云杉，越靠外越密。"""
    if not TREE_ON or EDGE_STYLE != "ring":
        return 0
    n = MAP_SIZE
    placed = 0
    for z in range(3, MAP_W - 3, 2):
        for x in range(3, MAP_W - 3, 2):
            d = min(x, z, n - 1 - x, n - 1 - z)
            if d < 0 or d >= EDGE_RING_W - 2:
                continue
            if rnd.random() > 0.22:
                continue
            if not (-20 <= H[z][x] <= Y_MAX - 12):
                continue
            if (x, z) in extras:
                continue
            placed += tree_segments(extras, H, x, z, rnd, kind="spruce")
    return placed


def apply_vegetation(extras, H, occupied, rnd):
    """草方块上按概率撒矮草和小花，路面上不撒。"""
    if not TREE_ON:
        return 0
    placed = 0
    for z in range(MAP_W):
        for x in range(MAP_W):
            if (x, z) in extras or (x, z) in occupied:
                continue
            if SURF.get((x, z), (BID_GRASS, BID_DIRT))[0] != BID_GRASS:
                continue
            if SEA_ON and H[z][x] < SEA_LEVEL:
                continue
            if rnd.random() > VEG_CHANCE:
                continue
            y = H[z][x] + 1
            r = rnd.random()
            if r < 0.06:
                bid = BID_POPPY
            elif r < 0.12:
                bid = BID_DANDELION
            else:
                bid = BID_SHORT_GRASS
            add_seg(extras, (x, z), (y, y, bid))
            placed += 1
    return placed


def render_preview(H, path, extras=None, size=512):
    """
    地表俯视图：先按高度上色，再把路面、水面、屋顶叠上去，
    这样 512x512 的 PNG 一眼就能看出城市肌理。
    """
    try:
        from PIL import Image
    except ImportError:
        return None
    img = Image.new("RGB", (size, size))
    px = img.load()
    hmin = min(min(r) for r in H)
    hmax = max(max(r) for r in H)
    span = max(1, hmax - hmin)
    for py in range(size):
        z = int(py * MAP_SIZE / float(size))
        for pxx in range(size):
            x = int(pxx * MAP_SIZE / float(size))
            h = H[z][x]
            top = SURF.get((x, z), (BID_GRASS, BID_DIRT))[0]
            if SEA_ON and h < SEA_LEVEL:
                t = (h - (SEA_LEVEL - 30)) / 30.0
                t = 0.0 if t < 0 else (1.0 if t > 1 else t)
                px[pxx, py] = (int(30 + 40 * t), int(70 + 60 * t), int(140 + 60 * t))
                continue
            shade = int(120 + 110 * (h - hmin) / float(span))
            if top == BID_SAND:
                base = (200, 190, 140)
            elif top == BID_SNOW:
                base = (238, 244, 250)
            elif top == BID_BODY:
                base = (130, 130, 130)
            else:
                base = (70, 130, 74)
            px[pxx, py] = (min(255, base[0] * shade // 180),
                           min(255, base[1] * shade // 180),
                           min(255, base[2] * shade // 180))
    if extras:
        step = max(1, size // max(1, MAP_SIZE))
        for (x, z), segs in extras.items():
            if not (0 <= x < MAP_SIZE and 0 <= z < MAP_SIZE):
                continue
            h = H[z][x]
            kind = None
            for sg in segs:
                if sg[2] == BID_AIR:
                    continue
                if sg[2] == BID_WATER:
                    kind = "water"
                    break
                if sg[2] == BID_ROAD:
                    kind = "road"
                elif sg[2] == BID_WALK and kind != "road":
                    kind = "walk"
                elif sg[1] >= h + 2 and kind not in ("road", "walk"):
                    kind = "roof"
            if kind is None:
                continue
            if kind == "water":
                col = (44, 96, 168)
            elif kind == "road":
                col = (58, 58, 64)
            elif kind == "walk":
                col = (104, 104, 110)
            else:
                col = (176, 176, 190)
            py0 = int(z * size / float(MAP_SIZE))
            pxx0 = int(x * size / float(MAP_SIZE))
            for dy in range(step):
                for dx in range(step):
                    if 0 <= pxx0 + dx < size and 0 <= py0 + dy < size:
                        px[pxx0 + dx, py0 + dy] = col
    img.save(path)
    return path


# ============================================================================
# NBT 编码层
# ============================================================================
def B(v):
    return (T_BYTE, v)


def S(v):
    return (T_SHORT, v)


def I(v):
    return (T_INT, v)


def L(v):
    return (T_LONG, v)


def F(v):
    return (T_FLOAT, v)


def D(v):
    return (T_DOUBLE, v)


def Str(v):
    return (T_STR, v)


def Lst(items, t=None):
    items = list(items)
    if t is None:
        t = items[0][0] if items else T_END
    return (T_LIST, (t, [x[1] if isinstance(x, tuple) else x for x in items]))


def LArr(v):
    return (T_LARR, list(v))


def Cmp(**kw):
    return (T_CMP, dict(kw))


def wp(t, v, o):
    if t == T_BYTE:
        o += struct.pack(">b", v)
    elif t == T_SHORT:
        o += struct.pack(">h", v)
    elif t == T_INT:
        o += struct.pack(">i", v)
    elif t == T_LONG:
        o += struct.pack(">q", v)
    elif t == T_FLOAT:
        o += struct.pack(">f", v)
    elif t == T_DOUBLE:
        o += struct.pack(">d", v)
    elif t == T_STR:
        b = v.encode("utf-8")
        o += struct.pack(">H", len(b)) + b
    elif t == T_BARR:
        o += struct.pack(">i", len(v)) + bytes(v)
    elif t == T_IARR:
        o += struct.pack(">i", len(v))
        for x in v:
            o += struct.pack(">i", x)
    elif t == T_LARR:
        o += struct.pack(">i", len(v))
        for x in v:
            o += struct.pack(">q", x)
    elif t == T_LIST:
        it, items = v
        o += struct.pack(">bi", it, len(items))
        for x in items:
            wp(it, x, o)
    elif t == T_CMP:
        for k, kv in v.items():
            kt, val = kv
            nb = k.encode("utf-8")
            o.append(kt)
            o += struct.pack(">H", len(nb)) + nb
            wp(kt, val, o)
        o.append(T_END)
    return o


def enc_root(t, v):
    return bytes(wp(t, v, bytearray([t, 0, 0])))


def rp(t, f):
    if t == T_BYTE:
        return struct.unpack(">b", f.read(1))[0]
    if t == T_SHORT:
        return struct.unpack(">h", f.read(2))[0]
    if t == T_INT:
        return struct.unpack(">i", f.read(4))[0]
    if t == T_LONG:
        return struct.unpack(">q", f.read(8))[0]
    if t == T_FLOAT:
        return struct.unpack(">f", f.read(4))[0]
    if t == T_DOUBLE:
        return struct.unpack(">d", f.read(8))[0]
    if t == T_STR:
        return f.read(struct.unpack(">H", f.read(2))[0]).decode("utf-8")
    if t == T_BARR:
        n = struct.unpack(">i", f.read(4))[0]
        return f.read(n)
    if t == T_IARR:
        n = struct.unpack(">i", f.read(4))[0]
        return [struct.unpack(">i", f.read(4))[0] for _ in range(n)]
    if t == T_LARR:
        n = struct.unpack(">i", f.read(4))[0]
        return [struct.unpack(">q", f.read(8))[0] for _ in range(n)]
    if t == T_LIST:
        it = struct.unpack(">b", f.read(1))[0]
        n = struct.unpack(">i", f.read(4))[0]
        return (it, [rp(it, f) for _ in range(n)])
    if t == T_CMP:
        d = {}
        while True:
            kt = f.read(1)[0]
            if kt == T_END:
                return d
            k = f.read(struct.unpack(">H", f.read(2))[0]).decode("utf-8")
            d[k] = (kt, rp(kt, f))
    raise ValueError("未知的 NBT 标签类型：%d" % t)


def dec_root(b, gunzip=True):
    f = BytesIO(gzip.decompress(b) if gunzip else b)
    root = f.read(1)[0]
    f.read(struct.unpack(">H", f.read(2))[0])
    return rp(root, f)


# ============================================================================
# 位打包（1.16+ 的 compact 布局：long 数组按位紧排，不跨 long）
# ============================================================================
def bits_for(n):
    b = 4
    while (1 << b) < n:
        b += 1
    return b


def pack(vals, bits):
    per = 64 // bits
    out = []
    for i in range(0, len(vals), per):
        acc = 0
        for j, x in enumerate(vals[i:i + per]):
            acc |= (x & ((1 << bits) - 1)) << (bits * j)
        out.append(acc - (1 << 64) if acc >> 63 else acc)
    return out


def unpack(longs, bits, n):
    per = 64 // bits
    mask = (1 << bits) - 1
    out = []
    for lo in longs:
        u = lo + (1 << 64) if lo < 0 else lo
        for j in range(per):
            out.append((u >> (bits * j)) & mask)
    return out[:n]


def smoothstep(t):
    t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
    return t * t * (3.0 - 2.0 * t)


_SNAPSHOT_NAMES = ("MAP_SIZE", "MAP_W", "FIT_EXISTING", "FIT_RADIUS", "EDGE_MODE",
                   "TAPER", "BLEND_TARGET_Y", "PLATFORM", "WINDOW_ON", "WINDOW_SPACING",
                   "WINDOW_HEIGHT", "MIN_WALL_FOR_WINDOW", "ROOF_ON", "SEED", "WORLD",
                   "ROAD_ON", "WATER_ON", "TREE_ON", "PARKS_ON", "WATER_DEPTH",
                   "ROOF_STYLE", "ROOF_RISE_MAX", "ROOF_FLIP", "FLOOR_ON",
                   "FLOOR_STEP", "FLOOR_MIN_HEIGHT", "DEM_Y_MIN", "DEM_Y_MAX",
                   "ROAD_WIDTH_MAIN", "ROAD_WIDTH_WALK", "RIVER_WIDTH", "GABLE_TYPES",
                   "ROOF_GABLE_MAX_HEIGHT", "DECOR_ON", "TALL_ROOF_HEIGHT",
                   "SEA_LEVEL", "BEACH_BAND", "VEG_CHANCE", "EDGE_STYLE",
                   "EDGE_RING_W", "EDGE_RING_H", "EDGE_OCEAN", "EDGE_OCEAN_W")


def _emit(cb, msg):
    """统一出口：回调为空或不可调用时安静丢弃，绝不让内核崩掉。"""
    if cb is None:
        return
    try:
        cb(str(msg))
    except Exception:
        pass


def _snapshot():
    return {n: globals()[n] for n in _SNAPSHOT_NAMES}


def _restore(snap):
    for k, v in snap.items():
        globals()[k] = v


T_END, T_BYTE, T_SHORT, T_INT, T_LONG, T_FLOAT, T_DOUBLE, T_BARR, T_STR, T_LIST, T_CMP, T_IARR, T_LARR = range(13)
_LOCK = threading.Lock()
SEC_MIN = -4
SEC_MAX = 19
Y_MAX = (SEC_MAX + 1) * 16 - 1
MAP_W = ((MAP_SIZE + 15) // 16) * 16
DEM_Y_MIN = -20
DEM_Y_MAX = 100
WINDOW_ON = True
WINDOW_SPACING = 3
WINDOW_HEIGHT = 2
MIN_WALL_FOR_WINDOW = 6
ROOF_ON = True

ROAD_MAIN_BLOCK = "minecraft:gray_concrete"
ROAD_WALK_BLOCK = "minecraft:smooth_stone"
WATER_BLOCK = "minecraft:water"
LOG_BLOCK = "minecraft:oak_log"
LEAF_BLOCK = "minecraft:oak_leaves"
STAIR_BLOCK = "minecraft:dark_oak_stairs"
LAMP_BLOCK = "minecraft:sea_lantern"
STAIR_STONE_BLOCK = "minecraft:stone_brick_stairs"

SAND_BLOCK = "minecraft:sand"
SNOW_BLOCK = "minecraft:snow_block"
SHORT_GRASS = "minecraft:short_grass"
POPPY = "minecraft:poppy"
DANDELION = "minecraft:dandelion"
SPRUCE_LOG = "minecraft:spruce_log"
SPRUCE_LEAF = "minecraft:spruce_leaves"
BIRCH_LOG = "minecraft:birch_log"
BIRCH_LEAF = "minecraft:birch_leaves"
WALL_SANDSTONE = "minecraft:smooth_sandstone"
WALL_QUARTZ = "minecraft:quartz_block"
WALL_IRON = "minecraft:iron_block"
WALL_TERRA = "minecraft:white_terracotta"
ROOF_DEEPSLATE = "minecraft:deepslate_tiles"
FLOOR_ANDESITE = "minecraft:polished_andesite"
FLOOR_SPRUCE = "minecraft:spruce_planks"
GLASS_BLUE = "minecraft:light_blue_stained_glass"
PANEL_RED = "minecraft:red_stained_glass_pane"
PANEL_GREEN = "minecraft:green_stained_glass_pane"
CHEST_BLOCK = "minecraft:chest"
BOOKSHELF_BLOCK = "minecraft:bookshelf"
BARREL_BLOCK = "minecraft:barrel"
CRAFT_BLOCK = "minecraft:crafting_table"
POT_BLOCK = "minecraft:flower_pot"
OAK_SLAB_BLOCK = "minecraft:oak_slab"
OAK_STAIR_BLOCK = "minecraft:oak_stairs"
DOOR_BLOCK = "minecraft:oak_door"
LANTERN_BLOCK = "minecraft:lantern"
COBBLE_WALL_BLOCK = "minecraft:cobblestone_wall"
BEACON_BLOCK = "minecraft:beacon"
LAMP_RED_BLOCK = "minecraft:redstone_lamp"
BARS_BLOCK = "minecraft:iron_bars"
BLACK_CONCRETE_BLOCK = "minecraft:black_concrete"
BED_BLOCK = "minecraft:red_bed"
GOLD_BLOCK = "minecraft:gold_block"
RAIL_BLOCK = "minecraft:rail"

# 前 27 项（0~26）是历史 id，绝对不能改顺序：存档、自检、旧缓存都依赖它们
BLOCKS = ["minecraft:air", FLOOR_BLOCK, BODY_BLOCK, SUBSURFACE_BLOCK, SURFACE_BLOCK,
          WALL_STONE_BRICK, WALL_BRICK, GLASS, WALL_WHITE, ROOF_WOOD,
          ROOF_SLAB, WALL_GRAY,
          ROAD_MAIN_BLOCK, ROAD_WALK_BLOCK, WATER_BLOCK, LOG_BLOCK, LEAF_BLOCK,
          STAIR_BLOCK, LAMP_BLOCK, STAIR_BLOCK, STAIR_BLOCK, STAIR_BLOCK, STAIR_BLOCK,
          STAIR_STONE_BLOCK, STAIR_STONE_BLOCK, STAIR_STONE_BLOCK, STAIR_STONE_BLOCK]
BID_AIR, BID_FLOOR, BID_BODY, BID_DIRT, BID_GRASS = 0, 1, 2, 3, 4
BID_STONE_BRICK, BID_BRICK, BID_GLASS, BID_WHITE, BID_WOOD, BID_SLAB, BID_GRAY = 5, 6, 7, 8, 9, 10, 11
BID_ROAD, BID_WALK, BID_WATER, BID_LOG, BID_LEAF, BID_STAIR, BID_LAMP = 12, 13, 14, 15, 16, 17, 18
BID_STAIR_N, BID_STAIR_E, BID_STAIR_S, BID_STAIR_W = 19, 20, 21, 22
BID_SSTAIR_N, BID_SSTAIR_E, BID_SSTAIR_S, BID_SSTAIR_W = 23, 24, 25, 26

# 只有需要 Block State 的方块才登记属性；没有登记的就是纯 Name
PALETTE_PROPS = {
    BID_LOG: {"axis": "y"},
    BID_LEAF: {"persistent": "true"},
    BID_STAIR_N: {"facing": "north", "half": "bottom", "shape": "straight"},
    BID_STAIR_E: {"facing": "east", "half": "bottom", "shape": "straight"},
    BID_STAIR_S: {"facing": "south", "half": "bottom", "shape": "straight"},
    BID_STAIR_W: {"facing": "west", "half": "bottom", "shape": "straight"},
    BID_SSTAIR_N: {"facing": "north", "half": "bottom", "shape": "straight"},
    BID_SSTAIR_E: {"facing": "east", "half": "bottom", "shape": "straight"},
    BID_SSTAIR_S: {"facing": "south", "half": "bottom", "shape": "straight"},
    BID_SSTAIR_W: {"facing": "west", "half": "bottom", "shape": "straight"},
}


def _add_block(name, props=None):
    """往方块表追加一项并返回 id；props 不为空时顺带登记 Block State。"""
    bid = len(BLOCKS)
    BLOCKS.append(name)
    if props:
        PALETTE_PROPS[bid] = props
    return bid


# ---- 地形 / 植被（27~35）----
BID_SAND = _add_block(SAND_BLOCK)
BID_SNOW = _add_block(SNOW_BLOCK)
BID_SHORT_GRASS = _add_block(SHORT_GRASS)
BID_POPPY = _add_block(POPPY)
BID_DANDELION = _add_block(DANDELION)
BID_SPRUCE_LOG = _add_block(SPRUCE_LOG, {"axis": "y"})
BID_SPRUCE_LEAF = _add_block(SPRUCE_LEAF, {"persistent": "true"})
BID_BIRCH_LOG = _add_block(BIRCH_LOG, {"axis": "y"})
BID_BIRCH_LEAF = _add_block(BIRCH_LEAF, {"persistent": "true"})

# ---- 建筑材质（36~46）----
BID_WALL_SANDSTONE = _add_block(WALL_SANDSTONE)
BID_WALL_QUARTZ = _add_block(WALL_QUARTZ)
BID_WALL_IRON = _add_block(WALL_IRON)
BID_WALL_TERRA = _add_block(WALL_TERRA)
BID_ROOF_DEEPSLATE = _add_block(ROOF_DEEPSLATE)
BID_FLOOR_ANDESITE = _add_block(FLOOR_ANDESITE)
BID_FLOOR_SPRUCE = _add_block(FLOOR_SPRUCE)
BID_GLASS_BLUE = _add_block(GLASS_BLUE)
BID_PANEL_RED = _add_block(PANEL_RED)
BID_PANEL_GREEN = _add_block(PANEL_GREEN)

# ---- 家具与装饰（47~53）----
BID_CHEST = _add_block(CHEST_BLOCK, {"facing": "north", "type": "single"})
BID_BOOKSHELF = _add_block(BOOKSHELF_BLOCK)
BID_BARREL = _add_block(BARREL_BLOCK, {"facing": "up", "open": "false"})
BID_CRAFT = _add_block(CRAFT_BLOCK)
BID_POT = _add_block(POT_BLOCK)
BID_OAK_SLAB = _add_block(OAK_SLAB_BLOCK, {"type": "bottom", "waterlogged": "false"})
BID_OAK_STAIR_FIRST = _add_block(OAK_STAIR_BLOCK,
                                 {"facing": "north", "half": "bottom", "shape": "straight"})

# ---- 门：4 朝向 × 上下半（54~61）----
BID_DOOR = {}
for _f in ("north", "east", "south", "west"):
    for _part in ("lower", "upper"):
        BID_DOOR[(_f, _part)] = _add_block(DOOR_BLOCK, {
            "facing": _f, "half": _part, "hinge": "left",
            "open": "false", "powered": "false"})

# ---- 窗檐：上半楼梯，4 朝向（62~65）----
BID_EAVE = {}
for _f in ("north", "east", "south", "west"):
    BID_EAVE[_f] = _add_block(STAIR_BLOCK, {
        "facing": _f, "half": "top", "shape": "straight"})

# ---- 室内橡木楼梯：4 朝向（66~69）----
BID_OAK_STAIR = {}
for _f in ("north", "east", "south", "west"):
    BID_OAK_STAIR[_f] = _add_block(OAK_STAIR_BLOCK, {
        "facing": _f, "half": "bottom", "shape": "straight"})

# ---- 床：脚/头两段（70~71）----
BID_BED = {}
for _p in ("foot", "head"):
    BID_BED[_p] = _add_block(BED_BLOCK, {"facing": "north", "part": _p,
                                         "occupied": "false"})

# ---- 街具与杂项（72~80）----
BID_LANTERN = _add_block(LANTERN_BLOCK, {"hanging": "true"})
BID_COBBLE_WALL = _add_block(COBBLE_WALL_BLOCK,
                             {"up": "true", "north": "low", "east": "low",
                              "south": "low", "west": "low"})
BID_BEACON = _add_block(BEACON_BLOCK)
BID_LAMP_RED = _add_block(LAMP_RED_BLOCK, {"lit": "true"})
BID_BARS = _add_block(BARS_BLOCK)
BID_BLACK = _add_block(BLACK_CONCRETE_BLOCK)
BID_GOLD = _add_block(GOLD_BLOCK)
BID_RAIL = _add_block(RAIL_BLOCK, {"shape": "north_south"})

# ---- 桥梁专用（石砖系列，81 起）----
BID_COBBLE = _add_block("minecraft:cobblestone")
BID_BRICK_SLAB = _add_block("minecraft:stone_brick_slab",
                            {"type": "bottom", "waterlogged": "false"})
BID_BRICK_WALL = _add_block("minecraft:stone_brick_wall",
                            {"up": "true", "north": "low", "east": "low",
                             "south": "low", "west": "low"})
BID_BRICK_TOP = {}
for _bf in ("north", "east", "south", "west"):
    BID_BRICK_TOP[_bf] = _add_block("minecraft:stone_brick_stairs", {
        "facing": _bf, "half": "top", "shape": "straight"})

# ---- 告示牌：立式木牌，四种朝向（跟着门走）----
BID_SIGN = {}
for _sf, _srot in (("south", "0"), ("west", "4"), ("north", "8"), ("east", "12")):
    BID_SIGN[_sf] = _add_block("minecraft:oak_sign",
                               {"rotation": _srot, "waterlogged": "false"})

def pal_entry(bid):
    """把方块 id 变成 block_states 调色板里的一项，带 Properties 才算完整。"""
    e = Cmp(Name=Str(BLOCKS[bid]))
    pr = PALETTE_PROPS.get(bid)
    if pr:
        e[1]["Properties"] = (T_CMP, {k: Str(v) for k, v in sorted(pr.items())})
    return e


# 名字 -> id 的反查表，材质映射用名字写，落到方块表时再换算
NAME2BID = {name: i for i, name in enumerate(BLOCKS)}

DIR_VEC = {"north": (0, -1), "south": (0, 1), "east": (1, 0), "west": (-1, 0)}
DIR_FLIP = {"north": "south", "south": "north", "east": "west", "west": "east"}


def resize(im, size):
    from PIL import Image
    if hasattr(Image, "Resampling"):
        return im.resize(size, Image.Resampling.LANCZOS)
    return im.resize(size, Image.LANCZOS)


def demo_grid(n, seed=None):
    """没有高程数据时的兜底地形：低频噪声 + 平滑，缓坡起伏，绝不平到没层次。"""
    from PIL import Image, ImageFilter
    rnd = random.Random(SEED if seed is None else seed)
    g = 8
    small = Image.new("L", (g, g))
    small.putdata([int(rnd.random() * 255) for _ in range(g * g)])
    im = resize(small, (n, n)).filter(ImageFilter.GaussianBlur(n / 24.0))
    px = im.load()
    vals = [px[x, z] for z in range(n) for x in range(n)]
    lo, hi = min(vals), max(vals)
    span = max(1, hi - lo)
    for z in range(n):
        for x in range(n):
            px[x, z] = int(20 + (px[x, z] - lo) / span * 215)
    return [[px[x, z] for x in range(n)] for z in range(n)]


def make_demo_heightmap(path, n, emit=None):
    from PIL import Image
    grid = demo_grid(n)
    im = Image.new("L", (n, n))
    px = im.load()
    for z in range(n):
        for x in range(n):
            px[x, z] = grid[z][x]
    im.save(path)
    _emit(emit, "[i] 没有找到高度图，已自动生成一张 %dx%d 的演示图：%s" % (n, n, path))
    return path


def load_gray(path, n):
    """读图片当灰度图；文件损坏、格式不支持一律抛异常，交给上层降级。"""
    from PIL import Image
    im = Image.open(path)
    im.load()
    im = im.convert("L")
    if im.size != (n, n):
        im = resize(im, (n, n))
    px = im.load()
    return [[px[x, z] for x in range(n)] for z in range(n)]


def read_dem(path, n):
    """
    高程入口。GeoTIFF 走 rasterio 取真实海拔，其余当灰度图。
    返回 (grid, is_dem)；读不动就返回 (None, False)，由 generate_world 降级到演示地形。
    """
    ext = os.path.splitext(str(path))[1].lower()
    if ext in (".tif", ".tiff", ".gtiff"):
        try:
            import numpy as np
            import rasterio
            from rasterio.enums import Resampling
            with rasterio.open(path) as ds:
                arr = ds.read(1, out_shape=(n, n), resampling=Resampling.bilinear)
                nd = ds.nodata
            arr = np.asarray(arr, dtype="float64")
            if nd is not None:
                arr[arr == nd] = 0.0
            arr[~np.isfinite(arr)] = 0.0
            grid = [[float(arr[z][x]) for x in range(n)] for z in range(n)]
            return grid, True
        except Exception as exc:
            _emit(None, "[!] GeoTIFF 读取失败（%s），回退到灰度图" % exc)
    try:
        return load_gray(path, n), False
    except Exception as exc:
        _emit(None, "[!] 高程图无法解析（%s），将回退到默认地形" % exc)
        return None, False


def build_heights(gray, existing, dem=False):
    """
    高程映射成 Y，并做三件保底：
    1. FIT_EXISTING 时按距离权重跟旧地形融合；
    2. 灰度模式用 taper 把边缘收敛到 BLEND_TARGET_Y，避免一刀切的地形墙；
    3. DEM 模式按真实海拔线性映射到 DEM_Y_MIN ~ DEM_Y_MAX。
    最后统一夹到 [MIN_SURFACE, Y_MAX-8]。
    """
    H = [[MIN_SURFACE] * MAP_W for _ in range(MAP_W)]
    lo = hi = 0.0
    if dem:
        lo = min(min(r) for r in gray)
        hi = max(max(r) for r in gray)
        if hi - lo < 1.0:
            hi = lo + 1.0
    for z in range(MAP_W):
        for x in range(MAP_W):
            gx = x if x < MAP_SIZE else MAP_SIZE - 1
            gz = z if z < MAP_SIZE else MAP_SIZE - 1
            g = gray[gz][gx]
            if dem:
                img_h = DEM_Y_MIN + int(round(
                    (g - lo) / (hi - lo) * (DEM_Y_MAX - DEM_Y_MIN)))
            else:
                img_h = MAP_Y_MIN + int(round(g / 255.0 * (MAP_Y_MAX - MAP_Y_MIN)))
            img_h = max(MIN_SURFACE, min(img_h, Y_MAX - 8))
            d = min(gx, gz, MAP_SIZE - 1 - gx, MAP_SIZE - 1 - gz)
            used_existing = False
            if FIT_EXISTING and existing:
                eh = existing.get((x >> 4, z >> 4))
                if eh:
                    w = smoothstep(d / float(max(1, FIT_RADIUS)))
                    img_h = int(round(w * img_h + (1.0 - w) * eh[(z & 15) * 16 + (x & 15)]))
                    used_existing = True
            if not used_existing and not dem and EDGE_MODE == "taper":
                w = smoothstep(d / float(max(1, TAPER)))
                img_h = int(round(w * img_h + (1.0 - w) * BLEND_TARGET_Y))
            H[z][x] = max(MIN_SURFACE, min(img_h, Y_MAX - 8))
    return H


def block_at(y, h):
    if y == BASE_Y:
        return FLOOR_BLOCK
    if y == h:
        return SURFACE_BLOCK
    if y >= h - 2:
        return SUBSURFACE_BLOCK
    return BODY_BLOCK


def terrain_block(x, z, y, h):
    """校验用：这一列在 y 高度应该是什么方块（含海面灌水与地表材质）。"""
    sea = SEA_LEVEL if SEA_ON else MIN_SURFACE
    if y == BASE_Y:
        return FLOOR_BLOCK
    top_bid, sub_bid = surf_pair(x, z, h)
    if SEA_ON and h < sea and h < y <= sea:
        return WATER_BLOCK
    if y > h:
        return "minecraft:air"
    if y == h:
        return BLOCKS[top_bid]
    if y >= h - 2:
        return BLOCKS[sub_bid]
    return BODY_BLOCK


# ============================================================================
# OSM / Overpass
# ============================================================================
MER_R = 6378137.0


def mercator(lon, lat):
    lat = max(-85.0, min(85.0, lat))
    x = MER_R * math.radians(lon)
    s = math.sin(math.radians(lat))
    y = MER_R * 0.5 * math.log((1.0 + s) / (1.0 - s))
    return x, y


class Projector:
    """
    Web Mercator 投影器：把经纬度映射到 [0, size] 的方块平面。
    关键点：Mercator 在纬度 phi 处横向拉伸了 1/cos(phi)，所以
    blocks_per_meter = scale / cos(phi0)，phi0 取 bbox 的中心纬度。
    """

    def __init__(self, bbox, size):
        lat_min, lon_min, lat_max, lon_max = bbox
        self.bbox = bbox
        mx0, my0 = mercator(lon_min, lat_max)
        mx1, my1 = mercator(lon_max, lat_min)
        w = max(1e-9, mx1 - mx0)
        h = max(1e-9, my0 - my1)
        self.scale = size / max(w, h)
        self.ox = (size - w * self.scale) / 2.0
        self.oz = (size - h * self.scale) / 2.0
        self.mx0, self.my0 = mx0, my0
        lat0 = math.radians((lat_min + lat_max) / 2.0)
        self.blocks_per_meter = self.scale / max(1e-6, math.cos(lat0))

    def __call__(self, lon, lat):
        mx, my = mercator(lon, lat)
        return (self.ox + (mx - self.mx0) * self.scale,
                self.oz + (self.my0 - my) * self.scale)


def overpass_query(bbox, timeout):
    b = "%.7f,%.7f,%.7f,%.7f" % (bbox[0], bbox[1], bbox[2], bbox[3])
    return ('[out:json][timeout:%d];('
            'way["building"](%s);relation["building"](%s);'
            'way["highway"](%s);relation["highway"](%s);'
            'way["waterway"](%s);'
            'way["natural"="water"](%s);relation["natural"="water"](%s);'
            'way["leisure"="park"](%s);relation["leisure"="park"](%s);'
            'way["landuse"](%s);relation["landuse"](%s);'
            'way["natural"~"^(sand|beach|wood)$"](%s);relation["natural"~"^(sand|beach|wood)$"](%s);'
            'way["railway"="subway"](%s);'
            'node["railway"="station"]["subway"="yes"](%s);'
            'node["amenity"~"^(atm|bus_station|bench|toilets|drinking_water)$"](%s);'
            'node["shop"="convenience"](%s);'
            ');out geom;' % (timeout, b, b, b, b, b, b, b, b, b, b, b,
                             b, b, b, b, b, b))


def http_get_json(url, payload, timeout):
    if requests is not None:
        r = requests.post(url, data={"data": payload}, timeout=timeout,
                          headers={"User-Agent": "mc-mapgen/1.0",
                                   "Accept": "application/json"})
        r.raise_for_status()
        return r.json()
    import urllib.parse
    import urllib.request
    req = urllib.request.Request(
        url, data=urllib.parse.urlencode({"data": payload}).encode("utf-8"),
        headers={"User-Agent": "mc-mapgen/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def bbox_key(bbox):
    return "%.7f,%.7f,%.7f,%.7f" % (bbox[0], bbox[1], bbox[2], bbox[3])


def cache_path_for(bbox, cache_dir):
    """缓存文件名带 bbox 的 CRC32，避免换个城市仍读到上一座城市的建筑。"""
    crc = zlib.crc32(bbox_key(bbox).encode("utf-8")) & 0xFFFFFFFF
    return os.path.join(cache_dir, "osm_v2_%08x.json" % crc)


def read_cache(path, bbox, emit):
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        _emit(emit, "[!] 缓存读取失败（%s），改为联网拉取" % type(e).__name__)
        return None
    stored = data.get("_bbox")
    if isinstance(stored, list) and len(stored) == 4:
        same = all(abs(float(stored[i]) - float(bbox[i])) < 1e-6 for i in range(4))
        if not same:
            _emit(emit, "[i] 缓存属于另一个 bbox，忽略它并重新拉取")
            return None
    els = data.get("elements")
    if els is None:
        return None
    _emit(emit, "[i] 命中缓存：%d 个元素（%s）" % (len(els), os.path.basename(path)))
    return els


class OverpassError(Exception):
    """Overpass 全镜像失败时抛这个，上层负责降级成纯地形。"""


def fetch_osm(bbox, emit=None, use_cache=True, cache_dir=".", osm_file=""):
    """
    取 OSM 原始 elements。优先级：本地文件 > 缓存 > Overpass 多镜像。
    镜像之间走指数退避（2s / 4s / 8s）；全部失败抛 OverpassError，
    由 generate_world 接住降级成纯地形，绝不把异常甩给前端。
    """
    if osm_file:
        if not os.path.exists(osm_file):
            raise RuntimeError("指定的 OSM 文件不存在：%s" % osm_file)
        with open(osm_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        els = data.get("elements", []) if isinstance(data, dict) else data
        _emit(emit, "[i] 从本地文件读取 OSM 数据：%s（%d 个元素）" % (osm_file, len(els)))
        return els

    path = cache_path_for(bbox, cache_dir)
    if use_cache:
        els = read_cache(path, bbox, emit)
        if els is not None:
            return els

    try:
        os.makedirs(cache_dir, exist_ok=True)
    except Exception:
        pass
    proxy = (os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")
             or os.environ.get("https_proxy") or os.environ.get("http_proxy"))
    if proxy:
        _emit(emit, "[i] 检测到系统代理，Overpass 请求将走代理：%s" % proxy)
    q = overpass_query(bbox, OSM_TIMEOUT)
    delay = 2
    last_err = None
    for i, url in enumerate(OVERPASS_URLS):
        host = url.split("//")[-1].split("/")[0]
        if i and delay:
            _emit(emit, "[i] 等待 %ds 后重试下一个镜像（指数退避）" % delay)
            time.sleep(delay)
            delay = min(16, delay * 2)
        try:
            _emit(emit, "[>] 正在请求 Overpass：%s" % host)
            t0 = time.time()
            data = http_get_json(url, q, OSM_TIMEOUT)
            els = data.get("elements", [])
            _emit(emit, "[+] Overpass 成功：%s（%d 个元素，%.1fs）" % (
                host, len(els), time.time() - t0))
            if els:
                try:
                    payload = {"_bbox": list(bbox), "_key": bbox_key(bbox),
                               "_time": int(time.time()), "elements": els}
                    with open(path, "w", encoding="utf-8") as f:
                        json.dump(payload, f)
                except Exception as e:
                    _emit(emit, "[!] 缓存写入失败：%s" % type(e).__name__)
            return els
        except Exception as e:
            last_err = e
            _emit(emit, "[!] %s 失败：%s %s" % (host, type(e).__name__, str(e)[:70]))
    raise OverpassError("所有 Overpass 备用 API 均无法连接，请检查网络或稍后再试"
                        + ("（最后一次：%s）" % type(last_err).__name__ if last_err else ""))


def ring_of_geometry(geom):
    pts = []
    for p in geom:
        if p is None:
            continue
        pts.append((float(p["lon"]), float(p["lat"])))
    if len(pts) > 1 and pts[0] == pts[-1]:
        pts.pop()
    return pts


SPIRE_TYPES = ("church", "cathedral", "chapel", "basilica", "tower", "minaret",
               "bell_tower", "campanile", "abbey", "monastery", "temple")
SCHOOL_TYPES = ("school", "university", "college", "hospital", "clinic", "kindergarten",
                "library", "museum")
INDUSTRY_TYPES = ("industrial", "warehouse", "factory", "garage", "garages",
                  "hangar", "depot", "storage_tank")
OFFICE_TYPES = ("commercial", "office", "retail", "supermarket", "kiosk", "shop",
                "hotel", "mall", "department_store")
FOOD_TYPES = ("restaurant", "cafe", "bar", "pub", "fast_food", "food_court",
              "ice_cream", "biergarten")


def _pick(options, seed_text):
    """同一栋楼每次生成都用同一套材质：按标签算 crc32 取模，不依赖 hash() 的随机盐。"""
    if not options:
        return BID_BRICK
    k = zlib.crc32(seed_text.encode("utf-8")) % len(options)
    return options[k]


def material_for(tags):
    """
    按 OSM 标签返回一整套材质：
        {"wall", "roof", "floor", "window", "roof_style", "tall_glass", "kind"}
    参数既可以是标签字典，也可以只传一个 building 字符串（老代码兼容）。
    """
    if isinstance(tags, str):
        tags = {"building": tags}
    b = str(tags.get("building") or "").lower()
    amen = str(tags.get("amenity") or "").lower()
    shop = str(tags.get("shop") or "").lower()
    hist = str(tags.get("historic") or "").lower()
    tourism = str(tags.get("tourism") or "").lower()
    key = "|".join((b, amen, shop, hist, tourism))

    kind = "house"
    wall = _pick([BID_BRICK, BID_WALL_TERRA, BID_WHITE], key)
    roof = BID_WOOD
    floor = BID_FLOOR_SPRUCE
    window = BID_GLASS
    style = "gable"
    tall = False

    if b in SPIRE_TYPES or hist in ("church", "monastery", "castle"):
        kind = "church"
        wall = BID_STONE_BRICK
        roof = BID_ROOF_DEEPSLATE
        floor = BID_FLOOR_ANDESITE
        window = BID_PANEL_RED
        style = "spire"
    elif b in OFFICE_TYPES or amen in ("office", "bank", "townhall") or shop:
        kind = "shop" if shop else "office"
        wall = _pick([BID_WHITE, BID_GRAY], key)
        roof = BID_SLAB
        floor = BID_WALK
        window = BID_GLASS_BLUE
        style = "flat"
        tall = True
    elif b in SCHOOL_TYPES or amen in ("school", "university", "hospital", "library"):
        kind = "school"
        wall = _pick([BID_WALL_SANDSTONE, BID_WALL_QUARTZ], key)
        roof = BID_SLAB
        floor = BID_WALK
        window = BID_GLASS
        style = "flat"
    elif b in INDUSTRY_TYPES or amen in ("warehouse", "factory"):
        kind = "industrial"
        wall = _pick([BID_WALL_IRON, BID_GRAY], key)
        roof = BID_SLAB
        floor = BID_WALK
        window = BID_GLASS
        style = "flat"
    elif amen in FOOD_TYPES or shop in ("bakery", "butcher", "convenience", "cafe"):
        kind = "restaurant"
        wall = _pick([BID_BRICK, BID_WALL_TERRA], key)
        roof = BID_WOOD
        floor = BID_FLOOR_SPRUCE
        window = BID_GLASS
        style = "gable"

    return {"wall": wall, "roof": roof, "floor": floor, "window": window,
            "roof_style": style, "tall_glass": tall, "kind": kind,
            "spire": b in SPIRE_TYPES or amen in ("place_of_worship",) or hist in ("church",)}


def parse_buildings(elements):
    """way / relation 的 building 多边形全部解析成可生成条目。"""
    out = []
    for e in elements:
        tags = e.get("tags", {}) or {}
        if "building" not in tags and "amenity" not in tags:
            continue
        lv = tags.get("building:levels")
        try:
            levels = float(lv) if lv not in (None, "") else DEFAULT_BUILDING_LEVELS
        except (TypeError, ValueError):
            levels = DEFAULT_BUILDING_LEVELS
        hgt = int(round(levels * LEVEL_HEIGHT))
        if hgt < LEVEL_HEIGHT:
            hgt = LEVEL_HEIGHT
        if hgt > MAX_BUILDING_HEIGHT:
            hgt = MAX_BUILDING_HEIGHT
        btype = str(tags.get("building", "") or tags.get("amenity", "")).lower()
        mat = material_for(tags)

        rings = []
        if e.get("type") == "way" and e.get("geometry"):
            r = ring_of_geometry(e["geometry"])
            if len(r) >= 3:
                rings.append(r)
        elif e.get("type") == "relation":
            for m in e.get("members", []) or []:
                if m.get("type") != "way" or m.get("role") not in (None, "", "outer"):
                    continue
                g = m.get("geometry")
                if not g:
                    continue
                r = ring_of_geometry(g)
                if len(r) >= 3:
                    rings.append(r)

        name = tags.get("name") or ""
        for r in rings:
            out.append({"ring": r, "h": hgt, "type": btype, "mat": mat,
                        "name": name, "tags": tags})
    return out


# ============================================================================
# 道路 / 水系 / 公园解析
# ============================================================================
MAJOR_HIGHWAYS = ("motorway", "trunk", "primary", "secondary", "tertiary",
                  "unclassified", "residential", "living_street", "service",
                  "motorway_link", "trunk_link", "primary_link",
                  "secondary_link", "tertiary_link")
WALK_HIGHWAYS = ("footway", "path", "pedestrian", "steps", "cycleway",
                 "bridleway", "track", "corridor", "platform")
BIG_WATERWAYS = ("river", "canal")


def line_of_geometry(geom, close=False):
    """把 out geom 的节点列表转成 [(lon, lat)]；闭合图形补回首点。"""
    pts = []
    for p in geom:
        if p is None:
            continue
        pts.append((float(p["lon"]), float(p["lat"])))
    if close and len(pts) >= 3 and pts[0] != pts[-1]:
        pts.append(pts[0])
    return pts


def relation_rings(e):
    """取 multipolygon 的外环，role 为 inner 的跳过。"""
    rings = []
    for m in e.get("members", []) or []:
        if m.get("type") != "way" or m.get("role") not in (None, "", "outer"):
            continue
        g = m.get("geometry")
        if not g:
            continue
        r = line_of_geometry(g, close=True)
        if len(r) >= 4:
            rings.append(r)
    return rings


def parse_roads(elements):
    """道路：way[highway] 解析成折线，按类型分主干道和人行道。"""
    roads = []
    for e in elements:
        tags = e.get("tags", {}) or {}
        hw = tags.get("highway")
        if not hw:
            continue
        geom = e.get("geometry")
        if not geom:
            continue
        pts = line_of_geometry(geom)
        if len(pts) < 2:
            continue
        if hw in WALK_HIGHWAYS:
            kind, bid, width = "walk", BID_WALK, ROAD_WIDTH_WALK
        elif hw in MAJOR_HIGHWAYS:
            kind, bid, width = "main", BID_ROAD, ROAD_WIDTH_MAIN
        else:
            continue
        roads.append({"line": pts, "kind": kind, "bid": bid, "width": width})
    return roads


def parse_water(elements):
    """水系：waterway 折线当河道，natural=water 多边形当湖。"""
    rivers = []
    lakes = []
    falls = []
    for e in elements:
        tags = e.get("tags", {}) or {}
        geom = e.get("geometry")
        etype = e.get("type")
        ww = tags.get("waterway")
        natural = tags.get("natural")
        if ww and etype == "way" and geom:
            pts = line_of_geometry(geom)
            if len(pts) < 2:
                continue
            if ww == "riverbank":
                ring = line_of_geometry(geom, close=True)
                if len(ring) >= 4:
                    lakes.append(ring)
                continue
            if ww in ("waterfall", "rapids", "dam"):
                falls.append({"line": pts})
                continue
            width = RIVER_WIDTH + 1 if ww in BIG_WATERWAYS else RIVER_WIDTH
            rivers.append({"line": pts, "width": width})
            continue
        if natural == "water":
            if etype == "way" and geom:
                ring = line_of_geometry(geom, close=True)
                if len(ring) >= 4:
                    lakes.append(ring)
            elif etype == "relation":
                lakes.extend(relation_rings(e))
    return {"rivers": rivers, "lakes": lakes, "falls": falls}


def parse_parks(elements):
    """公园：leisure=park 的多边形，用来撒树。"""
    parks = []
    for e in elements:
        tags = e.get("tags", {}) or {}
        if tags.get("leisure") != "park":
            continue
        geom = e.get("geometry")
        if e.get("type") == "way" and geom:
            ring = line_of_geometry(geom, close=True)
            if len(ring) >= 4:
                parks.append(ring)
        elif e.get("type") == "relation":
            parks.extend(relation_rings(e))
    return parks


def line_cells(pts, step=0.5):
    """沿着折线采样成方块序列，相邻去重。"""
    cells = []
    for i in range(len(pts) - 1):
        x0, z0 = pts[i]
        x1, z1 = pts[i + 1]
        d = max(abs(x1 - x0), abs(z1 - z0))
        steps = max(1, min(8000, int(d / step)))
        for k in range(steps + 1):
            t = k / float(steps)
            c = (int(round(x0 + (x1 - x0) * t)), int(round(z0 + (z1 - z0) * t)))
            if not cells or cells[-1] != c:
                cells.append(c)
    return cells


def thick_cells(pts, width):
    """
    把折线栅格化成 width 格宽的带子。
    用"点到线段距离 <= width/2"判定，偶数宽度先把中线偏移半格，
    这样 2 格宽就是干干净净并排的两行，斜线也不会退化成锯齿单线。
    """
    if width <= 1:
        return set(line_cells(pts))
    r = width / 2.0
    r2 = (r - 0.01) * (r - 0.01)
    shift = 0.5 if width % 2 == 0 else 0.0
    cells = set()
    reach = int(r) + 1
    for i in range(len(pts) - 1):
        x0, z0 = pts[i]
        x1, z1 = pts[i + 1]
        dx, dz = x1 - x0, z1 - z0
        L = math.hypot(dx, dz)
        if L < 1e-9:
            px, pz = 0.0, 0.0
        else:
            px, pz = -dz / L * shift, dx / L * shift
        ax0, az0 = x0 + px, z0 + pz
        ax1, az1 = x1 + px, z1 + pz
        sdx, sdz = ax1 - ax0, az1 - az0
        L2 = sdx * sdx + sdz * sdz
        for (cx, cz) in line_cells([(x0, z0), (x1, z1)]):
            for ox in range(-reach, reach + 1):
                for oz in range(-reach, reach + 1):
                    tx, tz = cx + ox, cz + oz
                    if not (0 <= tx < MAP_W and 0 <= tz < MAP_W):
                        continue
                    if L2 < 1e-12:
                        d2 = (tx - ax0) ** 2 + (tz - az0) ** 2
                    else:
                        t = ((tx - ax0) * sdx + (tz - az0) * sdz) / L2
                        t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
                        qx, qz = ax0 + t * sdx, az0 + t * sdz
                        d2 = (tx - qx) ** 2 + (tz - qz) ** 2
                    if d2 <= r2:
                        cells.add((tx, tz))
    return cells


def apply_water(ground, H, water, proj, emit=None, limit=None):
    """河道沿线放水，湖泊内部填水；深度 WATER_DEPTH 格。"""
    if not WATER_ON:
        return set()
    cells = set()
    for r in water["rivers"]:
        pts = [proj(lon, lat) for lon, lat in r["line"]]
        cells |= thick_cells(pts, r["width"])
    for ring in water["lakes"]:
        pts = [proj(lon, lat) for lon, lat in ring]
        cells |= polygon_fill(pts)
    wet = set()
    lim = MAP_W if limit is None else limit
    for (x, z) in cells:
        if not (0 <= x < lim and 0 <= z < lim):
            continue
        h = H[z][x]
        y0 = max(BASE_Y + 1, h - WATER_DEPTH + 1)
        if put_column(ground, (x, z), [(y0, h, BID_WATER)], tie=True):
            wet.add((x, z))
    global FALL_CELLS
    FALL_CELLS = 0
    falls = water.get("falls") or []
    fall_cells = 0
    for f in falls:
        pts = [proj(lon, lat) for lon, lat in f["line"]]
        for (x, z) in thick_cells(pts, 1):
            if not (0 <= x < lim and 0 <= z < lim):
                continue
            h = H[z][x]
            y0 = max(MIN_SURFACE + 1, h - WATERFALL_DROP)
            if put_column(ground, (x, z), [(y0, h, BID_WATER)], tie=True):
                fall_cells += 1
    FALL_CELLS = fall_cells
    _emit(emit, "[+] 水系：河道 %d 条，湖泊 %d 个，瀑布 %d 处（%d 列垂直水流），水面 %d 列" % (
        len(water["rivers"]), len(water["lakes"]), len(falls), fall_cells, len(wet)))
    return wet


BRIDGE_MIN_PIER_SPAN = 4
BRIDGE_ARCH_SPAN = 5
BRIDGE_PIER_STEP = 4
BRIDGE_NAV_HALF = 1
BRIDGE_RAMP_STEPS = 2
BRIDGE_RAIL_GAP = 1
BRIDGE_MAX_SPAN = 24


def dense_line(pts):
    """把折线按 1 格步长采样成整数格子序列，端点也包含在内，相邻不重复。"""
    out = []
    n = len(pts)
    if n == 0:
        return out
    for i in range(n - 1):
        x0, z0 = pts[i]
        x1, z1 = pts[i + 1]
        span = max(abs(x1 - x0), abs(z1 - z0))
        steps = max(1, int(round(span)))
        for k in range(steps):
            t = k / float(steps)
            c = (int(round(x0 + (x1 - x0) * t)), int(round(z0 + (z1 - z0) * t)))
            if not out or out[-1] != c:
                out.append(c)
    last = (int(round(pts[-1][0])), int(round(pts[-1][1])))
    if not out or out[-1] != last:
        out.append(last)
    return out


def wet_spans(line, wet):
    """找出折线上连续的水面区段，返回每个区段的 (起点下标, 终点下标)。"""
    spans = []
    i = 0
    n = len(line)
    while i < n:
        if line[i] in wet:
            j = i
            while j + 1 < n and line[j + 1] in wet:
                j += 1
            spans.append((i, j))
            i = j + 1
        else:
            i += 1
    return spans


def water_surface(ground, H, cell):
    """这一格的水面高度：优先读已经铺好的水方块，没有就按河床 + 水深 / 海平面估。"""
    top = None
    segs = ground.get(cell)
    if segs:
        for s in segs:
            if s[2] == BID_WATER and (top is None or s[1] > top):
                top = s[1]
    if top is not None:
        return top
    base = H[cell[1]][cell[0]] + WATER_DEPTH
    if SEA_ON and base < SEA_LEVEL:
        base = SEA_LEVEL
    return base


def normal_of(line, i, a, b):
    """中心线在第 i 站的横截面方向，取 ±x 或 ±z 里的主轴，保证桥面是直的一列。"""
    p0 = line[max(a, i - 1)]
    p1 = line[min(b, i + 1)]
    dx = p1[0] - p0[0]
    dz = p1[1] - p0[1]
    if dx == 0 and dz == 0:
        return (0, 1)
    if abs(dx) >= abs(dz):
        return (0, 1)
    return (1, 0)


def stair_facing(dx, dz):
    """把前进方向翻成楼梯 facing（stairs 的 facing 指向上升方向）。"""
    if abs(dx) >= abs(dz):
        return "east" if dx > 0 else "west"
    return "south" if dz > 0 else "north"


def bridge_put(ground, cell, segs):
    """往地表层追加方块段：已经有的水面 / 路面保留，新的桥体压在上面。"""
    if not segs:
        return 0
    cur = ground.get(cell)
    if cur is None:
        ground[cell] = list(segs)
    else:
        cur.extend(segs)
    return 1


def build_bridge(ground, H, line, a, b, width, road_bid, wet):
    """
    一段桥：桥面 stone_bricks + 拱形半砖 + 桥墩 + 护栏 + 两端石砖台阶引桥。
    返回 (桥面格数, 桥墩数)，跨度为 0 或算不出水面时返回 (0, 0) 由调用方跳过。
    """
    span = b - a + 1
    if span < 1:
        return 0, 0
    water_top = 0
    for i in range(a, b + 1):
        c = line[i]
        if not (0 <= c[0] < MAP_W and 0 <= c[1] < MAP_W):
            return 0, 0
        wt = water_surface(ground, H, c)
        if wt > water_top:
            water_top = wt
    deck_y = water_top + 1
    if deck_y > Y_MAX - 4:
        return 0, 0

    half = max(0, width // 2)
    deck_cells = 0
    piers = 0
    center = (a + b) / 2.0
    arch_lo = a + span // 3
    arch_hi = b - span // 3

    for i in range(a, b + 1):
        c = line[i]
        nx, nz = normal_of(line, i, a, b)
        edge = (i == a or i == b)
        for off in range(-half, half + 1):
            cell = (c[0] + nx * off, c[1] + nz * off)
            if not (0 <= cell[0] < MAP_W and 0 <= cell[1] < MAP_W):
                continue
            bid = road_bid if edge else BID_STONE_BRICK
            bridge_put(ground, cell, [(deck_y, deck_y, bid)])
            deck_cells += 1
            if span > BRIDGE_ARCH_SPAN and arch_lo <= i <= arch_hi:
                bridge_put(ground, cell, [(deck_y + 1, deck_y + 1, BID_BRICK_SLAB)])
        rail_off = half + BRIDGE_RAIL_GAP
        for sd in (-1, 1):
            rc = (c[0] + nx * rail_off * sd, c[1] + nz * rail_off * sd)
            if not (0 <= rc[0] < MAP_W and 0 <= rc[1] < MAP_W):
                continue
            bridge_put(ground, rc, [(deck_y + 1, deck_y + 1, BID_BRICK_WALL)])

    if span >= BRIDGE_MIN_PIER_SPAN:
        i = a + 2
        while i <= b - 2:
            nav = BRIDGE_NAV_HALF if span >= 10 else -1
            if abs(i - center) > nav:
                c = line[i]
                nx, nz = normal_of(line, i, a, b)
                for off in (-1, 0, 1):
                    cell = (c[0] + nx * off, c[1] + nz * off)
                    if not (0 <= cell[0] < MAP_W and 0 <= cell[1] < MAP_W):
                        continue
                    bed = H[cell[1]][cell[0]] + 1
                    top = deck_y - 1
                    if top >= bed:
                        bridge_put(ground, cell, [(bed, top, BID_COBBLE)])
                piers += 1
            i += BRIDGE_PIER_STEP

    for side in (0, 1):
        if side == 0:
            base_i, step = a, -1
        else:
            base_i, step = b, 1
        prev = line[base_i]
        for j in range(1, BRIDGE_RAMP_STEPS + 1):
            idx = base_i + step * j
            if not (0 <= idx < len(line)):
                break
            c = line[idx]
            if c in wet:
                break
            if not (0 <= c[0] < MAP_W and 0 <= c[1] < MAP_W):
                break
            road_y = H[c[1]][c[0]]
            y = deck_y - j
            if y <= road_y:
                break
            face = stair_facing(prev[0] - c[0], prev[1] - c[1])
            nx, nz = normal_of(line, idx, 0, len(line) - 1)
            for off in range(-half, half + 1):
                cell = (c[0] + nx * off, c[1] + nz * off)
                if not (0 <= cell[0] < MAP_W and 0 <= cell[1] < MAP_W):
                    continue
                if y - 1 >= road_y + 1:
                    bridge_put(ground, cell, [(road_y + 1, y - 1, BID_STONE_BRICK)])
                bridge_put(ground, cell, [(y, y, STONE_STAIRS[face])])
            rail_off = half + BRIDGE_RAIL_GAP
            for sd in (-1, 1):
                rc = (c[0] + nx * rail_off * sd, c[1] + nz * rail_off * sd)
                if 0 <= rc[0] < MAP_W and 0 <= rc[1] < MAP_W:
                    bridge_put(ground, rc, [(y + 1, y + 1, BID_BRICK_TOP[face])])
            prev = c
    return deck_cells, piers


def apply_roads(ground, H, roads, proj, emit=None, limit=None, skip=None):
    """
    道路铺在地表：主干道深灰混凝土，人行道浅灰平滑石。
    遇水不再简单跳过，而是交给 build_bridge 生成带引桥、拱面、桥墩和护栏的石桥；
    陆地部分的路基逻辑与之前完全一致。
    """
    if not ROAD_ON:
        return set()
    main_cells = set()
    walk_cells = set()
    lim = MAP_W if limit is None else limit
    wet = skip or set()
    bridge_span = 0
    bridge_pier = 0
    bridge_skip = 0
    for r in roads:
        pts = [proj(lon, lat) for lon, lat in r["line"]]
        for (x, z) in thick_cells(pts, r["width"]):
            if not (0 <= x < lim and 0 <= z < lim):
                continue
            if (x, z) in wet:
                continue
            h = H[z][x]
            if put_column(ground, (x, z), [(h, h, r["bid"])], tie=True):
                if r["kind"] == "main":
                    main_cells.add((x, z))
                else:
                    walk_cells.add((x, z))
        line = dense_line(pts)
        inside = [c for c in line if 0 <= c[0] < lim and 0 <= c[1] < lim]
        if len(inside) < 3:
            continue
        for (a, b) in wet_spans(inside, wet):
            if b - a + 1 > BRIDGE_MAX_SPAN:
                bridge_skip += 1
                continue
            if a == 0 or b == len(inside) - 1:
                bridge_skip += 1
                continue
            deck, piers = build_bridge(ground, H, inside, a, b, r["width"], r["bid"], wet)
            if deck:
                bridge_span += 1
                bridge_pier += piers
    _emit(emit, "[+] 道路：%d 段，主干道 %d 格，人行道 %d 格，路面共 %d 格；"
                "桥梁 %d 座（桥墩 %d 个，沿水跳段 %d）" % (
                    len(roads), len(main_cells), len(walk_cells),
                    len(main_cells | walk_cells), bridge_span, bridge_pier, bridge_skip))
    return main_cells | walk_cells


def tree_segments(extras, H, x, z, rnd, kind="oak"):
    """
    分形一点的树：主干 3~5 格，中途 1~2 根侧枝向外斜生，
    树冠按球状撒叶而不是标准洋葱头；橡树、云杉、白桦三种形态。
    """
    if not (0 <= x < MAP_W and 0 <= z < MAP_W):
        return 0
    h = H[z][x]
    if kind == "spruce":
        trunk = rnd.randint(5, 8)
        log_bid, leaf_bid = BID_SPRUCE_LOG, BID_SPRUCE_LEAF
    elif kind == "birch":
        trunk = rnd.randint(4, 6)
        log_bid, leaf_bid = BID_BIRCH_LOG, BID_BIRCH_LEAF
    else:
        trunk = rnd.randint(TREE_TRUNK_MIN, TREE_TRUNK_MAX)
        log_bid, leaf_bid = BID_LOG, BID_LEAF
    top = h + trunk
    if top + 3 > Y_MAX - 2:
        return 0

    segs = {}

    def put(cx, cz, y0, y1, bid):
        if 0 <= cx < MAP_W and 0 <= cz < MAP_W:
            segs.setdefault((cx, cz), []).append((y0, y1, bid))

    # 主干：云杉稍微歪一点更像真树
    put(x, z, h + 1, top, log_bid)
    branches = []
    if kind != "spruce" and trunk >= 4 and rnd.random() < 0.7:
        by = h + 1 + rnd.randint(1, max(1, trunk - 3))
        for f in ("north", "east", "south", "west"):
            if rnd.random() < 0.45:
                dx, dz = DIR_VEC[f]
                put(x + dx, z + dz, by, by + 1, log_bid)
                branches.append((x + 2 * dx, z + 2 * dz, by + 2))

    # 树冠：以顶点为球心撒叶，半径随树种不同
    rad = 2 if kind == "oak" else (2 if kind == "birch" else 1)
    cy = top if kind == "spruce" else top - 1
    for dy in range(-1, 2):
        rr = rad if dy == 0 else max(1, rad - 1)
        for dx in range(-rr, rr + 1):
            for dz in range(-rr, rr + 1):
                if dx * dx + dz * dz > rr * rr + 1:
                    continue
                if dx == 0 and dz == 0 and dy <= 0:
                    continue
                put(x + dx, z + dz, cy + dy, cy + dy, leaf_bid)
    for (bx, bz, by) in branches:
        for dx in (-1, 0, 1):
            for dz in (-1, 0, 1):
                if abs(dx) + abs(dz) > 1:
                    continue
                put(bx + dx, bz + dz, by, by, leaf_bid)

    placed = 0
    for c, ss in segs.items():
        placed += put_column(extras, c, ss, tie=True)
    return placed


def street_trees(extras, H, roads, proj, occupied, road_keys, rnd, emit=None, step=9):
    """行道树：沿道路两侧等距列植，避开路面、建筑、水系和已种区域。"""
    if not (TREE_ON and road_keys):
        return 0
    planted = 0
    used = set(occupied)
    for r in roads:
        pts = [proj(lon, lat) for lon, lat in r["line"]]
        if len(pts) < 2:
            continue
        off = max(1, r["width"] // 2 + 1)
        for (fx, fz) in walk_line(pts, step):
            x, z = int(round(fx)), int(round(fz))
            if not (0 <= x < MAP_W and 0 <= z < MAP_W):
                continue
            if (x, z) not in road_keys:
                continue
            for (dx, dz) in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                lx, lz = x + dx * off, z + dz * off
                if not (0 <= lx < MAP_W and 0 <= lz < MAP_W):
                    continue
                if (lx, lz) in road_keys or (lx, lz) in used:
                    continue
                top = SURF.get((lx, lz), (BID_GRASS, BID_DIRT))[0]
                if top not in (BID_GRASS,):
                    continue
                if (lx, lz) in extras:
                    continue
                kind = rnd.choice(("oak", "oak", "birch", "spruce"))
                if tree_segments(extras, H, lx, lz, rnd, kind=kind):
                    used.add((lx, lz))
                    planted += 1
                break
    _emit(emit, "[+] 行道树 %d 棵" % planted)
    return planted


def parse_subways(elements):
    """地铁：railway=subway 走线 + railway=station 且 subway=yes 的站点。"""
    lines = []
    stations = []
    for e in elements:
        tags = e.get("tags", {}) or {}
        rw = tags.get("railway")
        if rw == "subway" and e.get("type") == "way":
            geom = e.get("geometry")
            if geom:
                pts = line_of_geometry(geom)
                if len(pts) >= 2:
                    lines.append({"line": pts, "name": tags.get("name", "")})
        elif rw == "station" and tags.get("subway") == "yes":
            if e.get("type") == "node" and "lat" in e and "lon" in e:
                stations.append({"lon": e["lon"], "lat": e["lat"],
                                 "name": tags.get("name", "地铁站")})
    return {"lines": lines, "stations": stations}


def subway_station(extras, H, cell, name, rnd):
    """地铁站台：9x9 石英大厅，铺石砖地面，四角挂灯，站名写告示牌。"""
    x0, z0 = cell
    y = SUBWAY_Y
    half = 4
    for dx in range(-half, half + 1):
        for dz in range(-half, half + 1):
            x, z = x0 + dx, z0 + dz
            if not (0 <= x < MAP_W and 0 <= z < MAP_W):
                continue
            edge = max(abs(dx), abs(dz)) == half and dx != 0 and dz != 0
            add_seg(extras, (x, z), (y - 1, y - 1, BID_STONE_BRICK))
            add_seg(extras, (x, z), (y, y + 3, BID_AIR))
            if edge:
                add_seg(extras, (x, z), (y, y + 3, BID_WALL_QUARTZ))
                add_seg(extras, (x, z), (y + 4, y + 4, BID_WALL_QUARTZ))
    for (dx, dz) in ((-half, -half), (half, -half), (-half, half), (half, half)):
        x, z = x0 + dx, z0 + dz
        if 0 <= x < MAP_W and 0 <= z < MAP_W:
            add_seg(extras, (x, z), (y + 2, y + 2, BID_LANTERN))
    add_seg(extras, (x0, z0), (y, y, BID_RAIL))
    add_seg(extras, (x0 + 1, z0), (y, y, BID_RAIL))
    if name:
        sx, sz = x0, z0 + 1
        add_seg(extras, (sx, sz), (y + 1, y + 1, BID_SIGN["south"]))
        BLOCK_ENTITIES[(sx, sz)] = {"y": y + 1, "sign": name[:60]}


def build_subway(extras, H, subway, proj, emit=None):
    """地底 SUBWAY_Y 处挖 3x3 隧道，底铺石砖、中间铺铁轨，站点扩成大厅。"""
    if not subway["lines"]:
        return 0, 0
    y = SUBWAY_Y
    cells = set()
    for line in subway["lines"]:
        pts = [proj(lon, lat) for lon, lat in line["line"]]
        cells |= thick_cells(pts, 3)
    carved = 0
    for (x, z) in sorted(cells):
        if not (0 <= x < MAP_W and 0 <= z < MAP_W):
            continue
        add_seg(extras, (x, z), (y - 1, y - 1, BID_STONE_BRICK))
        add_seg(extras, (x, z), (y, y + 2, BID_AIR))
        carved += 1
    rnd = random.Random((SEED or 0) ^ 0x50B)
    used_st = 0
    for st in subway["stations"]:
        cell = proj(st["lon"], st["lat"])
        cell = (int(round(cell[0])), int(round(cell[1])))
        if not (0 <= cell[0] < MAP_W and 0 <= cell[1] < MAP_W):
            continue
        subway_station(extras, H, cell, st.get("name") or "地铁站", rnd)
        used_st += 1
    rails = 0
    for line in subway["lines"]:
        pts = [proj(lon, lat) for lon, lat in line["line"]]
        for c in dense_line(pts):
            if 0 <= c[0] < MAP_W and 0 <= c[1] < MAP_W:
                add_seg(extras, c, (y, y, BID_RAIL))
                rails += 1
    _emit(emit, "[+] 地铁：线路 %d 条，隧道 %d 格，铁轨 %d 段，站台 %d 座（Y=%d）" % (
        len(subway["lines"]), carved, rails, used_st, y))
    return carved, used_st


def apply_parks(extras, H, parks, proj, occupied, seed=None, emit=None):
    """公园多边形里按概率撒树，避开建筑占地。"""
    if not (TREE_ON and PARKS_ON):
        return 0
    rnd = random.Random(SEED if seed is None else seed)
    cells = set()
    for ring in parks:
        pts = [proj(lon, lat) for lon, lat in ring]
        cells |= polygon_fill(pts)
    cells = {(x, z) for (x, z) in cells if 0 <= x < MAP_W and 0 <= z < MAP_W}
    trees = 0
    for (x, z) in sorted(cells):
        if (x, z) in occupied:
            continue
        if rnd.random() >= TREE_CHANCE:
            continue
        if tree_segments(extras, H, x, z, rnd):
            trees += 1
    _emit(emit, "[+] 公园：%d 个，覆盖 %d 格，种树 %d 棵" % (
        len(parks), len(cells), trees))
    return trees


def walk_line(pts, step):
    """沿折线等距取点，用来摆路灯、画斑马线。"""
    out = []
    acc = 0.0
    for i in range(len(pts) - 1):
        x0, z0 = pts[i]
        x1, z1 = pts[i + 1]
        d = math.hypot(x1 - x0, z1 - z0)
        if d < 1e-6:
            continue
        t = (step - acc) / d if acc else 0.0
        while t <= 1.0:
            out.append((x0 + (x1 - x0) * t, z0 + (z1 - z0) * t))
            t += step / d
        acc = (acc + d) % step
    return out


def apply_street_props(extras, H, roads, proj, occupied, road_keys, rnd, emit=None):
    """
    街道设施：
    - 主干道每 12 格立一盏路灯（石墙柱 + 挂灯笼）；
    - 每 36 格画一条斑马线（白色混凝土横条压过路面）；
    - 斑马线同一处配一个红绿灯（黑混凝土柱 + 红石灯）。
    """
    if not road_keys:
        return 0, 0
    lamps = 0
    zebras = 0
    for r in roads:
        pts = [proj(lon, lat) for lon, lat in r["line"]]
        if len(pts) < 2:
            continue
        step = 12 if r["kind"] == "main" else 18
        for (fx, fz) in walk_line(pts, step):
            x, z = int(round(fx)), int(round(fz))
            if not (0 <= x < MAP_W and 0 <= z < MAP_W):
                continue
            if (x, z) not in road_keys and (x, z) not in occupied:
                continue
            side = 1 if ((x + z) // step) % 2 == 0 else -1
            for (dx, dz) in ((side, 0), (0, side)):
                lx, lz = x + dx * 2, z + dz * 2
                if not (0 <= lx < MAP_W and 0 <= lz < MAP_W):
                    continue
                if (lx, lz) in road_keys or (lx, lz) in occupied:
                    continue
                h = H[lz][lx]
                add_seg(extras, (lx, lz), (h + 1, h + 3, BID_COBBLE_WALL))
                add_seg(extras, (lx, lz), (h + 4, h + 4, BID_LANTERN))
                lamps += 1
                break
        if r["kind"] != "main":
            continue
        for (fx, fz) in walk_line(pts, 36):
            x, z = int(round(fx)), int(round(fz))
            if not (0 <= x < MAP_W and 0 <= z < MAP_W):
                continue
            for k in range(-2, 3, 2):
                for t in (-1, 0, 1):
                    cx, cz = x + k, z + t
                    if not (0 <= cx < MAP_W and 0 <= cz < MAP_W):
                        continue
                    if (cx, cz) not in road_keys:
                        continue
                    h = H[cz][cx]
                    add_seg(extras, (cx, cz), (h, h, BID_WHITE))
                zebras += 1
            tx, tz = x + 3, z + 3
            if 0 <= tx < MAP_W and 0 <= tz < MAP_W and (tx, tz) not in occupied:
                h = H[tz][tx]
                add_seg(extras, (tx, tz), (h + 1, h + 3, BID_BLACK))
                add_seg(extras, (tx, tz), (h + 4, h + 4, BID_LAMP_RED))
    _emit(emit, "[+] 街道设施：路灯 %d 盏，斑马线 %d 条" % (lamps, zebras // 3))
    return lamps, zebras // 3


def apply_poi(extras, H, elements, proj, occupied, road_keys, rnd, emit=None):
    """
    现实 POI 落地：公交站做石英雨棚 + 橡木台阶长椅，ATM / 厕所做 1x1 小亭，
    长椅用倒放楼梯，便利店没有建筑轮廓就强行盖一间 5x5 的小卖部。
    """
    bus = atm = bench = shop = 0
    for e in elements:
        if e.get("type") != "node":
            continue
        tags = e.get("tags", {}) or {}
        amen = tags.get("amenity")
        shop_tag = tags.get("shop")
        if amen not in ("bus_station", "bench", "atm", "toilets", "drinking_water") \
                and shop_tag != "convenience":
            continue
        if "lat" not in e or "lon" not in e:
            continue
        fx, fz = proj(e["lon"], e["lat"])
        x, z = int(round(fx)), int(round(fz))
        if not (0 <= x < MAP_W and 0 <= z < MAP_W):
            continue
        h = H[z][x]
        if amen in ("atm", "toilets"):
            bid = BID_WALL_IRON if amen == "atm" else BID_WALL_QUARTZ
            if (x, z) not in occupied:
                add_seg(extras, (x, z), (h + 1, h + 2, bid))
                add_seg(extras, (x, z), (h + 3, h + 3, BID_BLACK))
                BLOCK_ENTITIES[(x, z)] = {"y": h + 2,
                                          "sign": "ATM" if amen == "atm" else "WC"}
                atm += 1
        elif amen == "bench":
            if (x, z) not in occupied:
                add_seg(extras, (x, z), (h + 1, h + 1, BID_EAVE["south"]))
                bench += 1
        elif amen == "bus_station":
            if (x, z) in occupied:
                continue
            for (dx, dz) in ((0, 0), (1, 0)):
                add_seg(extras, (x + dx, z + dz), (h + 1, h + 2, BID_COBBLE_WALL))
                add_seg(extras, (x + dx, z + dz), (h + 3, h + 3, BID_SLAB))
            add_seg(extras, (x, z + 1), (h + 1, h + 1, BID_OAK_STAIR["north"]))
            BLOCK_ENTITIES[(x, z)] = {"y": h + 2, "sign": "BUS"}
            bus += 1
        elif shop_tag == "convenience":
            if (x, z) in occupied:
                continue
            for dx in range(-2, 3):
                for dz in range(-2, 3):
                    cx, cz = x + dx, z + dz
                    if not (0 <= cx < MAP_W and 0 <= cz < MAP_W):
                        continue
                    hh = H[cz][cx]
                    edge = max(abs(dx), abs(dz)) == 2
                    bid = BID_WHITE if edge else BID_GLASS
                    if edge and abs(dx) == 2 and abs(dz) == 2:
                        bid = BID_WHITE
                    add_seg(extras, (cx, cz), (hh + 1, hh + 2, bid))
                    if edge:
                        add_seg(extras, (cx, cz), (hh + 3, hh + 3, BID_SLAB))
            BLOCK_ENTITIES[(x, z)] = {"y": h + 2, "sign": "SHOP"}
            shop += 1
    _emit(emit, "[+] POI：公交站 %d，ATM/厕所 %d，长椅 %d，便利店 %d" % (
        bus, atm, bench, shop))
    return {"bus": bus, "kiosk": atm, "bench": bench, "shop": shop}


# ============================================================================
# 多边形栅格化
# ============================================================================
def edge_cells(pts):
    """把多边形的每条边采样成有序的方块序列，用于砌墙和布窗。"""
    n = len(pts)
    edges = []
    for i in range(n):
        x0, z0 = pts[i]
        x1, z1 = pts[(i + 1) % n]
        d = max(abs(x1 - x0), abs(z1 - z0))
        steps = max(1, min(8000, int(d / 0.2)))
        seq = []
        for k in range(steps + 1):
            t = k / float(steps)
            c = (int(round(x0 + (x1 - x0) * t)), int(round(z0 + (z1 - z0) * t)))
            if not seq or seq[-1] != c:
                seq.append(c)
        edges.append(seq)
    return edges


def raster_ring(edges, cells):
    for seq in edges:
        for i, c in enumerate(seq):
            cells.add(c)
            if i:
                px, pz = seq[i - 1]
                cx, cz = c
                if px != cx and pz != cz:
                    cells.add((px, cz))


def fill_diagonal_holes(cells):
    for dx, dz in ((1, 1), (1, -1)):
        add = []
        for (x, z) in cells:
            if (x + dx, z + dz) in cells and (x + dx, z) not in cells and (x, z + dz) not in cells:
                add.append((x + dx, z))
        cells.update(add)


def polygon_fill(pts):
    """扫描线填充多边形内部，用于铺屋顶。"""
    cells = set()
    zs = [p[1] for p in pts]
    z0 = max(0, int(math.floor(min(zs))))
    z1 = min(MAP_W - 1, int(math.ceil(max(zs))))
    n = len(pts)
    for z in range(z0, z1 + 1):
        zc = z + 0.5
        xs = []
        for i in range(n):
            x1, y1 = pts[i]
            x2, y2 = pts[(i + 1) % n]
            if (y1 > zc) != (y2 > zc):
                xs.append(x1 + (zc - y1) * (x2 - x1) / (y2 - y1))
        xs.sort()
        for k in range(0, len(xs) - 1, 2):
            a = int(round(xs[k]))
            b = int(round(xs[k + 1]))
            if a > b:
                a, b = b, a
            a = max(0, a)
            b = min(MAP_W - 1, b)
            for x in range(a, b + 1):
                cells.add((x, z))
    return cells


def window_cells(edges, spacing=None):
    """每隔 spacing 格取一个窗位，太短的墙不开窗。"""
    win = set()
    step = WINDOW_SPACING if spacing is None else max(2, int(spacing))
    for seq in edges:
        if len(seq) < MIN_WALL_FOR_WINDOW:
            continue
        k = step
        while k < len(seq) - 1:
            win.add(seq[k])
            k += step
    return win


def put_column(extras, cell, segs, tie=False):
    """
    同一个格子被多栋楼占用时（欧洲老城共墙），保留更高的那一栋。
    tie=True 表示等高时新内容覆盖旧的，用于「道路压过水面」这种同层替换。
    """
    if not segs:
        return 0
    top = max(s[1] for s in segs)
    prev = extras.get(cell)
    if prev is not None:
        ptop = max(s[1] for s in prev)
        if ptop > top or (ptop == top and not tie):
            return 0
    extras[cell] = segs
    return 1


WOOD_STAIRS = {"north": BID_STAIR_N, "east": BID_STAIR_E,
               "south": BID_STAIR_S, "west": BID_STAIR_W}
STONE_STAIRS = {"north": BID_SSTAIR_N, "east": BID_SSTAIR_E,
                "south": BID_SSTAIR_S, "west": BID_SSTAIR_W}
FLIP_DIR = {"north": "south", "south": "north", "east": "west", "west": "east"}


def add_seg(cols, cell, seg):
    """给某一列追加一段方块，已存在就往后接。"""
    cur = cols.get(cell)
    if cur is None:
        cols[cell] = [seg]
    else:
        cur.append(seg)


def stair_for(along_x, low_side, stone):
    """
    决定这一格楼梯的朝向。stairs 的 facing 指向「上升方向」：
    - 屋脊沿 x，坡在 z 上：靠小 z 的那侧朝 +z 升（south），靠大 z 的朝 -z 升（north）；
    - 屋脊沿 z，坡在 x 上：靠小 x 的朝 +x 升（east），靠大 x 的朝 -x 升（west）。
    ROOF_FLIP=True 时整体反过来，万一实机看反了改这一个开关即可。
    """
    if along_x:
        d = "south" if low_side else "north"
    else:
        d = "east" if low_side else "west"
    if ROOF_FLIP:
        d = FLIP_DIR[d]
    return (STONE_STAIRS if stone else WOOD_STAIRS)[d]


def gable_roof(cols, roof_cells, H, top, roof_bid, stone):
    """
    人字坡屋顶：屋脊沿长边，每升高一层沿短边两侧各内收 1 格。
    最外两排铺楼梯，中间铺满屋顶方块；收到只剩 1-2 排时整排铺满当屋脊。
    """
    xs = [c[0] for c in roof_cells]
    zs = [c[1] for c in roof_cells]
    minx, maxx = min(xs), max(xs)
    minz, maxz = min(zs), max(zs)
    along_x = (maxx - minx) >= (maxz - minz)
    if along_x:
        lo, hi = minz, maxz
    else:
        lo, hi = minx, maxx
    span = hi - lo + 1
    rise = max(1, min(ROOF_RISE_MAX, (span + 1) // 2))
    stairs = 0
    for k in range(rise):
        a, b = lo + k, hi - k
        if a > b:
            break
        y = top + 1 + k
        if y > Y_MAX - 2:
            break
        ridge_layer = (b - a) <= 1
        for t in range(a, b + 1):
            if along_x:
                xr, zr = range(minx, maxx + 1), (t,)
            else:
                xr, zr = (t,), range(minz, maxz + 1)
            for x in xr:
                for z in zr:
                    if not (0 <= x < MAP_W and 0 <= z < MAP_W):
                        continue
                    if H[z][x] >= y:
                        continue
                    bid = roof_bid
                    if not ridge_layer and (t == a or t == b):
                        bid = stair_for(along_x, t == a, stone)
                        stairs += 1
                    add_seg(cols, (x, z), (y, y, bid))
    return stairs


def outward_dirs(walls, cells):
    """
    给每个墙格算「朝外」方向：四邻里第一个不在建筑轮廓内的方向。
    窗檐、开门都靠它决定 facing，所以不能拍脑袋用固定朝向。
    """
    out = {}
    for (x, z) in walls:
        for f in ("north", "east", "south", "west"):
            dx, dz = DIR_VEC[f]
            if (x + dx, z + dz) not in cells:
                out[(x, z)] = f
                break
    return out


def pick_door_cell(walls, dirs, road_cells, rnd):
    """
    先找「门外就是路」的墙格（真实临街面），找不到就退回最长边的中点。
    """
    if road_cells:
        front = []
        for c in walls:
            f = dirs.get(c)
            if not f:
                continue
            dx, dz = DIR_VEC[f]
            if (c[0] + dx, c[1] + dz) in road_cells:
                front.append(c)
        if front:
            front.sort()
            return front[len(front) // 2]
    if not walls:
        return None
    xs = sorted(c[0] for c in walls)
    zs = sorted(c[1] for c in walls)
    mid_x = xs[len(xs) // 2]
    mid_z = zs[len(zs) // 2]
    best = None
    best_d = None
    for c in walls:
        d = abs(c[0] - mid_x) + abs(c[1] - mid_z)
        if best_d is None or d < best_d:
            best, best_d = c, d
    return best


def plan_stairs(interior, base):
    """
    贴着内墙规划一段直跑楼梯：FLOOR_STEP 级正好抬到上一层。
    返回 ([(格子, y, facing)], 需要挖开的楼板格子集合)。
    """
    if not interior:
        return [], set()
    xs = [c[0] for c in interior]
    zs = [c[1] for c in interior]
    minx, maxx, minz, maxz = min(xs), max(xs), min(zs), max(zs)
    need = FLOOR_STEP
    steps = []
    holes = set()
    if (maxx - minx + 1) >= need + 1:
        z0 = minz
        for i in range(need):
            cell = (minx + i, z0)
            if cell not in interior:
                return [], set()
            steps.append((cell, base + 1 + i, "east"))
        for i in (need - 1, need):
            for dz in (0, 1):
                holes.add((minx + i, z0 + dz))
        return steps, holes
    if (maxz - minz + 1) >= need + 1:
        x0 = minx
        for i in range(need):
            cell = (x0, minz + i)
            if cell not in interior:
                return [], set()
            steps.append((cell, base + 1 + i, "south"))
        for i in (need - 1, need):
            for dx in (0, 1):
                holes.add((x0 + dx, minz + i))
        return steps, holes
    return [], set()


def loot_items(rnd):
    """10% 概率出好货，其余是口粮；返回 (slot, 物品名, 数量) 列表。"""
    slots = list(range(27))
    rnd.shuffle(slots)
    items = []
    if rnd.random() < 0.10:
        items.append((slots.pop(), "minecraft:diamond", rnd.randint(1, 3)))
        items.append((slots.pop(), "minecraft:enchanted_book", 1))
    else:
        items.append((slots.pop(), "minecraft:bread", rnd.randint(1, 4)))
        items.append((slots.pop(), "minecraft:coal", rnd.randint(2, 6)))
    if rnd.random() < 0.4:
        items.append((slots.pop(), "minecraft:apple", rnd.randint(1, 2)))
    return items


def decorate(cols, interior, base, mat, kind, rnd, ents, stats, blocked):
    """
    按建筑用途摆家具。全部落在首层地面（base+1），不碰楼梯井。
    返回实际摆放的件数。
    """
    if not DECOR_ON or not interior:
        return 0
    free = sorted(c for c in interior if c not in blocked)
    if len(free) < 3:
        return 0
    # 靠边一点的格子更像"墙角"，家具不会摆在正中间挡路
    xs = [c[0] for c in interior]
    zs = [c[1] for c in interior]
    cx = sum(xs) / float(len(xs))
    cz = sum(zs) / float(len(zs))
    free.sort(key=lambda c: -(abs(c[0] - cx) + abs(c[1] - cz)))
    used = set()
    placed = 0

    def take(n=1):
        got = []
        for c in free:
            if len(got) >= n:
                break
            if c in used:
                continue
            got.append(c)
            used.add(c)
        return got

    if kind in ("shop", "office"):
        for c in take(min(6, max(2, len(free) // 6))):
            bid = BID_BARREL if rnd.random() < 0.6 else BID_CHEST
            add_seg(cols, c, (base + 1, base + 1, bid))
            if bid == BID_CHEST:
                ents[c] = {"y": base + 1, "items": loot_items(rnd)}
                stats["chests"] += 1
            add_seg(cols, c, (base + 3, base + 3, BID_LANTERN))
            placed += 1
    elif kind == "restaurant":
        for c in take(min(4, max(1, len(free) // 8))):
            add_seg(cols, c, (base + 1, base + 1, BID_OAK_SLAB))
            add_seg(cols, c, (base + 2, base + 2, BID_POT))
            near = [n for n in ((c[0] + 1, c[1]), (c[0] - 1, c[1])) if n in interior]
            if near:
                facing = "east" if near[0][0] > c[0] else "west"
                add_seg(cols, near[0], (base + 1, base + 1, BID_OAK_STAIR[facing]))
            placed += 1
    elif kind == "school":
        line = take(min(8, max(2, len(free) // 5)))
        for c in line:
            add_seg(cols, c, (base + 1, base + 1, BID_BOOKSHELF))
            add_seg(cols, c, (base + 2, base + 2, BID_BOOKSHELF))
            placed += 1
    elif kind == "church":
        for c in take(2):
            add_seg(cols, c, (base + 1, base + 1, BID_OAK_SLAB))
            placed += 1
    else:
        # 住宅：一张床（两格）+ 工作台 + 战利品箱
        for c in take(1):
            head = (c[0], c[1] + 1)
            if head in interior and head not in used:
                used.add(head)
                add_seg(cols, c, (base + 1, base + 1, BID_BED["foot"]))
                add_seg(cols, head, (base + 1, base + 1, BID_BED["head"]))
                placed += 1
        for c in take(1):
            add_seg(cols, c, (base + 1, base + 1, BID_CRAFT))
            placed += 1
        for c in take(1):
            add_seg(cols, c, (base + 1, base + 1, BID_CHEST))
            ents[c] = {"y": base + 1, "items": loot_items(rnd)}
            stats["chests"] += 1
            placed += 1

    stats["decor"] = stats.get("decor", 0) + placed
    return placed


def spire_roof(cols, cells, H, top, roof_bid):
    """
    教堂 / 塔楼的四角锥尖顶：每升一层四周各内收 1 格，顶端放金块当塔尖。
    """
    if not cells:
        return 0
    xs = [c[0] for c in cells]
    zs = [c[1] for c in cells]
    cx = (min(xs) + max(xs)) // 2
    cz = (min(zs) + max(zs)) // 2
    r = max((max(xs) - min(xs)) // 2, (max(zs) - min(zs)) // 2)
    if r < 1:
        r = 1
    placed = 0
    k = 0
    while r - k >= 0:
        y = top + 1 + k
        if y > Y_MAX - 2:
            break
        rr = r - k
        for x in range(cx - rr, cx + rr + 1):
            for z in range(cz - rr, cz + rr + 1):
                if not (0 <= x < MAP_W and 0 <= z < MAP_W):
                    continue
                add_seg(cols, (x, z), (y, y, roof_bid))
                placed += 1
        k += 1
    peak = top + 1 + k
    if peak <= Y_MAX - 2:
        add_seg(cols, (cx, cz), (peak, peak, BID_GOLD))
        placed += 1
    return placed


def flat_roof(cols, cells, H, top, roof_bid, height):
    """
    平顶：先铺满一层，超过 TALL_ROOF_HEIGHT 的楼加铁栏杆女儿墙和天台信标。
    """
    placed = 0
    y = top + 1
    if y > Y_MAX - 2:
        return 0
    for c in cells:
        if H[c[1]][c[0]] >= y:
            continue
        add_seg(cols, c, (y, y, roof_bid))
        placed += 1
    if height > TALL_ROOF_HEIGHT:
        for c in cells:
            edge = False
            for f in ("north", "east", "south", "west"):
                dx, dz = DIR_VEC[f]
                if (c[0] + dx, c[1] + dz) not in cells:
                    edge = True
                    break
            if edge:
                add_seg(cols, c, (y + 1, y + 1, BID_BARS))
        xs = [c[0] for c in cells]
        zs = [c[1] for c in cells]
        mid = ((min(xs) + max(xs)) // 2, (min(zs) + max(zs)) // 2)
        if mid in cells:
            add_seg(cols, mid, (y + 1, y + 1, BID_BEACON))
    return placed


def build_structure(pts, height, mat, H, extras, stats, kind="house",
                    road_cells=None, rnd=None, label=None):
    """
    一栋楼的全流程：轮廓 → 外墙开窗（带窗檐）→ 正门 → 楼板/灯 → 内部楼梯
    → 家具 → 屋顶（人字坡 / 尖顶 / 带女儿墙的平顶）。
    轮廓仍然走 edge_cells + raster_ring + fill_diagonal_holes，保证 4-连通不漏缝。
    """
    for k in ("roofs", "windows", "floors", "stairs", "doors", "decor", "chests"):
        stats.setdefault(k, 0)
    if rnd is None:
        rnd = random.Random(20260101)

    edges = edge_cells(pts)
    walls = set()
    raster_ring(edges, walls)
    fill_diagonal_holes(walls)
    walls = {(x, z) for (x, z) in walls if 0 <= x < MAP_W and 0 <= z < MAP_W}
    if len(walls) < 4:
        return 0
    roof_cells = polygon_fill(pts)
    roof_cells = {(x, z) for (x, z) in roof_cells if 0 <= x < MAP_W and 0 <= z < MAP_W}
    roof_cells |= walls
    if not roof_cells:
        return 0

    base = max(H[z][x] for (x, z) in roof_cells)
    top = min(Y_MAX - 4, base + height)
    if top <= base + 1:
        return 0
    dirs = outward_dirs(walls, roof_cells)

    win_h = 3 if mat.get("tall_glass") else WINDOW_HEIGHT
    spacing = 2 if mat.get("tall_glass") else WINDOW_SPACING
    win = window_cells(edges, spacing) if WINDOW_ON else set()
    wy_band = base + max(1, ((top - base) - win_h) // 2)
    wy_band = max(base + 1, min(wy_band, top - win_h))

    cols = {}
    for (x, z) in walls:
        y0 = H[z][x] + 1
        if top < y0:
            continue
        cant = top - y0 + 1
        wy = wy_band
        can_win = ((x, z) in win and cant >= win_h + 2
                   and wy >= y0 and wy + win_h - 1 <= top - 1)
        if can_win:
            segs = []
            if wy > y0:
                segs.append((y0, wy - 1, mat["wall"]))
            segs.append((wy, wy + win_h - 1, mat["window"]))
            if wy + win_h <= top:
                segs.append((wy + win_h, top, mat["wall"]))
            cols[(x, z)] = segs
            eave_y = wy + win_h
            if eave_y <= top:
                # 窗檐：上半楼梯压在窗顶，正面有出挑的立体感
                add_seg(cols, (x, z), (eave_y, eave_y, BID_EAVE[dirs.get((x, z), "north")]))
            stats["windows"] += 1
        else:
            cols[(x, z)] = [(y0, top, mat["wall"])]

    # ---------- 正门 ----------
    door_cell = pick_door_cell(walls, dirs, road_cells, rnd)
    if door_cell is not None:
        f = dirs.get(door_cell, "south")
        dy = H[door_cell[1]][door_cell[0]] + 1
        if dy + 1 <= top:
            cols[door_cell] = [(dy, dy, BID_DOOR[(f, "lower")]),
                               (dy + 1, dy + 1, BID_DOOR[(f, "upper")])]
            if dy + 2 <= top:
                add_seg(cols, door_cell, (dy + 2, top, mat["wall"]))
            dx, dz = DIR_VEC[f]
            out = (door_cell[0] + dx, door_cell[1] + dz)
            if 0 <= out[0] < MAP_W and 0 <= out[1] < MAP_W:
                oh = H[out[1]][out[0]]
                add_seg(cols, out, (oh, oh, BID_SLAB))
                if label:
                    add_seg(cols, out, (oh + 1, oh + 1, BID_SIGN[f]))
                    BLOCK_ENTITIES[out] = {"y": oh + 1, "sign": label[:60]}
                    stats["signs"] = stats.get("signs", 0) + 1
            stats["doors"] += 1

    interior = roof_cells - walls
    stairs, holes = plan_stairs(interior, base) if interior else ([], set())
    holes |= {c for (c, y, f) in stairs}
    for (cell, y, f) in stairs:
        add_seg(cols, cell, (y, y, BID_OAK_STAIR[f]))
        add_seg(cols, cell, (y + 1, y + 2, BID_AIR))
    stats["stairs"] += len(stairs)

    # ---------- 楼板 + 海晶灯 ----------
    if FLOOR_ON and height > FLOOR_MIN_HEIGHT and interior:
        ax = sum(c[0] for c in interior) / float(len(interior))
        az = sum(c[1] for c in interior) / float(len(interior))
        lamp = min(interior, key=lambda c: (c[0] - ax) ** 2 + (c[1] - az) ** 2)
        floors = 0
        y = base + FLOOR_STEP
        while y < top - 1:
            for c in interior:
                if y == base + FLOOR_STEP and c in holes:
                    continue
                add_seg(cols, c, (y, y, mat["floor"]))
            lamp_y = y + FLOOR_STEP - 1
            if lamp_y > top:
                lamp_y = top
            if lamp_y > y:
                add_seg(cols, lamp, (lamp_y, lamp_y, BID_LAMP))
            floors += 1
            y += FLOOR_STEP
        stats["floors"] += floors

    # ---------- 家具 / 战利品 ----------
    decorate(cols, interior, base, mat, kind, rnd, BLOCK_ENTITIES, stats,
             holes | {s[0] for s in stairs})

    # ---------- 屋顶 ----------
    roof_y = top + 1
    if ROOF_ON and roof_y <= Y_MAX - 3:
        style = mat.get("roof_style", "gable")
        if mat.get("spire") or kind == "church" or style == "spire":
            stats["stairs"] += spire_roof(cols, roof_cells, H, top, mat["roof"])
        elif style == "flat" or height > TALL_ROOF_HEIGHT:
            flat_roof(cols, roof_cells, H, top, mat["roof"], height)
        elif ROOF_STYLE == "gable":
            stats["stairs"] += gable_roof(cols, roof_cells, H, top, mat["roof"],
                                          mat["wall"] == BID_STONE_BRICK)
        else:
            for (x, z) in roof_cells:
                if H[z][x] >= roof_y:
                    continue
                add_seg(cols, (x, z), (roof_y, roof_y, mat["roof"]))

    placed = 0
    for cell, segs in cols.items():
        placed += put_column(extras, cell, segs)
    if placed:
        stats["roofs"] += 1
    return placed


def build_buildings(items, proj, H, extras=None, ents=None, emit=None, road_cells=None,
                    seed=None):
    """遍历所有建筑条目，逐栋落地；顺带汇总统计信息。"""
    if extras is None:
        extras = {}
    if ents is None:
        ents = {}
    BLOCK_ENTITIES.clear()
    BLOCK_ENTITIES.update(ents)
    stats = {"roofs": 0, "windows": 0, "floors": 0, "stairs": 0,
             "doors": 0, "decor": 0, "chests": 0, "signs": 0}
    rnd = random.Random(SEED if seed is None else seed)
    used = 0
    total = max(1, len(items))
    for i, b in enumerate(items):
        pts = [proj(lon, lat) for lon, lat in b["ring"]]
        mat = b.get("mat") or material_for(b.get("type") or "house")
        kind = mat.get("kind", "house")
        if b.get("type") in SPIRE_TYPES:
            kind = "church"
        if build_structure(pts, b["h"], mat, H, extras, stats, kind=kind,
                           road_cells=road_cells, rnd=rnd,
                           label=(b.get("name") or "").strip() or None):
            used += 1
        if (i + 1) % 10 == 0 or i + 1 == len(items):
            _emit(emit, "[>] 生成建筑 %d/%d（%s，%d 层）" % (
                i + 1, len(items), b["type"] or "unknown", max(1, b["h"] // LEVEL_HEIGHT)))
    glass_cols = sum(1 for v in extras.values()
                     if any(s[2] == BID_GLASS for s in v))
    _emit(emit, "[+] 建筑：解析 %d 栋，落地 %d 栋（封顶 %d），窗位 %d 个，门 %d，"
                "楼板 %d 层，楼梯 %d 格，家具 %d 件，宝箱 %d" % (
                    len(items), used, stats["roofs"], stats["windows"], stats["doors"],
                    stats["floors"], stats["stairs"], stats["decor"], stats["chests"]))
    info = dict(stats)
    info.update({"parsed": len(items), "used": used,
                 "glass_columns": glass_cols, "wall_columns": len(extras)})
    return extras, info


# ============================================================================
# 区块编码
# ============================================================================
def fill_rows(arr, off, base, y0, y1, val):
    if y1 < y0:
        return False
    n = y1 - y0 + 1
    arr[off + ((y0 - base) << 8):off + ((y1 - base) << 8) + 1:256] = bytes([val]) * n
    return True


def build_chunk(cx, cz, cols, extras, ents=None):
    """一个区块：地形柱 + 海平面灌水 + 地表材质 + 建筑/植被段 + 生物群系。"""
    sea = SEA_LEVEL if SEA_ON else MIN_SURFACE
    top_all = MIN_SURFACE
    for h in cols.values():
        hh = sea if (SEA_ON and h < sea) else h
        if hh > top_all:
            top_all = hh
    for segs in extras.values():
        for s in segs:
            if s[2] == BID_AIR:
                continue
            if s[1] > top_all:
                top_all = s[1]
    sec_lo = BASE_Y >> 4
    sec_hi = top_all >> 4
    secs = []
    hm = [0] * 256
    data = []
    for (lx, lz), h in cols.items():
        off = (lz << 4) | lx
        wx = (cx << 4) + lx
        wz = (cz << 4) + lz
        data.append((wx, wz, h, off))
        top = sea if (SEA_ON and h < sea) else h
        segs = extras.get(off)
        if segs:
            for s in segs:
                if s[2] == BID_AIR:
                    continue
                if s[1] > top:
                    top = s[1]
        hm[off] = min(511, top + 65)
    biome = BIOME.get((cx, cz), "minecraft:plains")
    for sy in range(sec_lo, sec_hi + 1):
        base = sy << 4
        top15 = base + 15
        ylo = base if base > BASE_Y else BASE_Y
        arr = bytearray(4096)
        mask = 0
        for (wx, wz, h, off) in data:
            top_bid, sub_bid = surf_pair(wx, wz, h)
            surface_y = sea if (SEA_ON and h < sea) else h
            yhi = surface_y if surface_y < top15 else top15
            if yhi >= ylo:
                start = ylo
                if ylo == BASE_Y and PLATFORM:
                    arr[off] = BID_FLOOR
                    mask |= 1 << BID_FLOOR
                    start = BASE_Y + 1
                s_end = h - 3
                if s_end > yhi:
                    s_end = yhi
                if fill_rows(arr, off, base, start, s_end, BID_BODY):
                    mask |= 1 << BID_BODY
                d0 = h - 2 if h - 2 > start else start
                d1 = h - 1
                if d1 > yhi:
                    d1 = yhi
                if fill_rows(arr, off, base, d0, d1, sub_bid):
                    mask |= 1 << sub_bid
                if start <= h <= yhi:
                    arr[off + ((h - base) << 8)] = top_bid
                    mask |= 1 << top_bid
                if SEA_ON and h < sea:
                    w0 = h + 1 if h + 1 > start else start
                    w1 = sea if sea < top15 else top15
                    if fill_rows(arr, off, base, w0, w1, BID_WATER):
                        mask |= 1 << BID_WATER
            segs = extras.get(off)
            if segs:
                for s in segs:
                    a = s[0] if s[0] > ylo else ylo
                    b = s[1] if s[1] < top15 else top15
                    if fill_rows(arr, off, base, a, b, s[2]):
                        mask |= 1 << s[2]
        if mask == 0:
            continue
        used = [0]
        for i in range(1, len(BLOCKS)):
            if (mask >> i) & 1:
                used.append(i)
        if len(used) == 1:
            continue
        pal = [BLOCKS[i] for i in used]
        bs = Cmp(palette=Lst([pal_entry(i) for i in used]))
        remap = [0] * len(BLOCKS)
        for k, bid in enumerate(used):
            remap[bid] = k
        bits = bits_for(len(pal))
        bs[1]["data"] = LArr(pack([remap[b] for b in arr], bits))
        secs.append(Cmp(Y=B(sy), block_states=bs,
                        biomes=Cmp(palette=Lst([Cmp(Name=Str(biome))]))))
    harr = LArr(pack(hm, 9))
    harr = LArr(pack(hm, 9))
    return Cmp(
        DataVersion=I(DVER), xPos=I(cx), yPos=I(SEC_MIN), zPos=I(cz),
        Status=Str("minecraft:full"), LastUpdate=L(0), InhabitedTime=L(0),
        isLightOn=B(0), sections=Lst(secs),
        block_entities=Lst(list(ents or []), T_CMP),
        PostProcessing=Lst([], T_SHORT),
        Heightmaps=Cmp(MOTION_BLOCKING=harr, MOTION_BLOCKING_NO_LEAVES=LArr(pack(hm, 9)),
                       OCEAN_FLOOR=LArr(pack(hm, 9)), WORLD_SURFACE=LArr(pack(hm, 9))),
        structures=Cmp(starts=Cmp(), references=Cmp()))


def _varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _state_name(bid):
    """方块 id → Sponge 调色板里的 blockstate 字符串（带 [属性]）。"""
    name = BLOCKS[bid]
    pr = PALETTE_PROPS.get(bid)
    if not pr:
        return name
    body = ",".join("%s=%s" % (k, v) for k, v in sorted(pr.items()))
    return "%s[%s]" % (name, body)


def export_to_schematic(world_dir, output_path, H=None, extras=None, margin=2):
    """
    导出 Sponge Schematic（.schem，v2），WorldEdit //schem load 和 Litematica 都能直接吃。
    传入 H / extras 时直接按内存数据导出；不传就回读 region 里的方块重建成同样的结构。
    """
    if H is None or extras is None:
        H2, ex2 = _read_world_blocks(world_dir)
        H = H2 if H is None else H
        extras = ex2 if extras is None else extras
    xs = [c[0] for c in extras]
    zs = [c[1] for c in extras]
    if not xs:
        raise ValueError("没有任何方块可导出，先生成一次世界")
    x0 = max(0, min(xs) - margin)
    x1 = min(MAP_W - 1, max(xs) + margin)
    z0 = max(0, min(zs) - margin)
    z1 = min(MAP_W - 1, max(zs) + margin)
    y1 = MIN_SURFACE
    for segs in extras.values():
        for sg in segs:
            if sg[2] != BID_AIR and sg[1] > y1:
                y1 = sg[1]
    y0 = min(min(r) for r in H) - 1
    if y1 < y0 + 1:
        y1 = y0 + 1
    w = x1 - x0 + 1
    h = y1 - y0 + 1
    d = z1 - z0 + 1
    palette = {"minecraft:air": 0}
    data = bytearray()
    for y in range(y0, y1 + 1):
        for z in range(z0, z1 + 1):
            for x in range(x0, x1 + 1):
                bid = -1
                segs = extras.get((x, z))
                if segs:
                    for sg in reversed(segs):
                        if sg[0] <= y <= sg[1]:
                            bid = sg[2]
                            break
                if bid is None or bid < 0:
                    state = "minecraft:air"
                else:
                    state = _state_name(bid)
                idx = palette.get(state)
                if idx is None:
                    idx = len(palette)
                    palette[state] = idx
                data += _varint(idx)
    root = Cmp(Schematic=Cmp(
        Version=I(2), DataVersion=I(DVER),
        Width=S(w), Height=S(h), Length=S(d),
        Offset=Cmp(x=I(0), y=I(0), z=I(0)),
        PaletteMax=I(len(palette)),
        Palette=(T_CMP, {k: I(v) for k, v in palette.items()}),
        BlockData=(T_BARR, bytes(data)),
        Metadata=Cmp(Name=Str(WORLD), Author=Str("mc-mapgen"),
                     Description=Str("OSM %s" % WORLD))))
    raw = gzip.compress(enc_root(*root), 6)
    out_path = os.path.abspath(output_path)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    with open(out_path, "wb") as f:
        f.write(raw)
    return {"path": out_path, "size": (w, h, d), "palette": len(palette),
            "bytes": len(raw)}


def _read_world_blocks(world_dir):
    """没有内存数据时，从 region 反解出「每列有哪些方块段」，供导出用。"""
    region_path = os.path.join(world_dir, "region", "r.0.0.mca")
    H = [[MIN_SURFACE] * MAP_W for _ in range(MAP_W)]
    extras = {}
    for idx, (data, ts) in read_region(region_path).items():
        cx = idx & 31
        cz = idx >> 5
        ch = dec_root(data, gunzip=False)
        for s in ch["sections"][1][1]:
            sy = s["Y"][1]
            pal = [p["Name"][1] for p in s["block_states"][1]["palette"][1][1]]
            if "data" in s["block_states"][1]:
                arr = unpack(s["block_states"][1]["data"][1], bits_for(len(pal)), 4096)
            else:
                arr = [0] * 4096
            for lz in range(16):
                for lx in range(16):
                    col = []
                    for yy in range(16):
                        nm = pal[arr[(((yy << 4) | lz) << 4) | lx]]
                        if nm == "minecraft:air":
                            continue
                        bid = NAME2BID.get(nm)
                        if bid is None:
                            continue
                        y = (sy << 4) + yy
                        if col and col[-1][1] == y - 1 and col[-1][2] == bid:
                            col[-1] = (col[-1][0], y, bid)
                        else:
                            col.append((y, y, bid))
                    if col:
                        extras[((cx << 4) | lx, (cz << 4) | lz)] = col
                        H[(cz << 4) | lz][(cx << 4) | lx] = col[0][0]
    return H, extras


def _chunk_job(job):
    """子进程里跑一单：只吃纯数据，不碰事件循环，也不改全局状态。"""
    cx, cz, cols, extras, ents = job
    return cx, cz, enc_root(*build_chunk(cx, cz, cols, extras, ents))


def build_chunks(jobs, workers=1, emit=None):
    """
    多进程编码区块。Linux/macOS 用 fork，子进程天然继承 SURF / BIOME / SEA_LEVEL，
    不需要把整张地图再腌一遍传过去。
    """
    if workers <= 1 or len(jobs) <= 2:
        out = []
        for j in jobs:
            cx, cz, payload = _chunk_job(j)
            out.append((cx, cz, payload))
        return out
    from concurrent.futures import ProcessPoolExecutor
    import multiprocessing as mp
    ctx = mp.get_context("fork")
    try:
        with ProcessPoolExecutor(max_workers=workers, mp_context=ctx) as ex:
            res = list(ex.map(_chunk_job, jobs, chunksize=4))
        _emit(emit, "[+] 并行编码完成：%d 个区块 / %d 进程" % (len(res), workers))
        return res
    except Exception as exc:
        _emit(emit, "[!] 并行失败（%s），回退串行编码" % type(exc).__name__)
        out = []
        for j in jobs:
            cx, cz, payload = _chunk_job(j)
            out.append((cx, cz, payload))
        return out


# ============================================================================
# region 文件读写（合并式：保留本次没覆盖的旧区块）
# ============================================================================
def read_region(path):
    out = {}
    if not os.path.exists(path):
        return out
    with open(path, "rb") as f:
        raw = f.read()
    if len(raw) < 8192:
        return out
    for i in range(1024):
        e = struct.unpack(">I", raw[i * 4:i * 4 + 4])[0]
        if e == 0:
            continue
        off = e >> 8
        pos = off * 4096
        if pos + 5 > len(raw):
            continue
        ln = struct.unpack(">I", raw[pos:pos + 4])[0]
        ct = raw[pos + 4]
        blob = raw[pos + 5:pos + 4 + ln]
        try:
            if ct == 2:
                data = zlib.decompress(blob)
            elif ct == 1:
                data = gzip.decompress(blob)
            else:
                data = blob
        except Exception:
            continue
        ts = struct.unpack(">I", raw[4096 + i * 4:4096 + i * 4 + 4])[0]
        out[i] = (data, ts)
    return out


class SaveWriteError(Exception):
    """存档写不进去（被游戏占用 / 没权限 / 磁盘满）时抛这个。"""


def write_region(path, entries):
    head = bytearray(8192)
    body = bytearray()
    sec = 2
    for idx in sorted(entries):
        data, ts = entries[idx]
        z = zlib.compress(data, 6)
        blob = struct.pack(">I", len(z) + 1) + bytes([2]) + z
        n = (len(blob) + 4095) // 4096
        blob += b"\x00" * (n * 4096 - len(blob))
        head[idx * 4:idx * 4 + 4] = struct.pack(">I", (sec << 8) | n)
        head[4096 + idx * 4:4096 + idx * 4 + 4] = struct.pack(">I", ts)
        body += blob
        sec += n
    try:
        with open(path, "wb") as f:
            f.write(bytes(head) + bytes(body))
    except PermissionError:
        raise SaveWriteError("无法写入存档目录，请检查 Minecraft 是否正在运行"
                             "锁定了文件，或换一个路径再试")
    except OSError as exc:
        raise SaveWriteError("无法写入存档目录（%s），请检查磁盘空间、"
                             "路径权限，或换一个路径再试" % exc)
    return len(head) + len(body)


def chunk_index(cx, cz):
    return (cx & 31) + ((cz & 31) << 5)


def existing_surface(path):
    """读出已有区块的 WORLD_SURFACE 高度，供 FIT_EXISTING 融合用。"""
    out = {}
    for idx, (data, ts) in read_region(path).items():
        try:
            ch = dec_root(data, gunzip=False)
            hmk = ch["Heightmaps"][1]
            if "WORLD_SURFACE" not in hmk:
                continue
            longs = hmk["WORLD_SURFACE"][1]
            if not longs:
                continue
            vals = unpack(longs, 9, 256)
            out[(int(ch["xPos"][1]), int(ch["zPos"][1]))] = [
                max(MIN_SURFACE, v - 65) for v in vals]
        except Exception:
            continue
    return out


# ============================================================================
# level.dat
# ============================================================================
def level_dat(spawn_x, spawn_y, spawn_z):
    def dim(t, s, b):
        return Cmp(type=Str(t), generator=Cmp(
            type=Str("minecraft:noise"), settings=Str(s),
            biome_source=Cmp(type=Str("minecraft:fixed"), biome=Str(b))))

    return Cmp(Data=Cmp(
        DataVersion=I(DVER),
        Version=Cmp(Id=I(DVER), Name=Str(VER), Series=Str("main"), Snapshot=B(0)),
        LevelName=Str(WORLD),
        Time=L(0), DayTime=L(0), LastPlayed=L(int(time.time() * 1000)), SizeOnDisk=L(0),
        GameType=I(1), hardcore=B(0), allowCommands=B(1), MapFeatures=B(1),
        Difficulty=B(2), DifficultyLocked=B(0),
        SpawnX=I(spawn_x), SpawnY=I(spawn_y), SpawnZ=I(spawn_z), SpawnAngle=F(0.0),
        clearWeatherTime=I(0), raining=B(0), rainTime=I(0), thundering=B(0), thunderTime=I(0),
        generatorName=Str("default"), generatorVersion=Str(""),
        BorderCenterX=D(MAP_W / 2.0), BorderCenterZ=D(MAP_W / 2.0), BorderSize=D(float(MAP_W)),
        BorderSizeLerpTime=L(0), BorderSizeLerpTarget=D(float(MAP_W)),
        BorderSafeZone=D(0.999999998), BorderDamagePerBlock=D(0.2),
        BorderWarningBlocks=D(5.0), BorderWarningTime=D(15.0),
        GameRules=Cmp(doDaylightCycle=Str("true"), doMobSpawning=Str("true"),
                      doTileDrops=Str("true"), keepInventory=Str("false"),
                      mobGriefing=Str("true"), randomTickSpeed=Str("3")),
        DataPacks=Cmp(Available=Lst([], T_STR), Selected=Lst([], T_STR)),
        CustomBossEvents=Cmp(),
        WorldGenSettings=Cmp(
            seed=L(SEED), generate_features=B(1), bonus_chest=B(0),
            dimensions=Cmp(**{
                "minecraft:overworld": dim("minecraft:overworld", "minecraft:overworld", "minecraft:plains"),
                "minecraft:the_nether": dim("minecraft:the_nether", "minecraft:nether", "minecraft:nether_wastes"),
                "minecraft:the_end": dim("minecraft:the_end", "minecraft:end", "minecraft:the_end")}))))


# ============================================================================
# 打包下载
# ============================================================================
def export_zip(world_dir, zip_path=None):
    """把整个存档目录压成 zip，解压后就是 world 文件夹，直接丢进 saves 可玩。"""
    world_dir = os.path.abspath(world_dir)
    base = os.path.basename(world_dir.rstrip(os.sep))
    if zip_path is None:
        zip_path = os.path.join(tempfile.gettempdir(), base + ".zip")
    os.makedirs(os.path.dirname(os.path.abspath(zip_path)) or ".", exist_ok=True)
    n = 0
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for root, dirs, files in os.walk(world_dir):
            for fn in sorted(files):
                fp = os.path.join(root, fn)
                arc = os.path.join(base, os.path.relpath(fp, world_dir))
                zf.write(fp, arc)
                n += 1
    return {"zip_path": zip_path, "zip_bytes": os.path.getsize(zip_path), "files": n}


# ============================================================================
# 自检
# ============================================================================
def verify_world(world_dir, H, extras, emit=None, max_report=20):
    """逐列回读 region 文件，跟内存里的期望值对比；返回结构化结果。"""
    region_path = os.path.join(world_dir, "region", "r.0.0.mca")
    if not os.path.exists(region_path):
        return {"ok": False, "problems": 1, "messages": ["region 文件不存在"]}
    with open(region_path, "rb") as f:
        raw = f.read()
    n_chunks = sum(1 for i in range(1024) if struct.unpack(">I", raw[i * 4:i * 4 + 4])[0] != 0)
    msgs = []
    bad = 0
    checked = 0
    wall_checked = 0
    glass_checked = 0

    def note(s):
        msgs.append(s)
        if len(msgs) <= max_report:
            _emit(emit, "  " + s)

    _emit(emit, "=== 自检 ===")
    _emit(emit, "区域文件 %d 字节，区块条目 %d" % (len(raw), n_chunks))
    for cx in range(MAP_W // 16):
        for cz in range(MAP_W // 16):
            idx = chunk_index(cx, cz)
            e = struct.unpack(">I", raw[idx * 4:idx * 4 + 4])[0]
            if e == 0:
                note("[!] 缺少区块 (%d,%d)" % (cx, cz))
                bad += 1
                continue
            pos = (e >> 8) * 4096
            ln = struct.unpack(">I", raw[pos:pos + 4])[0]
            data = zlib.decompress(raw[pos + 5:pos + 4 + ln])
            ch = dec_root(data, gunzip=False)
            if ch["Status"][1] not in ("minecraft:full", "full"):
                note("[!] 区块 (%d,%d) Status=%s" % (cx, cz, ch["Status"][1]))
                bad += 1
            grid = {}
            for s in ch["sections"][1][1]:
                sy = s["Y"][1]
                pal = [p["Name"][1] for p in s["block_states"][1]["palette"][1][1]]
                if "data" in s["block_states"][1]:
                    grid[sy] = (pal, unpack(s["block_states"][1]["data"][1],
                                            bits_for(len(pal)), 4096))
                else:
                    grid[sy] = (pal, None)
            deep = (cx + cz) % 3 == 0
            ymax_sec = max(grid) if grid else 0
            for lz in range(16):
                for lx in range(16):
                    wx = (cx << 4) | lx
                    wz = (cz << 4) | lz
                    h = H[wz][wx]
                    segs = extras.get((wx, wz))
                    want_top = h
                    if SEA_ON and h < SEA_LEVEL:
                        want_top = SEA_LEVEL
                    if segs:
                        for s in segs:
                            if s[2] == BID_AIR:
                                continue
                            if s[1] > want_top:
                                want_top = s[1]
                    checked += 1
                    top = None
                    for sy in range(ymax_sec, (BASE_Y >> 4) - 1, -1):
                        g = grid.get(sy)
                        if g is None:
                            continue
                        pal, arr = g
                        if arr is None:
                            if pal[0] != "minecraft:air":
                                top = (sy << 4) + 15
                                break
                            continue
                        bi = (lz << 4) | lx
                        for yy in range(15, -1, -1):
                            if pal[arr[((yy << 8) | bi)]] != "minecraft:air":
                                top = (sy << 4) + yy
                                break
                        if top is not None:
                            break
                    if top != want_top:
                        note("[!] (%d,%d) 顶面 %s != 期望 %d" % (wx, wz, top, want_top))
                        bad += 1
                        continue
                    if not deep:
                        continue
                    for y in range(BASE_Y, want_top + 1):
                        g = grid.get(y >> 4)
                        got = "minecraft:air"
                        if g is not None:
                            pal, arr = g
                            if arr is None:
                                got = pal[0]
                            else:
                                got = pal[arr[(((y & 15) << 4) | (lz & 15)) << 4 | lx]]
                        if segs:
                            want = None
                            for s in reversed(segs):
                                if s[0] <= y <= s[1]:
                                    want = BLOCKS[s[2]]
                                    break
                            if want is None:
                                want = terrain_block(wx, wz, y, h)
                            wall_checked += 1
                            if want == GLASS:
                                glass_checked += 1
                        else:
                            want = terrain_block(wx, wz, y, h)
                        if got != want:
                            note("[!] (%d,%d,%d) 实为 %s 期望 %s" % (wx, y, wz, got, want))
                            bad += 1
                            break

    ld = dec_root(open(os.path.join(world_dir, "level.dat"), "rb").read())["Data"][1]
    _emit(emit, "校验列 %d，墙体格 %d（其中玻璃 %d），问题 %d 处" % (
        checked, wall_checked, glass_checked, bad))
    _emit(emit, "level.dat DataVersion=%d Spawn=(%d,%d,%d) LevelName=%s" % (
        ld["DataVersion"][1], ld["SpawnX"][1], ld["SpawnY"][1], ld["SpawnZ"][1],
        ld["LevelName"][1]))
    return {"ok": bad == 0, "problems": bad, "checked": checked,
            "wall_cells": wall_checked, "glass_cells": glass_checked,
            "chunks": n_chunks, "spawn": (ld["SpawnX"][1], ld["SpawnY"][1], ld["SpawnZ"][1]),
            "messages": msgs}


# ============================================================================
# 对外主函数
# ============================================================================
def generate_world(bbox, save_path, status_callback,
                   map_size=100, heightmap_path=None, world_name=None,
                   use_osm=True, use_cache=True, fit_existing=False,
                   window_on=True, roof_on=True, platform_guard=True,
                   seed=None, osm_file="", cache_dir=None,
                   run_verify=True, road_on=True, water_on=True,
                   tree_on=True, roof_style="gable", make_zip=False,
                   dem=None, schematic=False, workers=None):
    """
    生成一个完整的 Minecraft Java 版存档。

    参数
    ----
    bbox : tuple
        (south, west, north, east)，即 (南纬, 西经, 北纬, 东经)，十进制度。
    save_path : str
        存档目录（就是 world 文件夹本身，例如 Saves/OSMWorld）。
        LevelName 默认取这个目录的 basename。
    status_callback : callable
        进度回调，签名 status_callback(message: str)。每推进一步调用一次。
    map_size : int
        方块地图边长（默认 100，内部会向上补到 16 的倍数）。
    heightmap_path : str
        灰度高度图路径。为空则找 save_path 同级的 heightmap.png，仍不存在就自动生成演示图。
    world_name : str
        存档显示名，默认用目录名。
    use_osm : bool
        是否拉取 OSM 建筑。
    use_cache : bool
        是否使用（并写入）按 bbox 隔离的本地缓存。
    fit_existing : bool
        是否开启 FIT_EXISTING 与旧地形融合。
    platform_guard : bool
        是否开启 PLATFORM 防虚空保底（基岩封底 + 写满整块地图）。
    seed : int
        世界种子，默认沿用模块常量 SEED。

    返回
    ----
    dict：包含 world_dir / level_name / chunks / buildings / spawn / bytes /
          heightmap / verify / elapsed / warnings 等字段。
    """
    if not (isinstance(bbox, (tuple, list)) and len(bbox) == 4):
        raise ValueError("bbox 必须是 (south, west, north, east) 四元组")
    south, west, north, east = [float(v) for v in bbox]
    if not (-90.0 <= south < north <= 90.0):
        raise ValueError("纬度不合法：需要 -90 <= south < north <= 90")
    if not (-180.0 <= west < east <= 180.0):
        raise ValueError("经度不合法：需要 -180 <= west < east <= 180")
    if int(map_size) < 16:
        raise ValueError("map_size 至少 16")
    try:
        import PIL
        del PIL
    except ImportError:
        raise RuntimeError("缺少 Pillow，请先执行：pip install Pillow")

    emit = status_callback
    t_start = time.time()
    warnings = []
    world_dir = os.path.abspath(str(save_path))
    level_name = str(world_name or os.path.basename(world_dir.rstrip(os.sep)) or "TestWorld")

    with _LOCK:
        snap = _snapshot()
        try:
            globals()["WORLD"] = level_name
            globals()["MAP_SIZE"] = int(map_size)
            globals()["MAP_W"] = ((int(map_size) + 15) // 16) * 16
            globals()["FIT_EXISTING"] = bool(fit_existing)
            globals()["WINDOW_ON"] = bool(window_on)
            globals()["ROOF_ON"] = bool(roof_on)
            globals()["PLATFORM"] = bool(platform_guard)
            globals()["ROAD_ON"] = bool(road_on)
            globals()["WATER_ON"] = bool(water_on)
            globals()["TREE_ON"] = bool(tree_on)
            globals()["PARKS_ON"] = bool(tree_on)
            globals()["ROOF_STYLE"] = str(roof_style)
            if workers is not None:
                globals()["WORKERS"] = max(1, int(workers))
            if seed is not None:
                globals()["SEED"] = int(seed)

            size = MAP_SIZE
            width = MAP_W
            _emit(emit, "[i] 目标存档：%s（显示名 %s）" % (world_dir, level_name))
            _emit(emit, "[i] bbox：south=%.6f west=%.6f north=%.6f east=%.6f" % (
                south, west, north, east))
            _emit(emit, "[i] 地图 %d x %d 方块，实际写入 %d x %d（补齐到 16 的倍数）" % (
                size, size, width, width))

            # ---------- 1. 地形 ----------
            parent = os.path.dirname(world_dir.rstrip(os.sep)) or "."
            os.makedirs(parent, exist_ok=True)
            if not heightmap_path:
                heightmap_path = os.path.join(parent, HEIGHTMAP)
            heightmap_path = os.path.abspath(heightmap_path)
            if not os.path.exists(heightmap_path):
                make_demo_heightmap(heightmap_path, size, emit)
            _emit(emit, "[>] 读取高程数据：%s" % heightmap_path)
            gray, is_dem = read_dem(heightmap_path, size)
            if gray is None:
                _emit(emit, "[!] 高程数据不可用，已回退到程序生成的缓坡地形")
                warnings.append("高程图损坏或格式不支持，已使用默认地形")
                gray = demo_grid(size)
                is_dem = False
            if dem is not None:
                is_dem = bool(dem)
            _emit(emit, "[+] 高程读取完成：%s，取值范围 %.1f ~ %.1f" % (
                "GeoTIFF 真实海拔" if is_dem else "灰度图",
                min(min(r) for r in gray), max(max(r) for r in gray)))
            if is_dem:
                _emit(emit, "[i] DEM 模式：海拔映射到 Y=%d ~ %d，关闭 taper 边缘收敛" % (
                    DEM_Y_MIN, DEM_Y_MAX))

            for d in ("", "region", "datapacks", "playerdata"):
                os.makedirs(os.path.join(world_dir, d), exist_ok=True)
            region_path = os.path.join(world_dir, "region", "r.0.0.mca")

            existing = {}
            if FIT_EXISTING:
                _emit(emit, "[>] FIT_EXISTING：读取已有区块的 WORLD_SURFACE 高度")
                existing = existing_surface(region_path)
                _emit(emit, "[+] FIT_EXISTING：可融合区块 %d 个" % len(existing))
            _emit(emit, "[>] 计算地表高度（防虚空夹取）")
            H = build_heights(gray, existing, dem=is_dem)
            _emit(emit, "[+] 地表高度完成：最低 %d，最高 %d" % (
                min(min(r) for r in H), max(max(r) for r in H)))
            if size > 200:
                _emit(emit, "[!] 当前地图尺寸过大（%d x %d 方块，%d 个区块），"
                            "可能消耗大量内存，建议先降到 200 以内试跑"
                      % (size, size, (size // 16 + 1) ** 2))
                warnings.append("地图尺寸 %d 超过 200，内存占用较高" % size)
            apply_edge(H)
            sea_now = resolve_sea(H)
            if sea_now is None:
                globals()["SEA_ON"] = False
                _emit(emit, "[!] 这片地形整体低于海平面，自动关闭灌水，"
                            "只保留 OSM 河湖水面")
                warnings.append("地形过低，已跳过海平面灌水")
            else:
                globals()["SEA_LEVEL"] = sea_now
            build_surface(H)
            sea_cells = 0
            for z in range(width):
                for x in range(width):
                    if SEA_ON and H[z][x] < SEA_LEVEL:
                        sea_cells += 1
            _emit(emit, "[+] 边缘风格 %s，海平面 Y=%d，水域 %d 格，地表材质与群系已就绪"
                  % (EDGE_STYLE, SEA_LEVEL, sea_cells))

            # ---------- 2. OSM 建筑 ----------
            extras = {}
            footprint = 0
            building_count = 0
            osm_elements = 0
            road_cells = 0
            water_cells = 0
            park_count = 0
            tree_count = 0
            binfo = {"windows": 0, "roofs": 0, "floors": 0, "stairs": 0, "used": 0}
            if use_osm and OSM_ENABLED:
                cache_dir = os.path.abspath(cache_dir or parent)
                os.makedirs(cache_dir, exist_ok=True)
                _emit(emit, "[>] 获取 OSM 数据（建筑 / 道路 / 水系 / 公园）")
                try:
                    elements = fetch_osm((south, west, north, east), emit,
                                         use_cache=use_cache, cache_dir=cache_dir,
                                         osm_file=osm_file)
                except OverpassError as exc:
                    _emit(emit, "[!] %s" % exc)
                    warnings.append(str(exc))
                    elements = []
                osm_elements = len(elements)
                if elements:
                    proj = Projector((south, west, north, east), size)
                    _emit(emit, "[i] 投影：1 方块 = %.2f 米（Web Mercator，中心纬度 %.4f）" % (
                        1.0 / proj.blocks_per_meter, (south + north) / 2.0))

                    items = parse_buildings(elements)
                    occupied = set()
                    for b in items:
                        bp = [proj(lon, lat) for lon, lat in b["ring"]]
                        occupied |= polygon_fill(bp)
                    occupied = {(x, z) for (x, z) in occupied
                                if 0 <= x < MAP_W and 0 <= z < MAP_W}
                    block_m = 1.0 / proj.blocks_per_meter
                    globals()["BLOCK_M"] = block_m
                    footprint = len(occupied)
                    _emit(emit, "[i] 建筑 %d 栋，占地 %d 格" % (len(items), len(occupied)))

                    ground = {}
                    water = parse_water(elements)
                    wet_cells = apply_water(ground, H, water, proj, emit, limit=width)
                    water_cells = len(wet_cells) + FALL_CELLS
                    fall_cells = FALL_CELLS

                    # 生态分区（landuse / natural）落到每格，再重算地表与群系
                    zones = parse_zones(elements)
                    apply_zones(zones, proj)
                    if ZONE:
                        build_surface(H)
                        _emit(emit, "[+] 生态分区：沙地 %d 格，森林 %d 格，农田 %d 格，"
                                    "居住 %d 格" % (
                                        sum(1 for v in ZONE.values() if v == "sand"),
                                        sum(1 for v in ZONE.values() if v == "forest"),
                                        sum(1 for v in ZONE.values() if v == "farmland"),
                                        sum(1 for v in ZONE.values() if v == "residential")))
                    roads = parse_roads(elements)
                    road_keys = apply_roads(ground, H, roads, proj, emit,
                                            limit=width, skip=wet_cells)
                    road_cells = len(road_keys)
                    parks = parse_parks(elements)
                    park_count = len(parks)
                    tree_count = apply_parks(extras, H, parks, proj, occupied, emit=emit)

                    extras, binfo = build_buildings(items, proj, H, extras,
                                                    ents=BLOCK_ENTITIES, emit=emit,
                                                    road_cells=wet_cells | road_keys,
                                                    seed=SEED)
                    building_count = binfo["used"]

                    # 地表层（水 / 路）与地上结构（楼 / 树）合并：
                    # 两者在 Y 上不重叠，拼起来即可，路面不会被墙体整列覆盖掉
                    for cell, segs in ground.items():
                        cur = extras.get(cell)
                        extras[cell] = list(cur) + list(segs) if cur else list(segs)
                    _emit(emit, "[i] 合并地表层：%d 格（水面 / 路面）" % len(ground))

                    rnd_s = random.Random((SEED or 0) ^ 0xA11E)
                    apply_street_props(extras, H, roads, proj, occupied,
                                       road_keys, rnd_s, emit)
                    poi_stats = apply_poi(extras, H, elements, proj, occupied,
                                          road_keys, rnd_s, emit)
                    if tree_on:
                        tree_count += street_trees(extras, H, roads, proj, occupied,
                                                   road_keys, rnd_s, emit)
                    subway = parse_subways(elements)
                    sub_cells, sub_st = build_subway(extras, H, subway, proj, emit)

                    if tree_on:
                        rnd_v = random.Random((SEED or 0) ^ 0x5EED)
                        veg = apply_vegetation(extras, H,
                                               set(occupied) | set(wet_cells) | set(road_keys),
                                               rnd_v)
                        ring = ring_trees(extras, H, rnd_v)
                        tree_count += veg + ring
                        _emit(emit, "[+] 植被 %d 丛，边缘云杉 %d 棵" % (veg, ring))
                else:
                    warnings.append("没有取到 OSM 数据，本次只有地形")
            else:
                _emit(emit, "[i] 已关闭 OSM，生纯地形")

            # ---------- 3. 写区块 ----------
            _emit(emit, "[>] 按区块切分数据")
            cols_by_chunk = {}
            extra_by_chunk = {}
            ent_by_chunk = {}
            for z in range(width):
                for x in range(width):
                    ck = (x >> 4, z >> 4)
                    cols_by_chunk.setdefault(ck, {})[(x & 15, z & 15)] = H[z][x]
                    seg = extras.get((x, z))
                    if seg is not None:
                        extra_by_chunk.setdefault(ck, {})[((z & 15) << 4) | (x & 15)] = seg
            for (ex, ez), info in BLOCK_ENTITIES.items():
                if not (0 <= ex < width and 0 <= ez < width):
                    continue
                ey = int(info.get("y", H[ez][ex] + 1))
                if "sign" in info:
                    txt = str(info["sign"])[:60]
                    msgs4 = [txt, "", "", ""]
                    ent_by_chunk.setdefault((ex >> 4, ez >> 4), []).append(Cmp(
                        id=Str("minecraft:oak_sign"), x=I(ex), y=I(ey), z=I(ez),
                        is_waxed=B(0),
                        front_text=Cmp(messages=Lst(
                            [Str(json.dumps({"text": t}, ensure_ascii=False))
                             for t in msgs4], T_STR)),
                        back_text=Cmp(messages=Lst(
                            [Str(json.dumps({"text": ""})) for _ in range(4)], T_STR))))
                    continue
                item_list = []
                for (slot, name, cnt) in info.get("items", []):
                    item_list.append(Cmp(Slot=B(slot), id=Str(name), Count=B(cnt)))
                ent_by_chunk.setdefault((ex >> 4, ez >> 4), []).append(Cmp(
                    id=Str("minecraft:chest"), x=I(ex), y=I(ey), z=I(ez),
                    Items=Lst(item_list, T_CMP)))
            if BLOCK_ENTITIES:
                _emit(emit, "[i] 方块实体：%d 个宝箱写入区块 NBT" % len(BLOCK_ENTITIES))

            entries = read_region(region_path)
            stale = len(entries)
            now = int(time.time())
            written = 0
            total_chunks = max(1, len(cols_by_chunk))
            _emit(emit, "[>] 编码并写入 %d 个区块" % total_chunks)
            jobs = [(cx, cz, cols, extra_by_chunk.get((cx, cz), {}),
                     ent_by_chunk.get((cx, cz), []))
                    for (cx, cz), cols in sorted(cols_by_chunk.items())]
            if WORKERS > 1 and len(jobs) > 4:
                _emit(emit, "[>] 并行编码 %d 个区块（%d 进程）" % (len(jobs), WORKERS))
                for (cx, cz, payload) in build_chunks(jobs, WORKERS, emit):
                    entries[chunk_index(cx, cz)] = (payload, now)
                    written += 1
                _emit(emit, "[>] 区块 %d/%d 完成" % (written, total_chunks))
            else:
                for i, j in enumerate(jobs):
                    cx, cz, payload = _chunk_job(j)
                    entries[chunk_index(cx, cz)] = (payload, now)
                    written += 1
                    _emit(emit, "[>] 区块 %d/%d 完成（chunk %d,%d）" % (
                        i + 1, total_chunks, cx, cz))
            try:
                nbytes = write_region(region_path, entries)
            except SaveWriteError as exc:
                _emit(emit, "[!] %s" % exc)
                raise
            _emit(emit, "[+] region 写入完成：%d 个新区块，文件共 %d 个区块条目，%d 字节" % (
                written, len(entries), nbytes))
            if stale > written:
                _emit(emit, "[i] 文件里原有 %d 个区块，本次只覆盖了 %d 个，其余保留" % (
                    stale, written))

            schem = None
            if schematic:
                try:
                    schem = export_to_schematic(world_dir,
                                                os.path.join(world_dir, "export.schem"),
                                                H, extras)
                    _emit(emit, "[+] 投影文件：%s（%d x %d x %d，%d 种方块，%.1f KB）" % (
                        schem["path"], schem["size"][0], schem["size"][1],
                        schem["size"][2], schem["palette"], schem["bytes"] / 1024.0))
                except Exception as exc:
                    _emit(emit, "[!] 投影导出失败：%s" % exc)
                    warnings.append("投影文件导出失败")

            preview = render_preview(H, os.path.join(world_dir, "preview.png"), extras)
            if preview:
                _emit(emit, "[+] 俯视预览图：%s" % preview)

            # ---------- 4. level.dat ----------
            sx, sz = width // 2, width // 2
            segs = extras.get((sx, sz))
            if segs:
                sy = max(s[1] for s in segs) + 1
            else:
                sy = H[sz][sx] + 1
            if platform_guard and sy < MIN_SURFACE + 1:
                sy = MIN_SURFACE + 1
            _emit(emit, "[>] 写入 level.dat")
            with open(os.path.join(world_dir, "level.dat"), "wb") as f:
                f.write(gzip.compress(enc_root(*level_dat(sx, sy, sz)), 6))
            _emit(emit, "[+] 出生点 (%d, %d, %d)" % (sx, sy, sz))

            # ---------- 5. 打包 ----------
            zip_info = None
            if make_zip:
                _emit(emit, "[>] 打包存档为 zip")
                zip_info = export_zip(world_dir, os.path.join(
                    tempfile.gettempdir(), level_name + ".zip"))
                _emit(emit, "[+] 打包完成：%s（%d 个文件，%.1f KB）" % (
                    zip_info["zip_path"], zip_info["files"],
                    zip_info["zip_bytes"] / 1024.0))

            # ---------- 6. 自检 ----------
            report = None
            if run_verify:
                _emit(emit, "[>] 开始自检（逐列回读 region 文件）")
                report = verify_world(world_dir, H, extras, emit)
                if not report["ok"]:
                    warnings.append("自检发现 %d 处问题" % report["problems"])

            elapsed = time.time() - t_start
            _emit(emit, "[+] 全部完成，用时 %.2fs，存档在 %s" % (elapsed, world_dir))
            return {
                "ok": report["ok"] if report else True,
                "world_dir": world_dir,
                "level_name": level_name,
                "bbox": (south, west, north, east),
                "map_size": size,
                "map_w": width,
                "chunks": written,
                "region_bytes": nbytes,
                "buildings": building_count,
                "roads": road_cells,
                "water": water_cells,
                "parks": park_count,
                "trees": tree_count,
                "floors": binfo.get("floors", 0),
                "stairs": binfo.get("stairs", 0),
                "windows": binfo.get("windows", 0),
                "doors": binfo.get("doors", 0),
                "decor": binfo.get("decor", 0),
                "chests": binfo.get("chests", 0),
                "signs": binfo.get("signs", 0),
                "roof_style": ROOF_STYLE,
                "dem": is_dem,
                "wall_columns": len(extras),
                "sea_level": SEA_LEVEL if SEA_ON else None,
                "edge": EDGE_STYLE,
                "biomes": len(set(BIOME.values())),
                "preview": preview,
                "schematic": schem["path"] if schem else None,
                "footprint": footprint,
                "floor_area": round(footprint * (BLOCK_M ** 2), 1),
                "road_area": round(road_cells * (BLOCK_M ** 2), 1),
                "osm_elements": osm_elements,
                "zip_path": zip_info["zip_path"] if zip_info else None,
                "zip_bytes": zip_info["zip_bytes"] if zip_info else 0,
                "spawn": (sx, sy, sz),
                "heightmap": heightmap_path,
                "verify": report,
                "elapsed": elapsed,
                "warnings": warnings,
            }
        finally:
            _restore(snap)


__all__ = ["generate_world", "verify_world", "export_zip", "read_dem",
           "Projector", "mercator", "make_demo_heightmap", "parse_buildings",
           "parse_roads", "parse_water", "parse_parks", "apply_roads",
           "apply_water", "apply_parks", "build_structure", "fetch_osm", "BLOCKS"]
