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

import gc
import gzip
import glob
import importlib.util
import json
import math
import os
import pickle
import random
import shutil
import socket
import struct
import tempfile
import threading
import traceback
import importlib
import urllib.parse
import urllib.request
import time
import xml.etree.ElementTree as ET
import zipfile
import zlib
import translation
from array import array
from concurrent.futures import ProcessPoolExecutor, wait, FIRST_COMPLETED
from contextlib import contextmanager
from io import BytesIO

try:
    import requests
except ImportError:
    requests = None

try:
    import psutil
except ImportError:
    psutil = None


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
BRIDGE_ON = True
METRO_ON = True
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
BIOME_ON = True
REGION_LAT = 0.0
ELEV_M = []
EDGE_STYLE = "ring"
EDGE_RING_W = 15
EDGE_RING_H = 30
EDGE_OCEAN_W = 20
SEA_FLOOR = 40
WORKERS = 1
MAX_WORKERS = 1
BLOCK_M = 1.0
PALETTE_OVERRIDES = {}
PALETTE_ROLE_OVERRIDES = {}
ENTITY_LIST = []
EDGE_OCEAN = False

# 流式与性能参数（大图默认启用；小图保持旧路径，方便兼容）
STREAM_MAP_THRESHOLD = 384
SPOOL_CACHE_LIMIT = 65536          # extras/ground 写盘前允许缓存的方块列数
STREAM_MEMORY_LIMIT_MB = 2048      # 流式落盘时 RSS 超过此值就强制 gc.collect()
SPOOL_FLUSH_CHUNKS = 64            # 每批刷盘涉及的区块数
CHUNK_BATCH = 16                   # ProcessPoolExecutor 的 chunksize
DATAPACK_ON = True
CREATE_ON = True
ROAD_MARKINGS_ON = True
FACADE_DETAIL_ON = True
LANDUSE_DETAIL_ON = True
SEAM_SMOOTH_ON = True


class SurfGrid:
    """按格存储地表/次表层材质，底层是 array('h')，比 dict 省数十倍内存。"""

    def __init__(self):
        self.w = 0
        self.top = array("h")
        self.sub = array("h")

    def reset(self, width, clear=True):
        width = int(width)
        if clear or width != self.w:
            n = max(0, width * width)
            self.w = width
            self.top = array("h", [-1]) * n
            self.sub = array("h", [-1]) * n
        return self

    def _idx(self, x, z):
        return z * self.w + x

    def _check(self):
        if self.w <= 0:
            self.reset(MAP_W)

    def get(self, key, default=None):
        self._check()
        x, z = key
        if not (0 <= x < self.w and 0 <= z < self.w):
            return default
        i = self._idx(x, z)
        t = self.top[i]
        if t < 0:
            return default
        return (t, self.sub[i])

    def __getitem__(self, key):
        val = self.get(key)
        if val is None:
            raise KeyError(key)
        return val

    def __setitem__(self, key, value):
        self._check()
        x, z = key
        if not (0 <= x < self.w and 0 <= z < self.w):
            return
        i = self._idx(x, z)
        self.top[i] = int(value[0])
        self.sub[i] = int(value[1])

    def __contains__(self, key):
        return self.get(key) is not None

    def __len__(self):
        return sum(1 for v in self.top if v >= 0)

    def clear(self):
        self.reset(self.w, clear=True)

    def items(self):
        self._check()
        for z in range(self.w):
            for x in range(self.w):
                val = self.get((x, z))
                if val is not None:
                    yield (x, z), val

    def values(self):
        for _k, v in self.items():
            yield v


class ZoneGrid:
    """landuse 分区标签，1 字节/格；values() 兼容旧的 dict 统计代码。"""

    CODES = {0: None, 1: "sand", 2: "forest", 3: "farmland", 4: "residential"}
    NAMES = {v: k for k, v in CODES.items()}

    def __init__(self):
        self.w = 0
        self.data = array("b")

    def reset(self, width, clear=True):
        width = int(width)
        if clear or width != self.w:
            self.w = width
            self.data = array("b", [0]) * max(0, width * width)
        return self

    def _check(self):
        if self.w <= 0:
            self.reset(MAP_W)

    def get(self, key, default=None):
        self._check()
        x, z = key
        if not (0 <= x < self.w and 0 <= z < self.w):
            return default
        code = self.data[z * self.w + x]
        return self.CODES.get(code, default)

    def setdefault(self, key, value):
        self._check()
        x, z = key
        if not (0 <= x < self.w and 0 <= z < self.w):
            return value
        code = self.NAMES.get(value, 0)
        i = z * self.w + x
        if self.data[i] == 0:
            self.data[i] = code
        return self.CODES.get(self.data[i], value)

    def __setitem__(self, key, value):
        self._check()
        x, z = key
        if not (0 <= x < self.w and 0 <= z < self.w):
            return
        self.data[z * self.w + x] = self.NAMES.get(value, 0)

    def __getitem__(self, key):
        val = self.get(key)
        if val is None:
            raise KeyError(key)
        return val

    def __contains__(self, key):
        return self.get(key) is not None

    def __len__(self):
        return sum(1 for v in self.data if v != 0)

    def clear(self):
        self.reset(self.w, clear=True)

    def values(self):
        self._check()
        for code in self.data:
            name = self.CODES.get(code)
            if name:
                yield name

    def items(self):
        self._check()
        for z in range(self.w):
            for x in range(self.w):
                name = self.CODES.get(self.data[z * self.w + x])
                if name:
                    yield (x, z), name


SURF = SurfGrid()
BIOME = {}
ZONE = ZoneGrid()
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
    ZONE.reset(MAP_W)
    for key in ("sand", "forest", "farmland", "residential"):
        for ring in zones.get(key, []):
            pts = [proj(lon, lat) for lon, lat in ring]
            for (x, z) in polygon_fill(pts):
                if 0 <= x < MAP_W and 0 <= z < MAP_W:
                    ZONE.setdefault((x, z), key)


def elevation_at(x, z, fallback=0.0):
    """取该列的真实海拔（DEM）或退化海拔；越界返回 fallback。"""
    try:
        return float(ELEV_M[z][x])
    except Exception:
        return float(fallback)


def climate_at(x, z, h):
    """返回 (是否寒带, 是否热带, 是否高海拔, 真实海拔)。"""
    elev = elevation_at(x, z, (h - SEA_LEVEL) * 8.0 if SEA_LEVEL else h)
    lat = abs(float(REGION_LAT or 0.0))
    high = elev > 1500.0
    cold = high or lat >= 55.0 or h >= SNOW_LINE
    tropical = (not high) and lat < 23.5 and elev < 1200.0 and h < SNOW_LINE
    return cold, tropical, high, elev


def biome_tree_kind(x, z, rnd=None):
    """按区块群系给树型：寒带云杉、热带丛林、温带橡树/白桦混交。"""
    b = BIOME.get((x >> 4, z >> 4), "")
    if "snow" in b:
        return "spruce"
    if "jungle" in b:
        return "jungle"
    if "birch" in b:
        return "birch"
    if abs(float(REGION_LAT or 0.0)) < 23.5:
        return "jungle"
    if rnd is not None and rnd.random() < 0.28:
        return "birch"
    return "oak"


def build_surface(H):
    """按真实纬度 + DEM 海拔 + 高度 + 生态分区决定地表与区块群系。"""
    SURF.reset(MAP_W)
    BIOME.clear()
    for z in range(MAP_W):
        for x in range(MAP_W):
            h = H[z][x]
            zone = ZONE.get((x, z))
            cold, tropical, high, elev = climate_at(x, z, h)
            if SEA_ON and h <= SEA_LEVEL + BEACH_BAND:
                SURF[(x, z)] = (BID_SAND, BID_SAND)
            elif zone == "sand":
                SURF[(x, z)] = (BID_SAND, BID_SAND)
            elif BIOME_ON and cold:
                if high and elev > 2200.0:
                    SURF[(x, z)] = (BID_PACKED_ICE, BID_SNOW)
                else:
                    SURF[(x, z)] = (BID_SNOW, BID_DIRT)
            elif BIOME_ON and tropical:
                red = ((x * 73856093) ^ (z * 19349663)) % 7 < 2
                SURF[(x, z)] = ((BID_RED_SAND if red else BID_SAND), BID_SAND)
            elif h >= SNOW_LINE:
                SURF[(x, z)] = (BID_SNOW, BID_DIRT)
            elif h >= ROCK_LINE:
                SURF[(x, z)] = (BID_BODY, BID_BODY)
            elif zone == "farmland":
                SURF[(x, z)] = (BID_FARMLAND, BID_DIRT)
            else:
                SURF[(x, z)] = (BID_GRASS, BID_DIRT)

    for cz in range(0, MAP_W, 16):
        for cx in range(0, MAP_W, 16):
            water = sand = snow = grass = forest = farm = 0
            cold_chunk = tropical_chunk = 0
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
                    cold, tropical, _high, _elev = climate_at(x, z, h)
                    cold_chunk += 1 if cold else 0
                    tropical_chunk += 1 if tropical else 0
                    if top in (BID_SAND, BID_RED_SAND):
                        sand += 1
                    elif top in (BID_SNOW, BID_PACKED_ICE):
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
            elif BIOME_ON and cold_chunk * 100 >= total * 45:
                if forest * 100 >= total * 35:
                    name = "minecraft:snowy_taiga"
                else:
                    name = "minecraft:snowy_plains"
            elif BIOME_ON and tropical_chunk * 100 >= total * 45:
                name = "minecraft:desert" if sand * 100 >= total * 40 else "minecraft:jungle"
            elif sand * 100 >= total * 45:
                name = "minecraft:beach"
            elif snow * 100 >= total * 45:
                name = "minecraft:snowy_plains"
            elif forest * 100 >= total * 40:
                name = "minecraft:birch_forest" if ((cx + cz) // 16) % 3 == 0 else "minecraft:forest"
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


def apply_landuse_details(extras, H, occupied, road_cells, wet_cells, rnd,
                          extra_trees=True):
    """
    landuse 的精细化覆盖：
      - farmland：在耕地上种成熟小麦；
      - forest：在森林分区额外密植树木；
      - residential：空地铺草并生成矮灌木/花丛。
    只在没有被建筑、道路、水面占用的格子上动手。
    """
    if not LANDUSE_DETAIL_ON:
        return {"wheat": 0, "forest_trees": 0, "bushes": 0}
    blocked = set(occupied or ()) | set(road_cells or ()) | set(wet_cells or ())
    wheat = forest_trees = bushes = 0
    # ZONE.items() 只遍历已标记的格，不会为 2048 大图构造额外 dict
    for (x, z), zone in ZONE.items():
        if (x, z) in blocked or (x, z) in extras:
            continue
        if SEA_ON and H[z][x] < SEA_LEVEL:
            continue
        h = H[z][x]
        if zone == "farmland":
            if SURF.get((x, z), (BID_GRASS, BID_DIRT))[0] != BID_FARMLAND:
                continue
            if rnd.random() < 0.78:
                add_seg(extras, (x, z), (h + 1, h + 1, BID_WHEAT))
                wheat += 1
        elif zone == "forest":
            if not extra_trees:
                continue
            # 每 4 格抽样，避免百万级森林格把生成时间拖垮
            if (x * 31 + z * 17) % 4:
                continue
            if rnd.random() > 0.22:
                continue
            kind = biome_tree_kind(x, z, rnd)
            if tree_segments(extras, H, x, z, rnd, kind=kind):
                forest_trees += 1
        elif zone == "residential":
            top = SURF.get((x, z), (BID_GRASS, BID_DIRT))[0]
            if top != BID_GRASS:
                continue
            r = rnd.random()
            if r < 0.16:
                add_seg(extras, (x, z), (h + 1, h + 1, BID_SHORT_GRASS))
                bushes += 1
            elif r < 0.20:
                add_seg(extras, (x, z), (h + 1, h + 1, BID_BUSH))
                bushes += 1
    return {"wheat": wheat, "forest_trees": forest_trees, "bushes": bushes}


def _merge_ground_into_extras(extras, ground):
    """把地表水/路层合并进建筑 extras；对 ChunkSpool 按区块遍历，避免全量 dict。"""
    if isinstance(extras, dict) and isinstance(ground, dict):
        for cell, segs in ground.items():
            cur = extras.get(cell)
            extras[cell] = list(cur) + list(segs) if cur else list(segs)
        return len(ground)
    count = 0
    width = MAP_W
    for cz in range(0, width, 16):
        for cx in range(0, width, 16):
            ck = (cx >> 4, cz >> 4)
            if hasattr(ground, "chunk_items"):
                items = ground.chunk_items(*ck)
            else:
                items = {k: v for k, v in (ground or {}).items()
                         if (k[0] >> 4, k[1] >> 4) == ck}
            for cell, segs in items.items():
                cur = extras.get(cell)
                extras[cell] = list(cur) + list(segs) if cur else list(segs)
                count += 1
    return count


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
            if top in (BID_SAND, BID_RED_SAND):
                base = (200, 190, 140) if top == BID_SAND else (186, 112, 68)
            elif top == BID_SNOW:
                base = (238, 244, 250)
            elif top == BID_PACKED_ICE:
                base = (174, 220, 240)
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


def render_height_preview(H, path, size=256):
    """
    纯高度灰度图：越高越白，ImageDraw 逐点绘制。
    用于 preview.png / GUI 动态切片，不掺任何材质颜色。
    """
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    size = max(32, int(size))
    img = Image.new("L", (size, size), 0)
    draw = ImageDraw.Draw(img)
    hmin = min(min(r) for r in H)
    hmax = max(max(r) for r in H)
    span = max(1, hmax - hmin)
    for py in range(size):
        z = min(MAP_SIZE - 1, int(py * MAP_SIZE / float(size)))
        row = H[z]
        for px in range(size):
            x = min(MAP_SIZE - 1, int(px * MAP_SIZE / float(size)))
            shade = int(255 * (row[x] - hmin) / float(span))
            draw.point((px, py), fill=max(0, min(255, shade)))
    img.save(path)
    return path


def _write_progress_preview(H, path, extras=None, size=256):
    """原子写一张低分辨率灰度进度图，GUI 轮询读取时不会读到半张 PNG。"""
    if not path:
        return None
    tmp = path + ".tmp.png"
    try:
        render_height_preview(H, tmp, size)
        os.replace(tmp, path)
        return path
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return None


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


_SNAPSHOT_NAMES = ("WORKERS", "MAX_WORKERS", "BLOCK_M", "FALL_CELLS",
                   "PALETTE_OVERRIDES", "PALETTE_ROLE_OVERRIDES", "ENTITY_LIST",
                   "MAP_SIZE", "MAP_W", "FIT_EXISTING", "FIT_RADIUS", "EDGE_MODE",
                   "TAPER", "BLEND_TARGET_Y", "PLATFORM", "WINDOW_ON", "WINDOW_SPACING",
                   "WINDOW_HEIGHT", "MIN_WALL_FOR_WINDOW", "ROOF_ON", "SEED", "WORLD",
                   "ROAD_ON", "BRIDGE_ON", "METRO_ON", "WATER_ON", "TREE_ON", "PARKS_ON", "WATER_DEPTH",
                   "ROOF_STYLE", "ROOF_RISE_MAX", "ROOF_FLIP", "FLOOR_ON",
                   "FLOOR_STEP", "FLOOR_MIN_HEIGHT", "DEM_Y_MIN", "DEM_Y_MAX",
                   "ROAD_WIDTH_MAIN", "ROAD_WIDTH_WALK", "RIVER_WIDTH", "GABLE_TYPES",
                   "ROOF_GABLE_MAX_HEIGHT", "DECOR_ON", "TALL_ROOF_HEIGHT",
                   "SEA_LEVEL", "BEACH_BAND", "VEG_CHANCE", "EDGE_STYLE",
                   "EDGE_RING_W", "EDGE_RING_H", "EDGE_OCEAN", "EDGE_OCEAN_W",
                   "BIOME_ON", "REGION_LAT", "ELEV_M", "DATAPACK_ON", "CREATE_ON",
                   "ROAD_MARKINGS_ON", "FACADE_DETAIL_ON", "LANDUSE_DETAIL_ON",
                   "SEAM_SMOOTH_ON", "STREAM_MAP_THRESHOLD")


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
RED_SAND_BLOCK = "minecraft:red_sand"
SNOW_BLOCK = "minecraft:snow_block"
PACKED_ICE_BLOCK = "minecraft:packed_ice"
SHORT_GRASS = "minecraft:short_grass"
POPPY = "minecraft:poppy"
DANDELION = "minecraft:dandelion"
SPRUCE_LOG = "minecraft:spruce_log"
SPRUCE_LEAF = "minecraft:spruce_leaves"
JUNGLE_LOG = "minecraft:jungle_log"
JUNGLE_LEAF = "minecraft:jungle_leaves"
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
END_ROD_BLOCK = "minecraft:end_rod"
TORCH_BLOCK = "minecraft:torch"
BARS_BLOCK = "minecraft:iron_bars"
BLACK_CONCRETE_BLOCK = "minecraft:black_concrete"
BED_BLOCK = "minecraft:red_bed"
GOLD_BLOCK = "minecraft:gold_block"
RAIL_BLOCK = "minecraft:rail"
SLIME_BLOCK = "minecraft:slime_block"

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

# ---- 红石交通 / POI（后追加，保持旧 id 不变）----
BID_REPEATER = _add_block("minecraft:repeater", {
    "facing": "north", "delay": "2", "locked": "false", "powered": "false"})
BID_REDSTONE_TORCH = _add_block("minecraft:redstone_torch", {"lit": "true"})
BID_REDSTONE_WIRE = _add_block("minecraft:redstone_wire", {"power": "0"})
BID_POWERED_RAIL = _add_block("minecraft:powered_rail", {
    "shape": "north_south", "powered": "true", "waterlogged": "false"})
BID_QUARTZ_STAIR = _add_block("minecraft:quartz_stairs", {
    "facing": "south", "half": "bottom", "shape": "straight"})
BID_QUARTZ_SLAB = _add_block("minecraft:quartz_slab", {
    "type": "bottom", "waterlogged": "false"})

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

# ---- 气候 / 夜间照明（后追加，保持旧 id 不变）----
BID_RED_SAND = _add_block(RED_SAND_BLOCK)
BID_PACKED_ICE = _add_block(PACKED_ICE_BLOCK)
BID_JUNGLE_LOG = _add_block(JUNGLE_LOG, {"axis": "y"})
BID_JUNGLE_LEAF = _add_block(JUNGLE_LEAF, {"persistent": "true"})
BID_TORCH = _add_block(TORCH_BLOCK)
BID_END_ROD = _add_block(END_ROD_BLOCK, {"facing": "up"})

# ---- 本轮新增：道路标线 / 农业 / 灌木 / Create 静态工厂（保持旧 id 不变）----
BID_YELLOW = _add_block("minecraft:yellow_concrete")
BID_FARMLAND = _add_block("minecraft:farmland", {"moisture": "7"})
BID_WHEAT = _add_block("minecraft:wheat", {"age": "7"})
BID_BUSH = _add_block("minecraft:azalea_leaves", {"persistent": "true"})
BID_CREATE_CASING = _add_block("create:andesite_casing")
BID_CREATE_SHAFT_Y = _add_block("create:shaft", {"axis": "y"})
BID_CREATE_SHAFT_X = _add_block("create:shaft", {"axis": "x"})
BID_CREATE_SHAFT_Z = _add_block("create:shaft", {"axis": "z"})
BID_CREATE_COGWHEEL_Y = _add_block("create:cogwheel", {"axis": "y"})
BID_CREATE_COGWHEEL_X = _add_block("create:cogwheel", {"axis": "x"})
BID_CREATE_COGWHEEL_Z = _add_block("create:cogwheel", {"axis": "z"})
BID_CREATE_LARGE_GEAR_Y = _add_block("create:large_cogwheel", {"axis": "y"})
BID_CREATE_PRESS = _add_block("create:mechanical_press", {"facing": "north"})
BID_CREATE_DEPOT = _add_block("create:depot")
BID_SLIME = _add_block(SLIME_BLOCK)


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


def build_heights(gray, existing, dem=False, low_memory=False):
    """
    高程映射成 Y，并做三件保底：
    1. FIT_EXISTING 时按距离权重跟旧地形融合；
    2. 灰度模式用 taper 把边缘收敛到 BLEND_TARGET_Y，避免一刀切的地形墙；
    3. DEM 模式按真实海拔线性映射到 DEM_Y_MIN ~ DEM_Y_MAX。
    最后统一夹到 [MIN_SURFACE, Y_MAX-8]。
    """
    if low_memory:
        H = [array("h", [MIN_SURFACE]) * MAP_W for _ in range(MAP_W)]
    else:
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


def smooth_fit_seams(H, existing, radius=None):
    """
    FIT_EXISTING 的接缝二次校正：
      1. 找出旧区块朝向新区域的 4 条边界；
      2. 从旧边界高度向新区域做线性插值，半径 FIT_RADIUS；
      3. 再做一次邻格坡度限制，保证不会出现垂直悬崖。
    这一步只改新区域，不碰旧区块内部，玩家已有建筑仍然安全。
    """
    if not FIT_EXISTING or not existing:
        return 0
    radius = max(2, int(radius or FIT_RADIUS))
    width = MAP_W
    old_chunks = set(existing)
    acc = {}
    for (cx, cz), vals in existing.items():
        if not vals or len(vals) < 256:
            continue
        bx, bz = cx << 4, cz << 4
        edges = []
        if (cx, cz - 1) not in old_chunks:
            edges.append(((0, -1), [(bx + i, bz, vals[i]) for i in range(16)]))
        if (cx, cz + 1) not in old_chunks:
            edges.append(((0, 1), [(bx + i, bz + 15, vals[15 * 16 + i]) for i in range(16)]))
        if (cx - 1, cz) not in old_chunks:
            edges.append(((-1, 0), [(bx, bz + i, vals[i * 16]) for i in range(16)]))
        if (cx + 1, cz) not in old_chunks:
            edges.append(((1, 0), [(bx + 15, bz + i, vals[i * 16 + 15]) for i in range(16)]))
        for (nx, nz), cells in edges:
            for (x, z, old_h) in cells:
                for d in range(1, radius + 1):
                    tx, tz = x + nx * d, z + nz * d
                    if not (0 <= tx < width and 0 <= tz < width):
                        break
                    if (tx >> 4, tz >> 4) in old_chunks:
                        continue
                    fresh = H[tz][tx]
                    w = d / float(radius)
                    target = int(round(old_h * (1.0 - w) + fresh * w))
                    key = (tx, tz)
                    if key not in acc:
                        acc[key] = [target, 1]
                    else:
                        acc[key][0] += target
                        acc[key][1] += 1
    for (x, z), (total, n) in acc.items():
        H[z][x] = max(MIN_SURFACE, min(Y_MAX - 8, int(round(total / float(n)))))
    # 接缝带内限制相邻高差，避免线性插值遇到陡峭原始高度时产生台阶墙
    touched = set(acc)
    for _ in range(3):
        changed = 0
        for (x, z) in touched:
            h = H[z][x]
            for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nx, nz = x + dx, z + dz
                if not (0 <= nx < width and 0 <= nz < width):
                    continue
                nh = H[nz][nx]
                if h - nh > 2:
                    h = nh + 2
                elif nh - h > 2:
                    h = nh - 2
            if h != H[z][x]:
                H[z][x] = max(MIN_SURFACE, min(Y_MAX - 8, h))
                changed += 1
        if not changed:
            break
    return len(acc)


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
            'way["man_made"="works"](%s);relation["man_made"="works"](%s);'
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
                             b, b, b, b, b, b, b, b))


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


def _strip_xml_ns(tag):
    return str(tag).rsplit("}", 1)[-1]


def _parse_osm_xml(path, emit=None):
    """把 .osm / .xml 解析成 Overpass 风格的 node / way / relation 元素。"""
    tree = ET.parse(path)
    root = tree.getroot()
    nodes = {}
    raw_ways = []
    raw_relations = []
    for el in list(root):
        kind = _strip_xml_ns(el.tag)
        if kind == "node":
            try:
                lon, lat = float(el.attrib["lon"]), float(el.attrib["lat"])
            except (KeyError, TypeError, ValueError):
                continue
            tags = {_strip_xml_ns(t.attrib.get("k", "")): t.attrib.get("v", "")
                    for t in list(el) if _strip_xml_ns(t.tag) == "tag"}
            nodes[el.attrib.get("id")] = {"type": "node", "id": el.attrib.get("id"),
                                          "lon": lon, "lat": lat, "tags": tags}
        elif kind == "way":
            refs = []
            tags = {}
            for child in list(el):
                ck = _strip_xml_ns(child.tag)
                if ck == "nd":
                    refs.append(child.attrib.get("ref"))
                elif ck == "tag":
                    tags[_strip_xml_ns(child.attrib.get("k", ""))] = child.attrib.get("v", "")
            raw_ways.append((el.attrib.get("id"), refs, tags))
        elif kind == "relation":
            members = []
            tags = {}
            for child in list(el):
                ck = _strip_xml_ns(child.tag)
                if ck == "member":
                    members.append({"type": child.attrib.get("type"),
                                    "ref": child.attrib.get("ref"),
                                    "role": child.attrib.get("role")})
                elif ck == "tag":
                    tags[_strip_xml_ns(child.attrib.get("k", ""))] = child.attrib.get("v", "")
            raw_relations.append((el.attrib.get("id"), members, tags))
    ways = {}
    for wid, refs, tags in raw_ways:
        geom = []
        for ref in refs:
            node = nodes.get(str(ref))
            if node:
                geom.append({"lon": node["lon"], "lat": node["lat"]})
        ways[str(wid)] = {"type": "way", "id": wid, "tags": tags, "geometry": geom}
    relations = []
    for rid, members, tags in raw_relations:
        out_members = []
        for m in members:
            mm = dict(m)
            if m.get("type") == "way":
                way = ways.get(str(m.get("ref")))
                if way:
                    mm["geometry"] = way["geometry"]
            out_members.append(mm)
        relations.append({"type": "relation", "id": rid, "tags": tags,
                          "members": out_members})
    elements = list(nodes.values()) + list(ways.values()) + relations
    _emit(emit, "[i] 解析 OSM XML：%d 个 node / %d 个 way / %d 个 relation" % (
        len(nodes), len(ways), len(relations)))
    return elements



# ============================================================================
# OSM PBF（.osm.pbf）纯 Python 解析
# ============================================================================
# PBF 是 protobuf 的 FileBlock 序列，不依赖 osmium / pyrosm。这样 Windows
# 用户不需要编译 C++ 扩展，也能直接吃 Geofabrik 下载的 .osm.pbf。
# 只解析 node / way / relation 三类几何数据；changeset 等元数据跳过。

def _pb_varint(data, pos):
    """读取一个 protobuf varint，返回 (无符号值, 新位置)。"""
    value = 0
    shift = 0
    n = len(data)
    while pos < n:
        b = data[pos]
        pos += 1
        value |= (b & 0x7f) << shift
        if not (b & 0x80):
            break
        shift += 7
        if shift > 70:
            raise ValueError("protobuf varint 过长")
    return value, pos


def _pb_fields(data):
    """逐个产出 (field_number, wire_type, value)。

    wire 0 -> int；wire 2 -> bytes；wire 5 -> 4 字节；wire 1 -> 8 字节。
    对未知 wire 直接停止，避免损坏文件把解析器拖入死循环。
    """
    pos = 0
    n = len(data)
    while pos < n:
        key, pos = _pb_varint(data, pos)
        field = key >> 3
        wire = key & 7
        if field <= 0:
            break
        if wire == 0:
            value, pos = _pb_varint(data, pos)
        elif wire == 2:
            length, pos = _pb_varint(data, pos)
            if length < 0 or pos + length > n:
                break
            value = data[pos:pos + length]
            pos += length
        elif wire == 5:
            if pos + 4 > n:
                break
            value = data[pos:pos + 4]
            pos += 4
        elif wire == 1:
            if pos + 8 > n:
                break
            value = data[pos:pos + 8]
            pos += 8
        else:
            break
        yield field, wire, value


def _pb_packed(data):
    """解 packed varint（字段值本身就是一串 varint，不是嵌套 message）。"""
    out = []
    pos = 0
    while pos < len(data):
        v, pos = _pb_varint(data, pos)
        out.append(v)
    return out


def _pb_ints(data):
    """读取 repeated varint 字段，兼容 packed 与逐项写入两种编码。"""
    out = []
    for _field, wire, value in _pb_fields(data):
        if wire == 0:
            out.append(value)
        elif wire == 2:
            out.extend(_pb_packed(value))
    return out


def _pb_zigzag(value):
    return (value >> 1) ^ -(value & 1)


def _pb_int64(value):
    """int64 的 varint 是二进制补码，不是 zigzag。"""
    return value - (1 << 64) if value >= (1 << 63) else value


def _pb_stringtable(data):
    strings = []
    for field, wire, value in _pb_fields(data):
        if field == 1 and wire == 2:
            strings.append(value.decode("utf-8", "replace"))
    return strings


def _pbf_tags(fields, strings):
    keys = []
    vals = []
    for field, wire, value in fields:
        if field == 2:
            if wire == 0:
                keys.append(value)
            elif wire == 2:
                keys.extend(_pb_packed(value))
        elif field == 3:
            if wire == 0:
                vals.append(value)
            elif wire == 2:
                vals.extend(_pb_packed(value))
    tags = {}
    for i, key in enumerate(keys):
        if i >= len(vals):
            break
        if 0 <= key < len(strings) and 0 <= vals[i] < len(strings):
            k = strings[key]
            if k:
                tags[k] = strings[vals[i]]
    return tags


def _pbf_node(data, strings, granularity, lat_offset, lon_offset):
    fields = list(_pb_fields(data))
    node_id = 0
    lat_raw = 0
    lon_raw = 0
    for field, wire, value in fields:
        if field == 1 and wire == 0:
            node_id = _pb_zigzag(value)
        elif field == 8 and wire == 0:
            lat_raw = _pb_zigzag(value)
        elif field == 9 and wire == 0:
            lon_raw = _pb_zigzag(value)
    lat = (lat_offset + granularity * lat_raw) * 1e-9
    lon = (lon_offset + granularity * lon_raw) * 1e-9
    return {"type": "node", "id": node_id, "lat": lat, "lon": lon,
            "tags": _pbf_tags(fields, strings)}


def _pbf_dense(data, strings, granularity, lat_offset, lon_offset):
    fields = list(_pb_fields(data))
    ids, lats, lons, keys_vals = [], [], [], []
    for field, wire, value in fields:
        if field == 1:
            if wire == 0:
                ids.append(value)
            elif wire == 2:
                ids.extend(_pb_packed(value))
        elif field == 8:
            if wire == 0:
                lats.append(value)
            elif wire == 2:
                lats.extend(_pb_packed(value))
        elif field == 9:
            if wire == 0:
                lons.append(value)
            elif wire == 2:
                lons.extend(_pb_packed(value))
        elif field == 10:
            if wire == 0:
                keys_vals.append(value)
            elif wire == 2:
                keys_vals.extend(_pb_packed(value))
    nodes = []
    cur_id = 0
    cur_lat = 0
    cur_lon = 0
    kv_pos = 0
    count = max(len(ids), len(lats), len(lons))
    for i in range(count):
        if i < len(ids):
            cur_id += _pb_zigzag(ids[i])
        if i < len(lats):
            cur_lat += _pb_zigzag(lats[i])
        if i < len(lons):
            cur_lon += _pb_zigzag(lons[i])
        tags = {}
        while kv_pos < len(keys_vals):
            key = keys_vals[kv_pos]
            kv_pos += 1
            if key == 0:
                break
            if kv_pos >= len(keys_vals):
                break
            val = keys_vals[kv_pos]
            kv_pos += 1
            if 0 <= key < len(strings) and 0 <= val < len(strings):
                tags[strings[key]] = strings[val]
        nodes.append({
            "type": "node", "id": cur_id,
            "lat": (lat_offset + granularity * cur_lat) * 1e-9,
            "lon": (lon_offset + granularity * cur_lon) * 1e-9,
            "tags": tags,
        })
    return nodes


def _pbf_way(data, strings):
    fields = list(_pb_fields(data))
    way_id = 0
    refs_raw = []
    for field, wire, value in fields:
        if field == 1 and wire == 0:
            way_id = _pb_int64(value)
        elif field == 8:
            if wire == 0:
                refs_raw.append(value)
            elif wire == 2:
                refs_raw.extend(_pb_packed(value))
    refs = []
    cur = 0
    for raw in refs_raw:
        cur += _pb_zigzag(raw)
        refs.append(cur)
    return {"type": "way", "id": way_id, "tags": _pbf_tags(fields, strings),
            "refs": refs}


def _pbf_relation(data, strings):
    fields = list(_pb_fields(data))
    rel_id = 0
    roles_sid = []
    memids = []
    types = []
    for field, wire, value in fields:
        if field == 1 and wire == 0:
            rel_id = _pb_int64(value)
        elif field == 8:
            if wire == 0:
                roles_sid.append(value)
            elif wire == 2:
                roles_sid.extend(_pb_packed(value))
        elif field == 9:
            if wire == 0:
                memids.append(value)
            elif wire == 2:
                memids.extend(_pb_packed(value))
        elif field == 10:
            if wire == 0:
                types.append(value)
            elif wire == 2:
                types.extend(_pb_packed(value))
    members = []
    cur = 0
    for i, raw in enumerate(memids):
        cur += _pb_zigzag(raw)
        kind = types[i] if i < len(types) else 0
        role_idx = roles_sid[i] if i < len(roles_sid) else 0
        role = strings[role_idx] if 0 <= role_idx < len(strings) else ""
        members.append({"type": ("node", "way", "relation")[kind]
                        if 0 <= kind <= 2 else "unknown",
                        "ref": cur, "role": role})
    return {"type": "relation", "id": rel_id,
            "tags": _pbf_tags(fields, strings), "members": members}


def _parse_osm_pbf(path, emit=None):
    """读取 OSM PBF 并还原成与 Overpass JSON 相同的元素列表。"""
    nodes = {}
    ways = {}
    relations = []
    blocks = 0
    with open(path, "rb") as fp:
        while True:
            head = fp.read(4)
            if not head:
                break
            if len(head) != 4:
                break
            header_size = struct.unpack(">I", head)[0]
            if header_size <= 0 or header_size > 64 * 1024:
                raise ValueError("PBF BlobHeader 长度异常：%d" % header_size)
            header = fp.read(header_size)
            blob_type = ""
            data_size = 0
            for field, wire, value in _pb_fields(header):
                if field == 1 and wire == 2:
                    blob_type = value.decode("utf-8", "replace")
                elif field == 3 and wire == 0:
                    data_size = value
            if data_size <= 0 or data_size > 64 * 1024 * 1024:
                raise ValueError("PBF Blob 长度异常：%d" % data_size)
            blob = fp.read(data_size)
            if len(blob) != data_size:
                raise ValueError("PBF 文件被截断")
            if blob_type != "OSMData":
                continue
            raw = None
            for field, wire, value in _pb_fields(blob):
                if field == 1 and wire == 2:
                    raw = value
                elif field == 3 and wire == 2:
                    try:
                        raw = zlib.decompress(value)
                    except Exception as exc:
                        raise ValueError("PBF zlib 解压失败：%s" % exc)
            if raw is None:
                continue
            blocks += 1
            strings = []
            groups = []
            granularity = 100
            lat_offset = 0
            lon_offset = 0
            for field, wire, value in _pb_fields(raw):
                if field == 1 and wire == 2:
                    strings = _pb_stringtable(value)
                elif field == 2 and wire == 2:
                    groups.append(value)
                elif field == 17 and wire == 0:
                    granularity = value or 100
                elif field == 19 and wire == 0:
                    lat_offset = _pb_int64(value)
                elif field == 20 and wire == 0:
                    lon_offset = _pb_int64(value)
            if not strings:
                continue
            for group in groups:
                for field, wire, value in _pb_fields(group):
                    if field == 1 and wire == 2:
                        node = _pbf_node(value, strings, granularity, lat_offset, lon_offset)
                        nodes[node["id"]] = node
                    elif field == 2 and wire == 2:
                        for node in _pbf_dense(value, strings, granularity,
                                               lat_offset, lon_offset):
                            nodes[node["id"]] = node
                    elif field == 3 and wire == 2:
                        way = _pbf_way(value, strings)
                        ways[way["id"]] = way
                    elif field == 4 and wire == 2:
                        rel = _pbf_relation(value, strings)
                        relations.append(rel)

    # 把 way 的节点引用展开为 geometry；relation 的 way 成员也带 geometry。
    for way in ways.values():
        geom = []
        for ref in way.pop("refs", []):
            node = nodes.get(ref)
            if node:
                geom.append({"lon": node["lon"], "lat": node["lat"]})
        way["geometry"] = geom
    for rel in relations:
        out_members = []
        for member in rel.get("members", []):
            mm = dict(member)
            if mm.get("type") == "way":
                way = ways.get(mm.get("ref"))
                if way:
                    mm["geometry"] = way.get("geometry", [])
            out_members.append(mm)
        rel["members"] = out_members

    elements = list(nodes.values()) + list(ways.values()) + relations
    _emit(emit, "[i] 解析 OSM PBF：%d 个 block / %d 个 node / %d 个 way / %d 个 relation" % (
        blocks, len(nodes), len(ways), len(relations)))
    if not elements:
        raise ValueError("PBF 里没有可用的 OSM 元素（可能只包含 header）")
    return elements

def load_local_osm(path, emit=None):
    """
    读取本地 OSM 数据，支持：
      - Overpass JSON：{"elements":[...]} 或直接 elements 列表；
      - GeoJSON：交给 load_custom_geojson；
      - OSM XML：.osm / .xml，解析 node / way / relation 及 way 的 nd 引用；
      - OSM PBF：.pbf / .osm.pbf，纯 Python protobuf 解码，无需 osmium。
    """
    if not path:
        return []
    path = os.path.abspath(os.path.expanduser(str(path)))
    if not os.path.isfile(path):
        raise ValueError("本地 OSM 文件不存在：%s" % path)
    lower = path.lower()
    if lower.endswith((".pbf", ".osm.pbf")):
        return _parse_osm_pbf(path, emit)
    if lower.endswith((".osm", ".xml")):
        return _parse_osm_xml(path, emit)
    with open(path, "r", encoding="utf-8") as fp:
        data = json.load(fp)
    if isinstance(data, dict) and data.get("type") in (
            "FeatureCollection", "Feature", "Polygon", "MultiPolygon",
            "LineString", "MultiLineString", "GeometryCollection"):
        els = load_custom_geojson(path)
        _emit(emit, "[i] 解析本地 GeoJSON：%d 个 way" % len(els))
        return els
    if isinstance(data, dict):
        els = data.get("elements", [])
    elif isinstance(data, list):
        els = data
    else:
        els = []
    if not isinstance(els, list):
        raise ValueError("本地 OSM JSON 的 elements 必须是数组")
    _emit(emit, "[i] 解析本地 OSM JSON：%d 个元素" % len(els))
    return els


def fetch_osm(bbox, emit=None, use_cache=True, cache_dir=".", osm_file=""):
    """
    取 OSM 原始 elements。优先级：本地文件 > 缓存 > Overpass 多镜像。
    镜像之间走指数退避（2s / 4s / 8s）；全部失败抛 OverpassError，
    由 generate_world 接住降级成纯地形，绝不把异常甩给前端。
    """
    if osm_file:
        els = load_local_osm(osm_file, emit)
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



def load_custom_geojson(path):
    """
    读取本地 GeoJSON，转成 core 内部与 Overpass 相同的 way 元素结构。
    Polygon / MultiPolygon 默认当建筑；LineString / MultiLineString 默认当道路。
    也识别 building / highway / waterway / natural / leisure / landuse / amenity / shop
    等常见属性，后续直接复用 parse_buildings / parse_roads / parse_water / parse_parks。
    """
    with open(path, "r", encoding="utf-8") as fp:
        data = json.load(fp)
    if isinstance(data, dict) and data.get("type") == "FeatureCollection":
        features = data.get("features", [])
    elif isinstance(data, dict) and data.get("type") == "Feature":
        features = [data]
    elif isinstance(data, dict) and data.get("type") in (
            "Polygon", "MultiPolygon", "LineString", "MultiLineString", "GeometryCollection"):
        features = [{"type": "Feature", "properties": {}, "geometry": data}]
    else:
        features = []
    elements = []
    next_id = [1]

    def tags_from(props, geom_type):
        tags = {}
        if isinstance(props, dict):
            for key in ("building", "building:levels", "highway", "waterway",
                        "natural", "leisure", "landuse", "amenity", "shop",
                        "historic", "tourism", "name", "ref", "lanes", "oneway",
                        "sidewalk", "man_made"):
                if key in props and props[key] is not None:
                    tags[key] = str(props[key])
        if geom_type in ("Polygon", "MultiPolygon"):
            if not any(k in tags for k in ("building", "amenity", "shop", "historic",
                                           "tourism", "waterway", "natural",
                                           "leisure", "landuse", "man_made")):
                tags["building"] = "yes"
            elif ("amenity" in tags or "shop" in tags) and "building" not in tags:
                tags["building"] = "yes"
        elif geom_type in ("LineString", "MultiLineString"):
            if not any(k in tags for k in ("highway", "waterway")):
                tags["highway"] = "residential"
        return tags

    def add_way(coords, tags):
        geom = []
        for c in coords or []:
            if not isinstance(c, (list, tuple)) or len(c) < 2:
                continue
            try:
                geom.append({"lon": float(c[0]), "lat": float(c[1])})
            except (TypeError, ValueError):
                continue
        if len(geom) < 2:
            return
        elements.append({"type": "way", "id": next_id[0], "tags": dict(tags),
                         "geometry": geom})
        next_id[0] += 1

    def walk(geom, props):
        if not isinstance(geom, dict):
            return
        gt = str(geom.get("type") or "")
        if gt == "GeometryCollection":
            for child in geom.get("geometries", []) or []:
                walk(child, props)
            return
        tags = tags_from(props, gt)
        coords = geom.get("coordinates")
        if gt == "Polygon" and coords:
            add_way(coords[0], tags)
        elif gt == "MultiPolygon" and coords:
            for poly in coords:
                if poly:
                    add_way(poly[0], tags)
        elif gt == "LineString" and coords:
            add_way(coords, tags)
        elif gt == "MultiLineString" and coords:
            for line in coords:
                add_way(line, tags)

    for feat in features:
        if not isinstance(feat, dict):
            continue
        walk(feat.get("geometry"), feat.get("properties") or {})
    return elements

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


def _block_id_by_name(name):
    """按完整方块 ID 查 id；不存在就动态追加，方便自定义 palette 引入新方块。"""
    raw = str(name or "").strip()
    if not raw:
        return BID_AIR
    if ":" not in raw:
        raw = "minecraft:" + raw
    for i, b in enumerate(BLOCKS):
        if b == raw:
            return i
    return _add_block(raw)


def load_palette(json_path):
    """
    加载自定义材质映射：{"bricks": "minecraft:quartz_block"}。
    支持两种 key：
      - 角色名 wall / roof / floor / window：直接替换该角色；
      - 方块名（bricks / minecraft:bricks）：替换所有返回该默认方块的位置。
    返回 {"blocks": {旧id: 新id}, "roles": {角色: 新id}}，并设置模块级覆盖表。
    """
    with open(json_path, "r", encoding="utf-8") as fp:
        data = json.load(fp)
    if not isinstance(data, dict):
        raise ValueError('palette.json 必须是对象：{"bricks": "minecraft:quartz_block"}')
    by_bid = {}
    roles = {}
    for key, value in data.items():
        dst = _block_id_by_name(value)
        k = str(key).strip().lower()
        if k in ("wall", "roof", "floor", "window"):
            roles[k] = dst
        else:
            by_bid[_block_id_by_name(k)] = dst
    globals()["PALETTE_OVERRIDES"] = by_bid
    globals()["PALETTE_ROLE_OVERRIDES"] = roles
    return {"blocks": by_bid, "roles": roles}


def _apply_palette(mat):
    """把 material_for 的结果过一遍自定义 palette；未知角色保持默认。"""
    for role in ("wall", "roof", "floor", "window"):
        if role in PALETTE_ROLE_OVERRIDES:
            mat[role] = PALETTE_ROLE_OVERRIDES[role]
        elif mat.get(role) in PALETTE_OVERRIDES:
            mat[role] = PALETTE_OVERRIDES[mat[role]]
    return mat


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
    man_made = str(tags.get("man_made") or "").lower()
    key = "|".join((b, amen, shop, hist, tourism, man_made))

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
    elif b in INDUSTRY_TYPES or amen in ("warehouse", "factory") or man_made in ("works", "factory"):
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

    mat = {"wall": wall, "roof": roof, "floor": floor, "window": window,
           "roof_style": style, "tall_glass": tall, "kind": kind,
           "factory": bool(CREATE_ON and man_made in ("works", "factory")),
           "spire": b in SPIRE_TYPES or amen in ("place_of_worship",) or hist in ("church",)}
    return _apply_palette(mat)


def _ring_area_m2(ring):
    """把经纬度环近似成平方米，用来在缺失 building:levels 时推算楼层。"""
    if not ring or len(ring) < 3:
        return 0.0
    lat0 = sum(float(p[1]) for p in ring) / float(len(ring))
    m_lon = 111320.0 * max(0.05, math.cos(math.radians(lat0)))
    m_lat = 111320.0
    pts = [(float(p[0]) * m_lon, float(p[1]) * m_lat) for p in ring]
    area = 0.0
    for i, (x0, y0) in enumerate(pts):
        x1, y1 = pts[(i + 1) % len(pts)]
        area += x0 * y1 - x1 * y0
    return abs(area) * 0.5


def _levels_from_area(ring):
    """没有 building:levels 时的面积推算：约 120 平方米一层，至少 1 层。"""
    area = _ring_area_m2(ring)
    levels = int(round(area / 120.0))
    return max(1, min(MAX_BUILDING_HEIGHT // LEVEL_HEIGHT, levels))


def parse_buildings(elements):
    """way / relation 的 building 多边形全部解析成可生成条目。"""
    out = []
    for e in elements:
        tags = e.get("tags", {}) or {}
        if ("building" not in tags and "amenity" not in tags
                and str(tags.get("man_made") or "").lower() not in ("works", "factory")):
            continue
        lv = tags.get("building:levels")
        lv_missing = lv in (None, "")
        try:
            levels = float(lv) if not lv_missing else float(DEFAULT_BUILDING_LEVELS)
        except (TypeError, ValueError):
            levels = float(DEFAULT_BUILDING_LEVELS)
            lv_missing = True
        base_hgt = int(round(levels * LEVEL_HEIGHT))
        if base_hgt < LEVEL_HEIGHT:
            base_hgt = LEVEL_HEIGHT
        if base_hgt > MAX_BUILDING_HEIGHT:
            base_hgt = MAX_BUILDING_HEIGHT
        btype = str(tags.get("building", "") or tags.get("amenity", "")
                    or tags.get("man_made", "")).lower()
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
            hgt = base_hgt
            final_levels = max(1, int(round(hgt / float(LEVEL_HEIGHT))))
            if lv_missing:
                final_levels = _levels_from_area(r)
                hgt = max(LEVEL_HEIGHT, min(MAX_BUILDING_HEIGHT,
                                            final_levels * LEVEL_HEIGHT))
            out.append({"ring": r, "h": hgt, "levels": final_levels,
                        "type": btype, "mat": mat, "name": name, "tags": tags})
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
        if hw == "pedestrian":
            kind, bid, width = "pedestrian", BID_WALK, ROAD_WIDTH_WALK
            lanes = 1
            oneway = False
        elif hw in WALK_HIGHWAYS:
            kind, bid, width = "walk", BID_WALK, ROAD_WIDTH_WALK
            lanes = 1
            oneway = False
        elif hw in MAJOR_HIGHWAYS:
            kind, bid = "main", BID_ROAD
            raw_lanes = str(tags.get("lanes") or "").split(";")[0].strip()
            try:
                lanes = int(float(raw_lanes))
            except (TypeError, ValueError):
                lanes = {"motorway": 4, "trunk": 4, "primary": 4,
                         "secondary": 2, "tertiary": 2,
                         "residential": 2, "living_street": 2,
                         "service": 1}.get(hw, 2)
            lanes = max(1, min(9, lanes))
            oneway = str(tags.get("oneway") or "").lower() in ("yes", "true", "1", "-1")
            # 双车道至少 4 格宽，否则中央放不下两条黄色实线
            width = max(ROAD_WIDTH_MAIN, min(9, lanes + 2))
            if lanes <= 1 and not oneway:
                width = max(3, width)
        else:
            continue
        sidewalk = True
        if kind == "main":
            sidewalk = str(tags.get("sidewalk") or "").lower() not in ("no", "none", "false", "0")
        roads.append({"line": pts, "kind": kind, "bid": bid, "width": width,
                      "lanes": lanes, "oneway": oneway, "sidewalk": sidewalk,
                      "name": tags.get("name") or ""})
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


def _road_sidewalk_cells(line, width, lim, wet):
    """道路两侧各铺 1 格人行道，返回需要抬高一格的格子集合。"""
    out = set()
    if not line:
        return out
    half = max(1, int(width) // 2)
    n = len(line)
    for i, (x, z) in enumerate(line):
        if not (0 <= x < lim and 0 <= z < lim):
            continue
        nx, nz = normal_of(line, i, 0, n - 1)
        for sd in (-1, 1):
            cx = int(round(x + nx * (half + 1) * sd))
            cz = int(round(z + nz * (half + 1) * sd))
            if 0 <= cx < lim and 0 <= cz < lim and (cx, cz) not in wet:
                out.add((cx, cz))
    return out


def _paint_center_lines(ground, H, roads, proj, lim, wet):
    """双车道及以上、非单行道：沿道路中心铺两条相邻黄色实线。"""
    if not ROAD_MARKINGS_ON:
        return 0
    painted = 0
    for r in roads:
        if r.get("kind") != "main" or int(r.get("lanes", 1)) < 2 or r.get("oneway"):
            continue
        pts = [proj(lon, lat) for lon, lat in r["line"]]
        line = [c for c in dense_line(pts) if 0 <= c[0] < lim and 0 <= c[1] < lim]
        if len(line) < 2:
            continue
        width = int(r.get("width", ROAD_WIDTH_MAIN))
        center = 0 if width % 2 == 1 else -1
        for i, (x, z) in enumerate(line):
            nx, nz = normal_of(line, i, 0, len(line) - 1)
            for off in (center, center + 1):
                cx = int(round(x + nx * off))
                cz = int(round(z + nz * off))
                if not (0 <= cx < lim and 0 <= cz < lim) or (cx, cz) in wet:
                    continue
                h = H[cz][cx]
                if put_column(ground, (cx, cz), [(h, h, BID_YELLOW)], tie=True):
                    painted += 1
    return painted


def _paint_intersection_zebras(ground, H, roads, proj, road_keys, lim, wet):
    """在真正有两条以上道路重叠的路口，铺横向白色斑马线。"""
    if not ROAD_MARKINGS_ON or not road_keys:
        return 0
    try:
        owners = _road_owner_map(roads, proj, limit=lim)
    except Exception:
        return 0
    cross = [c for c, rs in owners.items() if len(rs) >= 2 and c in road_keys]
    centers = _cluster_cells(cross, 3)
    n = 0
    for (x, z) in centers[:128]:
        for axis in ((1, 0), (0, 1)):
            for k in range(-2, 3):
                for t in range(-1, 2, 2):
                    cx = x + axis[0] * k + axis[1] * t
                    cz = z + axis[1] * k + axis[0] * t
                    if not (0 <= cx < lim and 0 <= cz < lim) or (cx, cz) in wet:
                        continue
                    if (cx, cz) not in road_keys:
                        continue
                    if (k + 2) % 2:
                        continue
                    h = H[cz][cx]
                    if put_column(ground, (cx, cz), [(h, h, BID_WHITE)], tie=True):
                        n += 1
    return n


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
        if r.get("kind") == "main" and r.get("sidewalk", True):
            for (sx, sz) in _road_sidewalk_cells(line, r["width"], lim, wet):
                h = H[sz][sx]
                if put_column(ground, (sx, sz), [(h + 1, h + 1, BID_WALK)], tie=False):
                    walk_cells.add((sx, sz))
        inside = [c for c in line if 0 <= c[0] < lim and 0 <= c[1] < lim]
        if len(inside) < 3:
            continue
        for (a, b) in wet_spans(inside, wet):
            if not BRIDGE_ON:
                bridge_skip += 1
                continue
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
    marked = _paint_center_lines(ground, H, roads, proj, lim, wet)
    zebra = _paint_intersection_zebras(ground, H, roads, proj, main_cells | walk_cells, lim, wet)
    _emit(emit, "[+] 道路：%d 段，主干道 %d 格，人行道 %d 格，路面共 %d 格；"
                "黄色中心线 %d 格，路口斑马线 %d 格；"
                "桥梁 %d 座（桥墩 %d 个，沿水跳段 %d）" % (
                    len(roads), len(main_cells), len(walk_cells),
                    len(main_cells | walk_cells), marked, zebra,
                    bridge_span, bridge_pier, bridge_skip))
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
    elif kind == "jungle":
        trunk = rnd.randint(7, 11)
        log_bid, leaf_bid = BID_JUNGLE_LOG, BID_JUNGLE_LEAF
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
    rad = 3 if kind == "jungle" else (2 if kind in ("oak", "birch") else 1)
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
                kind = biome_tree_kind(lx, lz, rnd)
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
                                 "name": tags.get("name", "地铁站"),
                                 "tags": tags})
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
        if tree_segments(extras, H, x, z, rnd,
                         kind=biome_tree_kind(x, z, rnd)):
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
        if r["kind"] == "main":
            step = 12
        elif r["kind"] == "pedestrian":
            step = 8
        else:
            step = 18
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
                if r["kind"] == "pedestrian":
                    # 商业步行街：黑色灯柱 + 末地烛，形成现代路灯带
                    add_seg(extras, (lx, lz), (h + 1, h + 3, BID_BLACK))
                    add_seg(extras, (lx, lz), (h + 4, h + 4, BID_END_ROD))
                else:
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


def _road_owner_map(roads, proj, limit=None):
    """每格道路被哪些道路覆盖，用于找真正的十字路口。"""
    owners = {}
    lim = MAP_W if limit is None else limit
    for ri, r in enumerate(roads):
        pts = [proj(lon, lat) for lon, lat in r["line"]]
        for (x, z) in thick_cells(pts, r["width"]):
            if 0 <= x < lim and 0 <= z < lim:
                owners.setdefault((x, z), set()).add(ri)
    return owners


def _cluster_cells(cells, radius=3):
    """把连续的路口格压成少数中心点，避免每个方块都放一套红石时钟。"""
    out = []
    for (x, z) in sorted(cells):
        for c in out:
            if abs(c[0] - x) <= radius and abs(c[1] - z) <= radius:
                break
        else:
            out.append((x, z))
    return out


def apply_traffic(extras, H, roads, proj, occupied, road_keys, rnd, emit=None):
    """
    红石交通：
      - 两条以上道路重叠的格子压成路口，在地表下 2 格放中继器 + 红石火把；
      - 路口四向立红绿灯柱（黑混凝土 + 红/绿玻璃板 + 红石灯）；
      - 主干道每 20 格把路面换成动力铁轨，并在铁轨上方登记矿车实体。
    """
    owners = _road_owner_map(roads, proj)
    cross = [c for c, rs in owners.items() if len(rs) >= 2 and c in road_keys]
    centers = _cluster_cells(cross, 3)
    lights = 0
    for (x, z) in centers[:64]:
        if (x, z) in occupied:
            continue
        h = H[z][x]
        y = max(BASE_Y + 1, h - 2)
        add_seg(extras, (x, z), (y, y, BID_REPEATER))
        for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            if 0 <= x + dx < MAP_W and 0 <= z + dz < MAP_W:
                add_seg(extras, (x + dx, z + dz), (y, y, BID_REDSTONE_TORCH))
                add_seg(extras, (x + dx, z + dz), (y + 1, y + 1, BID_REDSTONE_WIRE))
        for i, (dx, dz) in enumerate(((1, 0), (-1, 0), (0, 1), (0, -1))):
            lx, lz = x + dx * 2, z + dz * 2
            if not (0 <= lx < MAP_W and 0 <= lz < MAP_W):
                continue
            if (lx, lz) in occupied:
                continue
            lh = H[lz][lx]
            add_seg(extras, (lx, lz), (lh + 1, lh + 2, BID_BLACK))
            lamp = BID_PANEL_GREEN if i % 2 == 0 else BID_PANEL_RED
            add_seg(extras, (lx, lz), (lh + 3, lh + 3, lamp))
            add_seg(extras, (lx, lz), (lh + 4, lh + 4, BID_LAMP_RED))
            lights += 1
    rails = 0
    for r in roads:
        if rails >= 64:
            break
        if r.get("kind") != "main":
            continue
        pts = [proj(lon, lat) for lon, lat in r["line"]]
        for (fx, fz) in walk_line(pts, 20):
            x, z = int(round(fx)), int(round(fz))
            if not (0 <= x < MAP_W and 0 <= z < MAP_W):
                continue
            if (x, z) not in road_keys or (x, z) in occupied:
                continue
            h = H[z][x]
            add_seg(extras, (x, z), (h, h, BID_POWERED_RAIL))
            ENTITY_LIST.append({"id": "minecraft:minecart", "x": x + 0.5,
                                "y": h + 1.0, "z": z + 0.5})
            rails += 1
            if rails >= 64:
                break
    _emit(emit, "[+] 红石交通：路口 %d 个，红绿灯 %d 盏，动力铁轨 %d 段，矿车 %d 辆" % (
        len(centers), lights, rails, len(ENTITY_LIST)))
    return {"intersections": len(centers), "lights": lights, "rails": rails,
            "minecarts": len(ENTITY_LIST)}


def apply_poi(extras, H, elements, proj, occupied, road_keys, rnd, emit=None):
    """
    POI 节点落地：
      - amenity=bus_station：3x3 石英雨棚（四角石英柱 + 石英台阶/台阶板顶）；
      - amenity=bench：倒放木楼梯做椅面；
      - amenity=atm：铁块机身 + 立式告示牌；
      - toilets / drinking_water / convenience 保留原有小设施。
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
        if amen == "atm":
            if (x, z) not in occupied:
                add_seg(extras, (x, z), (h + 1, h + 2, BID_WALL_IRON))
                add_seg(extras, (x, z), (h + 3, h + 3, BID_SIGN["south"]))
                BLOCK_ENTITIES[(x, z)] = {"y": h + 3, "sign": "ATM"}
                atm += 1
        elif amen in ("toilets", "drinking_water"):
            if (x, z) not in occupied:
                add_seg(extras, (x, z), (h + 1, h + 2, BID_WALL_QUARTZ))
                add_seg(extras, (x, z), (h + 3, h + 3, BID_BLACK))
                BLOCK_ENTITIES[(x, z)] = {"y": h + 2,
                                          "sign": "WC" if amen == "toilets" else "WATER"}
                atm += 1
        elif amen == "bench":
            if (x, z) not in occupied:
                add_seg(extras, (x, z), (h + 1, h + 1, BID_EAVE["south"]))
                nx, nz = x + 1, z
                if 0 <= nx < MAP_W and 0 <= nz < MAP_W and (nx, nz) not in occupied:
                    add_seg(extras, (nx, nz), (H[nz][nx] + 1, H[nz][nx] + 1,
                                               BID_EAVE["south"]))
                bench += 1
        elif amen == "bus_station":
            if (x, z) in occupied:
                continue
            for dx in range(-1, 2):
                for dz in range(-1, 2):
                    cx, cz = x + dx, z + dz
                    if not (0 <= cx < MAP_W and 0 <= cz < MAP_W):
                        continue
                    hh = H[cz][cx]
                    if abs(dx) == 1 and abs(dz) == 1:
                        add_seg(extras, (cx, cz), (hh + 1, hh + 2, BID_WALL_QUARTZ))
                    if abs(dx) == 1 or abs(dz) == 1:
                        add_seg(extras, (cx, cz), (hh + 3, hh + 3, BID_QUARTZ_STAIR))
                    else:
                        add_seg(extras, (cx, cz), (hh + 3, hh + 3, BID_QUARTZ_SLAB))
            add_seg(extras, (x, z), (h + 4, h + 4, BID_SIGN["south"]))
            BLOCK_ENTITIES[(x, z)] = {"y": h + 4, "sign": "BUS"}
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


def build_factory_interior(cols, interior, walls, base, top, mat, rnd, stats):
    """
    man_made=works 的静态工厂：内部用 Create 的机壳、转轴、齿轮、压机和仓储
    组成一条不依赖红石/动力的静态产线，方便玩家进厂后直接改建。
    """
    if not CREATE_ON or not interior or top <= base + 3:
        return 0
    xs = [c[0] for c in interior]
    zs = [c[1] for c in interior]
    minx, maxx = min(xs), max(xs)
    minz, maxz = min(zs), max(zs)
    placed = 0
    # 机列：每 4 格一根竖直转轴，底部机壳、顶部大齿轮
    x = minx + 2
    while x <= maxx - 1:
        z = minz + 2
        while z <= maxz - 1:
            if (x, z) in interior:
                add_seg(cols, (x, z), (base + 1, base + 1, BID_CREATE_CASING))
                if top - 1 > base + 1:
                    add_seg(cols, (x, z), (base + 2, top - 1, BID_CREATE_SHAFT_Y))
                add_seg(cols, (x, z), (top, top, BID_CREATE_LARGE_GEAR_Y))
                for gy in range(base + 3, top - 1, 5):
                    add_seg(cols, (x, z), (gy, gy, BID_CREATE_COGWHEEL_Y))
                if (x + 1, z) in interior:
                    add_seg(cols, (x + 1, z), (base + 2, base + 2,
                                               BID_CREATE_COGWHEEL_X))
                placed += 1
            z += 4
        x += 4
    # 中央压机 + 仓储节点
    cx = (minx + maxx) // 2
    cz = (minz + maxz) // 2
    for cell in ((cx, cz), (cx + 1, cz), (cx, cz + 1)):
        if cell in interior:
            add_seg(cols, cell, (base + 1, base + 1, BID_CREATE_DEPOT))
    if (cx, cz) in interior:
        add_seg(cols, (cx, cz), (base + 2, base + 2, BID_CREATE_CASING))
        add_seg(cols, (cx, cz), (base + 3, base + 3, BID_CREATE_PRESS))
    stats["factory"] = stats.get("factory", 0) + placed
    return placed


def build_structure(pts, height, mat, H, extras, stats, kind="house",
                    road_cells=None, rnd=None, label=None):
    """
    一栋楼的全流程：轮廓 → 外墙开窗（带窗檐）→ 正门 → 楼板/灯 → 内部楼梯
    → 家具 → 屋顶（人字坡 / 尖顶 / 带女儿墙的平顶）。
    轮廓仍然走 edge_cells + raster_ring + fill_diagonal_holes，保证 4-连通不漏缝。
    """
    for k in ("roofs", "windows", "floors", "stairs", "doors", "decor",
              "chests", "lights"):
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
    window_cols = []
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
            window_cols.append((x, z, wy, wy + win_h - 1))
            stats["windows"] += 1
        else:
            cols[(x, z)] = [(y0, top, mat["wall"])]

    # ---------- 底商落地玻璃 / 高层阳台 ----------
    if FACADE_DETAIL_ON and road_cells:
        if kind in ("shop", "restaurant", "office"):
            for (wx, wz) in walls:
                f = dirs.get((wx, wz))
                if not f:
                    continue
                dx, dz = DIR_VEC[f]
                if (wx + dx, wz + dz) not in road_cells:
                    continue
                y0 = H[wz][wx] + 1
                if y0 + 2 > top:
                    continue
                segs = [(y0, y0 + 2, mat["window"])]
                if y0 + 3 <= top:
                    segs.append((y0 + 3, top, mat["wall"]))
                cols[(wx, wz)] = segs
                stats["storefront"] = stats.get("storefront", 0) + 1
        if height > 4 * LEVEL_HEIGHT and window_cols:
            for (wx, wz, wy0, wy1) in window_cols:
                f = dirs.get((wx, wz))
                if not f:
                    continue
                dx, dz = DIR_VEC[f]
                ox, oz = wx + dx, wz + dz
                if not (0 <= ox < MAP_W and 0 <= oz < MAP_W):
                    continue
                if (ox, oz) in roof_cells or (ox, oz) in walls:
                    continue
                by = base + 2 * LEVEL_HEIGHT
                while by <= top - 1:
                    add_seg(cols, (ox, oz), (by, by, BID_EAVE[f]))
                    stats["balconies"] = stats.get("balconies", 0) + 1
                    by += 2 * LEVEL_HEIGHT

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
            if kind in ("house", "restaurant", "shop") and dy + 2 <= top:
                add_seg(cols, door_cell, (dy + 2, dy + 2, BID_LANTERN))
                stats["lights"] += 1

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

    # ---------- 家具 / 战利品 / 静态工厂 ----------
    if mat.get("factory"):
        build_factory_interior(cols, interior, walls, base, top, mat, rnd, stats)
    else:
        decorate(cols, interior, base, mat, kind, rnd, BLOCK_ENTITIES, stats,
                 holes | {s[0] for s in stairs})

    # ---------- 智能夜间照明 ----------
    # 高层：窗户内侧每隔几层随机放海晶灯 / 常亮红石灯。光源不与红石线连接，
    # 海晶灯作为主光源，红石灯只保留 lit=true 状态，避免触发红石更新。
    if height > 4 * LEVEL_HEIGHT and kind in ("office", "shop", "school", "industrial"):
        for (wx, wz, wy0, wy1) in window_cols:
            if rnd.random() > 0.30:
                continue
            f = dirs.get((wx, wz), "south")
            dx, dz = DIR_VEC[f]
            ix, iz = wx - dx, wz - dz
            if not (0 <= ix < MAP_W and 0 <= iz < MAP_W):
                continue
            if (ix, iz) not in roof_cells or (ix, iz) in walls:
                continue
            for ly in range(base + 2, top - 1, 4):
                if rnd.random() > 0.55:
                    continue
                lamp = BID_LAMP if rnd.random() < 0.75 else BID_LAMP_RED
                add_seg(cols, (ix, iz), (ly, ly, lamp))
                stats["lights"] += 1

    # 住宅：门口灯笼 + 花园火把（沿外墙每 5 格采一个点，最多 8 支）
    if kind in ("house", "restaurant"):
        garden = []
        for (wx, wz) in sorted(walls):
            f = dirs.get((wx, wz), "south")
            dx, dz = DIR_VEC[f]
            ox, oz = wx + dx, wz + dz
            if not (0 <= ox < MAP_W and 0 <= oz < MAP_W):
                continue
            if (ox, oz) in roof_cells or (ox, oz) in walls:
                continue
            if road_cells and (ox, oz) in road_cells:
                continue
            garden.append((ox, oz))
        for ox, oz in garden[::5][:8]:
            oh = H[oz][ox]
            add_seg(cols, (ox, oz), (oh + 1, oh + 1, BID_TORCH))
            stats["lights"] += 1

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
             "doors": 0, "decor": 0, "chests": 0, "signs": 0, "lights": 0}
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
    if isinstance(extras, dict):
        glass_cols = sum(1 for v in extras.values()
                         if any(s[2] == BID_GLASS for s in v))
    else:
        # 流式 spool 下不为了一个统计值把全部列读回来
        glass_cols = stats.get("windows", 0)
    _emit(emit, "[+] 建筑：解析 %d 栋，落地 %d 栋（封顶 %d），窗位 %d 个，门 %d，"
                "楼板 %d 层，楼梯 %d 格，家具 %d 件，宝箱 %d，灯 %d" % (
                    len(items), used, stats["roofs"], stats["windows"], stats["doors"],
                    stats["floors"], stats["stairs"], stats["decor"], stats["chests"],
                    stats["lights"]))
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


def _entity_nbt(rec):
    """把轻量实体记录转成 Java 版 chunk Entities 列表项。"""
    return Cmp(
        id=Str(str(rec.get("id") or "minecraft:minecart")),
        Pos=Lst([D(float(rec.get("x", 0.0))), D(float(rec.get("y", 0.0))),
                 D(float(rec.get("z", 0.0)))], T_DOUBLE),
        Motion=Lst([D(0.0), D(0.0), D(0.0)], T_DOUBLE),
        Rotation=Lst([F(0.0), F(0.0)], T_FLOAT),
        OnGround=B(0), Air=S(300), Invulnerable=B(1),
        PersistenceRequired=B(1))


def build_chunk(cx, cz, cols, extras, ents=None, entities=None):
    """一个区块：地形柱 + 海平面灌水 + 地表材质 + 建筑/植被段 + 实体 + 生物群系。"""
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
    return Cmp(
        DataVersion=I(DVER), xPos=I(cx), yPos=I(SEC_MIN), zPos=I(cz),
        Status=Str("minecraft:full"), LastUpdate=L(0), InhabitedTime=L(0),
        isLightOn=B(0), sections=Lst(secs),
        block_entities=Lst(list(ents or []), T_CMP),
        Entities=Lst([_entity_nbt(e) for e in (entities or [])], T_CMP),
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
    y0 = None
    for segs in extras.values():
        for sg in segs:
            if sg[2] != BID_AIR and sg[1] > y1:
                y1 = sg[1]
            if sg[2] != BID_AIR:
                if y0 is None or sg[0] < y0:
                    y0 = sg[0]
    if y0 is None:
        if isinstance(H, dict):
            heights = [int(v) for row in H.values() for v in row.values()]
            y0 = (min(heights) - 1) if heights else (MIN_SURFACE - 1)
        else:
            y0 = min(min(r) for r in H) - 1
    else:
        y0 -= 1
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
    """没有内存数据时，从全部 region 反解出「每列有哪些方块段」，供导出用。"""
    # 导出只关心 extras；H 用稀疏字典，避免多 region/超大世界被固定 MAP_W 限制
    H = {}
    extras = {}
    files = region_files(world_dir) if os.path.isdir(world_dir) else []
    if not files:
        files = [os.path.join(world_dir, "region", "r.0.0.mca")]
    for region_path in files:
        base = os.path.basename(region_path)
        try:
            rx, rz = [int(v) for v in base[2:-4].split(".")]
        except Exception:
            rx, rz = 0, 0
        for idx, (data, ts) in read_region(region_path).items():
            cx = (rx << 5) + (idx & 31)
            cz = (rz << 5) + (idx >> 5)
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
                            H.setdefault((cz << 4) | lz, {})[(cx << 4) | lx] = col[0][0]
    return H, extras



# ============================================================================
# 全格式导出：结构方块 .nbt / 通用 .obj + .mtl / Sponge Schematic v2
# ============================================================================
_EXPORT_AIR = frozenset(("minecraft:air", "minecraft:cave_air", "minecraft:void_air",
                         "air", "cave_air", "void_air"))
_EXPORT_ENTITY_BLOCKS = frozenset((
    "minecraft:chest", "minecraft:trapped_chest", "minecraft:barrel",
    "minecraft:furnace", "minecraft:blast_furnace", "minecraft:smoker",
    "minecraft:hopper", "minecraft:dispenser", "minecraft:dropper",
    "minecraft:brewing_stand", "minecraft:enchanting_table",
    "minecraft:sign", "minecraft:hanging_sign",
    "minecraft:oak_sign", "minecraft:spruce_sign", "minecraft:birch_sign",
    "minecraft:jungle_sign", "minecraft:acacia_sign", "minecraft:dark_oak_sign",
    "minecraft:crimson_sign", "minecraft:warped_sign",
    "minecraft:oak_hanging_sign", "minecraft:spruce_hanging_sign",
    "minecraft:birch_hanging_sign", "minecraft:jungle_hanging_sign",
    "minecraft:acacia_hanging_sign", "minecraft:dark_oak_hanging_sign",
    "minecraft:crimson_hanging_sign", "minecraft:warped_hanging_sign",
    "minecraft:lectern", "minecraft:jukebox", "minecraft:note_block",
    "minecraft:beacon", "minecraft:conduit", "minecraft:bell",
    "minecraft:campfire", "minecraft:soul_campfire",
    "minecraft:shulker_box", "minecraft:white_shulker_box",
    "minecraft:orange_shulker_box", "minecraft:magenta_shulker_box",
    "minecraft:light_blue_shulker_box", "minecraft:yellow_shulker_box",
    "minecraft:lime_shulker_box", "minecraft:pink_shulker_box",
    "minecraft:gray_shulker_box", "minecraft:light_gray_shulker_box",
    "minecraft:cyan_shulker_box", "minecraft:purple_shulker_box",
    "minecraft:blue_shulker_box", "minecraft:brown_shulker_box",
    "minecraft:green_shulker_box", "minecraft:red_shulker_box",
    "minecraft:black_shulker_box", "minecraft:bed",
))
_EXPORT_ENTITY_ID = {
    "minecraft:oak_sign": "minecraft:sign",
    "minecraft:spruce_sign": "minecraft:sign",
    "minecraft:birch_sign": "minecraft:sign",
    "minecraft:jungle_sign": "minecraft:sign",
    "minecraft:acacia_sign": "minecraft:sign",
    "minecraft:dark_oak_sign": "minecraft:sign",
    "minecraft:crimson_sign": "minecraft:sign",
    "minecraft:warped_sign": "minecraft:sign",
    "minecraft:oak_hanging_sign": "minecraft:hanging_sign",
    "minecraft:spruce_hanging_sign": "minecraft:hanging_sign",
    "minecraft:birch_hanging_sign": "minecraft:hanging_sign",
    "minecraft:jungle_hanging_sign": "minecraft:hanging_sign",
    "minecraft:acacia_hanging_sign": "minecraft:hanging_sign",
    "minecraft:dark_oak_hanging_sign": "minecraft:hanging_sign",
    "minecraft:crimson_hanging_sign": "minecraft:hanging_sign",
    "minecraft:warped_hanging_sign": "minecraft:hanging_sign",
    "minecraft:white_shulker_box": "minecraft:shulker_box",
    "minecraft:orange_shulker_box": "minecraft:shulker_box",
    "minecraft:magenta_shulker_box": "minecraft:shulker_box",
    "minecraft:light_blue_shulker_box": "minecraft:shulker_box",
    "minecraft:yellow_shulker_box": "minecraft:shulker_box",
    "minecraft:lime_shulker_box": "minecraft:shulker_box",
    "minecraft:pink_shulker_box": "minecraft:shulker_box",
    "minecraft:gray_shulker_box": "minecraft:shulker_box",
    "minecraft:light_gray_shulker_box": "minecraft:shulker_box",
    "minecraft:cyan_shulker_box": "minecraft:shulker_box",
    "minecraft:purple_shulker_box": "minecraft:shulker_box",
    "minecraft:blue_shulker_box": "minecraft:shulker_box",
    "minecraft:brown_shulker_box": "minecraft:shulker_box",
    "minecraft:green_shulker_box": "minecraft:shulker_box",
    "minecraft:red_shulker_box": "minecraft:shulker_box",
    "minecraft:black_shulker_box": "minecraft:shulker_box",
}


def _export_mapping(value):
    """把 NBT compound / 普通 dict 统一成 dict。"""
    if isinstance(value, tuple) and len(value) == 2 and value[0] == T_CMP:
        return dict(value[1])
    if isinstance(value, dict):
        return value
    return None


def _export_seq(value):
    """把 NBT list / tuple / list 统一成普通序列。"""
    if isinstance(value, tuple) and len(value) == 2 and value[0] == T_LIST:
        return list(value[1][1])
    if isinstance(value, (list, tuple)):
        return list(value)
    return []


def _export_text(value):
    if isinstance(value, tuple) and len(value) == 2 and value[0] == T_STR:
        return str(value[1])
    return str(value)


def _export_int(value):
    if isinstance(value, tuple) and len(value) == 2 and value[0] in (T_BYTE, T_SHORT, T_INT, T_LONG):
        return int(value[1])
    return int(value)


def _export_state_parts(value):
    """接受 bid / 方块名 / blockstate 字符串 / palette 条目，返回 (name, props)。"""
    if value is None:
        return "minecraft:air", {}
    if isinstance(value, tuple) and len(value) == 2 and value[0] == T_CMP:
        return _export_state_parts(value[1])
    if isinstance(value, dict):
        raw = value.get("Name", value.get("name", value.get("block", value.get("state"))))
        if raw is None:
            return "minecraft:air", {}
        if isinstance(raw, int):
            return _export_state_parts(raw)
        props = value.get("Properties", value.get("properties", value.get("props", {})))
        props = _export_mapping(props) or {}
        name = _export_text(raw).strip()
        if not name:
            return "minecraft:air", {}
        if ":" not in name and not name.startswith("minecraft:"):
            name = "minecraft:" + name
        return name, {str(k): _export_text(v) for k, v in props.items()}
    if isinstance(value, bool):
        raise ValueError("方块值不能是布尔值")
    if isinstance(value, int):
        if 0 <= value < len(BLOCKS):
            return BLOCKS[value], dict(PALETTE_PROPS.get(value) or {})
        raise ValueError("方块 id 越界：%d" % value)
    if isinstance(value, (list, tuple)):
        if len(value) == 2:
            return _export_state_parts(value[1])
        if len(value) >= 1:
            return _export_state_parts(value[0])
        return "minecraft:air", {}
    text = str(value).strip()
    if not text:
        return "minecraft:air", {}
    if text.isdigit():
        return _export_state_parts(int(text))
    if "[" in text and text.endswith("]"):
        base, body = text.split("[", 1)
        body = body[:-1]
        props = {}
        for pair in body.split(","):
            if "=" in pair:
                key, val = pair.split("=", 1)
                props[key.strip()] = val.strip()
        name = base.strip()
    else:
        name = text
        props = {}
    if ":" not in name:
        name = "minecraft:" + name
    return name, props


def _export_state_key(name, props):
    if not props:
        return name
    return "%s[%s]" % (name, ",".join("%s=%s" % (k, props[k]) for k in sorted(props)))


def _export_palette_entry(name, props):
    entry = Cmp(Name=Str(name))
    if props:
        entry[1]["Properties"] = (T_CMP, {k: Str(props[k]) for k in sorted(props)})
    return entry


def _export_nbt_from(value):
    """把任意 Python/NBT 值转换成可被 enc_root 编码的标签。"""
    if value is None:
        return None
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[0], int) and 0 <= value[0] <= T_LARR:
        tag, body = value
        if tag == T_CMP:
            data = _export_mapping(body) or {}
            return Cmp(**{str(k): _export_nbt_from(v) for k, v in data.items()})
        if tag == T_LIST:
            item_type, items = body
            return Lst([_export_nbt_from(v) for v in items], item_type)
        return value
    if isinstance(value, dict):
        return Cmp(**{str(k): _export_nbt_from(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        values = [_export_nbt_from(v) for v in value]
        if not values:
            return Lst([], T_CMP)
        raw_values = []
        for v in values:
            if isinstance(v, tuple) and len(v) == 2:
                raw_values.append(v[1])
            else:
                raw_values.append(v)
        if any(isinstance(v, dict) for v in raw_values):
            item_type = T_CMP
        elif all(isinstance(v, bool) for v in raw_values):
            item_type = T_BYTE
        elif all(isinstance(v, int) and not isinstance(v, bool) for v in raw_values):
            item_type = T_INT
        elif all(isinstance(v, float) for v in raw_values):
            item_type = T_DOUBLE
        else:
            item_type = T_STR
        return Lst(values, item_type)
    if isinstance(value, bool):
        return B(1 if value else 0)
    if isinstance(value, int):
        return I(value)
    if isinstance(value, float):
        return D(value)
    return Str(str(value))


def _export_nbt_payload(value):
    if value is None:
        return None
    tag = _export_nbt_from(value)
    if isinstance(tag, tuple) and len(tag) == 2 and tag[0] == T_CMP:
        return tag
    if isinstance(tag, dict):
        return Cmp(**tag)
    raise ValueError("方块 NBT 必须是 compound 结构")


def _export_block_entity_id(name):
    return _EXPORT_ENTITY_ID.get(name, name)


def _export_block_entity_tag(rec):
    """把记录上的 NBT 合并成结构方块 / Sponge 可用的 block entity compound。"""
    tag = _export_nbt_payload(rec.get("nbt"))
    if tag is None:
        return None
    payload = dict(tag[1])
    for key in ("x", "y", "z", "Pos", "pos"):
        payload.pop(key, None)
    if "id" not in payload and "Id" not in payload:
        if rec["name"] in _EXPORT_ENTITY_BLOCKS or rec["name"].endswith("_sign"):
            payload["id"] = Str(_export_block_entity_id(rec["name"]))
    return Cmp(**payload)


def _export_attach_block_entities(by_pos, entities):
    if not entities:
        return
    def attach(entry):
        data = _export_mapping(entry)
        if not data:
            return
        pos = data.get("Pos", data.get("pos"))
        if pos is not None:
            seq = _export_seq(pos)
            if len(seq) >= 3:
                x, y, z = _export_int(seq[0]), _export_int(seq[1]), _export_int(seq[2])
            else:
                return
        else:
            if not all(k in data for k in ("x", "y", "z")):
                return
            x, y, z = _export_int(data["x"]), _export_int(data["y"]), _export_int(data["z"])
        target = by_pos.get((x, y, z))
        if target is None:
            return
        tag = data.get("nbt")
        if tag is None:
            tag = data
        if target.get("nbt") is None:
            target["nbt"] = tag
        else:
            old = _export_mapping(target["nbt"])
            new = _export_mapping(tag)
            if old is not None and new is not None:
                merged = dict(old)
                for key, val in new.items():
                    if key not in ("x", "y", "z", "Pos", "pos"):
                        merged[key] = val
                target["nbt"] = Cmp(**merged)
            else:
                target["nbt"] = tag
    if isinstance(entities, dict):
        for key, value in entities.items():
            if isinstance(key, (list, tuple)) and len(key) == 3:
                attach({"Pos": list(key), "nbt": value})
            else:
                attach(value)
    else:
        for entry in entities:
            attach(entry)


def _export_read_world_entities(world_dir):
    """扫描 world/region 下所有 .mca，收集 block_entities，供结构 NBT 合并。"""
    region_dir = os.path.join(world_dir, "region")
    entities = []
    if not os.path.isdir(region_dir):
        return entities
    for name in sorted(os.listdir(region_dir)):
        if not (name.startswith("r.") and name.endswith(".mca")):
            continue
        path = os.path.join(region_dir, name)
        for _idx, (data, _ts) in read_region(path).items():
            try:
                chunk = dec_root(data, gunzip=False)
            except Exception:
                continue
            for ent in _export_seq(chunk.get("block_entities")):
                entities.append(ent)
    return entities


def _export_normalize_blocks(blocks_data):
    """把多种 blocks_data 形态统一成 {position: record}，保留可选 NBT。"""
    by_pos = {}
    top_entities = None

    def add_block(x, y, z, value, nbt=None):
        if value is None:
            return
        name, props = _export_state_parts(value)
        key = (_export_int(x), _export_int(y), _export_int(z))
        if name.lower() in _EXPORT_AIR:
            by_pos.pop(key, None)
            return
        old = by_pos.get(key)
        rec = {
            "x": key[0], "y": key[1], "z": key[2],
            "name": name, "state": _export_state_key(name, props),
            "nbt": nbt,
        }
        if old is not None and rec["nbt"] is None:
            rec["nbt"] = old.get("nbt")
        by_pos[key] = rec

    def add_extras(extras):
        if not isinstance(extras, dict):
            return
        for key, segs in extras.items():
            if not isinstance(key, (list, tuple)) or len(key) != 2:
                continue
            x, z = _export_int(key[0]), _export_int(key[1])
            if isinstance(segs, dict):
                segs = [segs]
            for seg in segs or []:
                if isinstance(seg, dict):
                    sy = seg.get("y", seg.get("Y"))
                    if sy is None or "block" not in seg:
                        continue
                    add_block(x, sy, z, seg["block"], seg.get("nbt"))
                    continue
                if not isinstance(seg, (list, tuple)) or len(seg) < 3:
                    continue
                y0, y1, value = seg[0], seg[1], seg[2]
                for yy in range(_export_int(y0), _export_int(y1) + 1):
                    add_block(x, yy, z, value)

    if isinstance(blocks_data, str):
        if os.path.isdir(blocks_data):
            _h, extras = _read_world_blocks(blocks_data)
            blocks_data = {"extras": extras,
                           "block_entities": _export_read_world_entities(blocks_data)}
        elif os.path.isfile(blocks_data):
            lower = blocks_data.lower()
            if lower.endswith((".json", ".geojson")):
                with open(blocks_data, "r", encoding="utf-8") as fp:
                    blocks_data = json.load(fp)
            else:
                with open(blocks_data, "rb") as fp:
                    raw = fp.read()
                try:
                    blocks_data = dec_root(raw, gunzip=True)
                except Exception:
                    try:
                        blocks_data = json.loads(raw.decode("utf-8"))
                    except Exception as exc:
                        raise ValueError("无法读取 blocks_data 文件：%s" % exc)
        else:
            raise ValueError("blocks_data 既不是数据，也不是存在的路径：%s" % blocks_data)

    if isinstance(blocks_data, dict):
        raw_blocks = _export_seq(blocks_data.get("blocks")) if "blocks" in blocks_data else []
        if raw_blocks:
            palette = _export_seq(blocks_data.get("palette"))
            for item in raw_blocks:
                data = _export_mapping(item)
                if not data:
                    continue
                pos = data.get("pos", data.get("position"))
                if pos is None:
                    pos = [data.get("x"), data.get("y"), data.get("z")]
                seq = _export_seq(pos)
                if len(seq) < 3:
                    continue
                value = data.get("block", data.get("state", data.get("Name")))
                if (isinstance(value, tuple) and len(value) == 2
                        and value[0] == T_INT):
                    state_index = _export_int(value)
                    value = palette[state_index] if 0 <= state_index < len(palette) else None
                elif isinstance(value, int) and 0 <= value < len(palette):
                    value = palette[value]
                if value is None:
                    continue
                add_block(seq[0], seq[1], seq[2], value,
                          data.get("nbt", data.get("block_entity", data.get("nbt_data"))))
            top_entities = _export_seq(blocks_data.get("block_entities")) or _export_seq(
                blocks_data.get("BlockEntities")) or _export_seq(blocks_data.get("entities"))
        elif "extras" in blocks_data:
            add_extras(blocks_data.get("extras"))
            top_entities = _export_seq(blocks_data.get("block_entities")) or _export_seq(
                blocks_data.get("BlockEntities")) or _export_seq(blocks_data.get("entities"))
        elif all(isinstance(k, (list, tuple)) and len(k) == 3 for k in blocks_data.keys()):
            for key, value in blocks_data.items():
                add_block(key[0], key[1], key[2], value)
        elif all(isinstance(k, (list, tuple)) and len(k) == 2 for k in blocks_data.keys()):
            add_extras(blocks_data)
        elif "x" in blocks_data and "y" in blocks_data and "z" in blocks_data:
            add_block(blocks_data["x"], blocks_data["y"], blocks_data["z"],
                      blocks_data.get("block", blocks_data.get("state")))
        else:
            raise ValueError("无法识别 blocks_data 字典格式")
    elif isinstance(blocks_data, (list, tuple)):
        if (len(blocks_data) == 2 and isinstance(blocks_data[1], dict)
                and isinstance(blocks_data[0], (list, tuple))):
            add_extras(blocks_data[1])
        else:
            for item in blocks_data:
                data = _export_mapping(item)
                if data:
                    pos = data.get("pos", data.get("position"))
                    if pos is None:
                        pos = [data.get("x"), data.get("y"), data.get("z")]
                    seq = _export_seq(pos)
                    if len(seq) < 3:
                        continue
                    value = data.get("block", data.get("state", data.get("Name")))
                    if value is None:
                        continue
                    add_block(seq[0], seq[1], seq[2], value,
                              data.get("nbt", data.get("block_entity", data.get("nbt_data"))))
                elif isinstance(item, (list, tuple)):
                    if len(item) >= 4:
                        add_block(item[0], item[1], item[2], item[3],
                                  item[4] if len(item) > 4 else None)
                    elif len(item) == 2 and isinstance(item[0], (list, tuple)) and len(item[0]) == 3:
                        add_block(item[0][0], item[0][1], item[0][2], item[1])
                else:
                    raise ValueError("无法识别的方块条目：%r" % (item,))
    else:
        raise ValueError("blocks_data 必须是字典、列表或路径")

    _export_attach_block_entities(by_pos, top_entities)
    if not by_pos:
        raise ValueError("blocks_data 中没有非空气方块")
    return list(by_pos.values())


def _export_prepare(blocks_data):
    records = _export_normalize_blocks(blocks_data)
    records.sort(key=lambda r: (r["y"], r["z"], r["x"]))
    xs = [r["x"] for r in records]
    ys = [r["y"] for r in records]
    zs = [r["z"] for r in records]
    lo = (min(xs), min(ys), min(zs))
    hi = (max(xs), max(ys), max(zs))
    size = (hi[0] - lo[0] + 1, hi[1] - lo[1] + 1, hi[2] - lo[2] + 1)
    return records, lo, hi, size


def _export_write_bytes(output_path, raw):
    path = os.path.abspath(os.path.expanduser(str(output_path)))
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    try:
        with open(tmp, "wb") as fp:
            fp.write(raw)
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
    return path


def export_to_structure_nbt(blocks_data, output_path):
    """
    导出 Java 版 1.13+ 结构方块格式（gzip 压缩的 .nbt）。

    blocks_data 支持：
      - [{"x":0,"y":64,"z":0,"block":"minecraft:stone"}, {"x":1,"y":64,"z":0,"block":"minecraft:glass"}]
      - {(0,64,0): "minecraft:stone", (1,64,0): "minecraft:glass"}
      - {(x,z): [(y0,y1,bid)]}（即 core 的 extras 段列表）
      - {"extras": extras, "block_entities": [NBT 列表]}
      - 世界目录、已有结构 NBT root、或 .json 文件路径
    方块 entry 的 pos 会转换为相对坐标；block entity 的 NBT 会合并到对应
    blocks[].nbt，并移除其中的绝对 x/y/z，避免结构加载时坐标错位。
    """
    records, lo, _hi, size = _export_prepare(blocks_data)
    palette = []
    palette_index = {}
    block_entries = []
    for rec in records:
        key = rec["state"]
        idx = palette_index.get(key)
        if idx is None:
            name, props = _export_state_parts(rec["state"])
            idx = len(palette)
            palette_index[key] = idx
            palette.append(_export_palette_entry(name, props))
        rel = (rec["x"] - lo[0], rec["y"] - lo[1], rec["z"] - lo[2])
        entry = Cmp(pos=Lst([I(rel[0]), I(rel[1]), I(rel[2])], T_INT), state=I(idx))
        tag = _export_block_entity_tag(rec)
        if tag is not None:
            payload = dict(tag[1])
            if "Id" in payload and "id" not in payload:
                payload["id"] = payload.pop("Id")
            entry[1]["nbt"] = Cmp(**payload)
        block_entries.append(entry)
    root = Cmp(
        DataVersion=I(DVER),
        size=Lst([I(size[0]), I(size[1]), I(size[2])], T_INT),
        palette=Lst(palette, T_CMP),
        blocks=Lst(block_entries, T_CMP),
        entities=Lst([], T_CMP),
    )
    raw = gzip.compress(enc_root(*root), 6)
    path = _export_write_bytes(output_path, raw)
    return {"format": "structure_nbt", "path": path, "size": size,
            "blocks": len(block_entries), "palette": len(palette),
            "bytes": len(raw)}


def _export_material_spec(name):
    """按方块名分配稳定的 RGB / 透明度；未知方块用确定性调色板兜底。"""
    base = name.split("[", 1)[0]
    lower = base.lower()
    rules = (
        ("water", (0.10, 0.32, 0.70), 0.62),
        ("lava", (0.95, 0.32, 0.05), 1.0),
        ("grass", (0.24, 0.62, 0.24), 1.0),
        ("leaves", (0.16, 0.48, 0.18), 1.0),
        ("sand", (0.82, 0.77, 0.52), 1.0),
        ("red_sand", (0.66, 0.36, 0.18), 1.0),
        ("snow", (0.92, 0.96, 1.0), 1.0),
        ("ice", (0.52, 0.76, 0.92), 0.75),
        ("glass", (0.60, 0.82, 0.92), 0.42),
        ("quartz", (0.90, 0.88, 0.82), 1.0),
        ("stone", (0.48, 0.48, 0.50), 1.0),
        ("cobble", (0.36, 0.36, 0.38), 1.0),
        ("brick", (0.55, 0.24, 0.16), 1.0),
        ("wood", (0.55, 0.36, 0.18), 1.0),
        ("log", (0.42, 0.28, 0.14), 1.0),
        ("coal", (0.10, 0.10, 0.10), 1.0),
        ("iron", (0.62, 0.64, 0.66), 1.0),
        ("gold", (0.90, 0.72, 0.22), 1.0),
        ("redstone", (0.55, 0.05, 0.05), 1.0),
        ("diamond", (0.25, 0.75, 0.75), 1.0),
        ("emerald", (0.12, 0.68, 0.34), 1.0),
        ("netherrack", (0.45, 0.12, 0.12), 1.0),
        ("end_stone", (0.78, 0.78, 0.48), 1.0),
        ("obsidian", (0.10, 0.06, 0.18), 1.0),
        ("concrete", (0.55, 0.55, 0.55), 1.0),
        ("terracotta", (0.68, 0.42, 0.28), 1.0),
        ("wool", (0.82, 0.82, 0.82), 1.0),
        ("copper", (0.45, 0.62, 0.48), 1.0),
    )
    for needle, color, alpha in rules:
        if needle in lower:
            return color, alpha
    fallback = (
        (0.55, 0.42, 0.30), (0.35, 0.48, 0.58), (0.45, 0.55, 0.35),
        (0.66, 0.45, 0.35), (0.40, 0.40, 0.46), (0.58, 0.58, 0.38),
        (0.30, 0.55, 0.55), (0.62, 0.35, 0.45),
    )
    idx = zlib.crc32(lower.encode("utf-8")) & 0xffffffff
    return fallback[idx % len(fallback)], 1.0


def _export_material_name(name):
    base = name.split("[", 1)[0]
    safe = "".join(ch if ch.isalnum() or ch in "_-" else "_" for ch in base)
    return "mc_%s_%08x" % (safe[:38], zlib.crc32(base.encode("utf-8")) & 0xffffffff)


def export_to_obj(blocks_data, output_dir):
    """
    纯标准库导出 Wavefront OBJ + MTL。

    每个非空气方块都写 8 个顶点；6 个面按邻居占用情况剔除内部面。
    输出目录里生成 model.obj / model.mtl，返回路径和统计信息。
    """
    records, lo, _hi, size = _export_prepare(blocks_data)
    records.sort(key=lambda r: (r["y"], r["z"], r["x"]))
    target = os.path.abspath(os.path.expanduser(str(output_dir)))
    if target.lower().endswith(".obj"):
        obj_path = target
        stem = os.path.splitext(obj_path)[0]
        mtl_path = stem + ".mtl"
    else:
        os.makedirs(target, exist_ok=True)
        obj_path = os.path.join(target, "model.obj")
        mtl_path = os.path.join(target, "model.mtl")
    mtl_name = os.path.basename(mtl_path)

    occupied = {(r["x"], r["y"], r["z"]) for r in records}
    materials = {}
    for rec in records:
        base = rec["name"].split("[", 1)[0]
        if base not in materials:
            materials[base] = _export_material_name(base)

    vertex_lines = []
    face_lines = []
    vertex_count = 0
    face_count = 0
    cube_faces = (
        ((-1, 0, 0), (0, 3, 7, 4)),
        ((1, 0, 0), (1, 5, 6, 2)),
        ((0, -1, 0), (0, 1, 2, 3)),
        ((0, 1, 0), (4, 7, 6, 5)),
        ((0, 0, -1), (0, 4, 5, 1)),
        ((0, 0, 1), (3, 2, 6, 7)),
    )
    for rec in records:
        x = rec["x"] - lo[0]
        y = rec["y"] - lo[1]
        z = rec["z"] - lo[2]
        base = vertex_count + 1
        corners = (
            (x, y, z), (x + 1, y, z),
            (x + 1, y, z + 1), (x, y, z + 1),
            (x, y + 1, z), (x + 1, y + 1, z),
            (x + 1, y + 1, z + 1), (x, y + 1, z + 1),
        )
        for cx, cy, cz in corners:
            vertex_lines.append("v %d %d %d" % (cx, cy, cz))
        vertex_count += 8
        material = materials[rec["name"].split("[", 1)[0]]
        for (dx, dy, dz), face in cube_faces:
            neighbour = (rec["x"] + dx, rec["y"] + dy, rec["z"] + dz)
            if neighbour in occupied:
                continue
            a, b, c, d = face
            face_lines.append("usemtl %s" % material)
            face_lines.append("f %d %d %d %d" % (base + a, base + b, base + c, base + d))
            face_count += 1

    mtl_lines = ["# MC-OSM-Generator material library", ""]
    for base, material in materials.items():
        color, alpha = _export_material_spec(base)
        mtl_lines.append("newmtl %s" % material)
        mtl_lines.append("Ka 0.18 0.18 0.18")
        mtl_lines.append("Kd %.4f %.4f %.4f" % color)
        mtl_lines.append("Ks 0.04 0.04 0.04")
        mtl_lines.append("Ns 8.0")
        mtl_lines.append("d %.4f" % alpha)
        mtl_lines.append("illum 2")
        mtl_lines.append("")
    obj_lines = [
        "# MC-OSM-Generator OBJ export",
        "# size: %d x %d x %d" % size,
        "mtllib %s" % mtl_name,
        "o MinecraftModel",
    ]
    obj_lines.extend(vertex_lines)
    obj_lines.extend(face_lines)
    _export_write_bytes(mtl_path, ("\n".join(mtl_lines) + "\n").encode("utf-8"))
    _export_write_bytes(obj_path, ("\n".join(obj_lines) + "\n").encode("utf-8"))
    return {"format": "obj", "obj": obj_path, "mtl": mtl_path,
            "size": size, "blocks": len(records), "vertices": vertex_count,
            "faces": face_count, "materials": len(materials)}


def export_to_sponge_schem(blocks_data, output_path):
    """导出 Sponge Schematic Version 2（.schem），BlockData 使用 VarInt。"""
    records, lo, _hi, size = _export_prepare(blocks_data)
    records.sort(key=lambda r: (r["y"], r["z"], r["x"]))
    width, height, length = size
    by_pos = {(r["x"], r["y"], r["z"]): r for r in records}
    palette = {"minecraft:air": 0}
    data = bytearray()
    block_entities = []
    for y in range(height):
        for z in range(length):
            for x in range(width):
                rec = by_pos.get((x + lo[0], y + lo[1], z + lo[2]))
                state = rec["state"] if rec else "minecraft:air"
                idx = palette.get(state)
                if idx is None:
                    idx = len(palette)
                    palette[state] = idx
                data += _varint(idx)
                if rec:
                    tag = _export_block_entity_tag(rec)
                    if tag is not None:
                        payload = dict(tag[1])
                        payload.pop("id", None)
                        payload.pop("Id", None)
                        payload.pop("x", None)
                        payload.pop("y", None)
                        payload.pop("z", None)
                        payload["Pos"] = (T_IARR, [x, y, z])
                        payload["Id"] = Str(_export_block_entity_id(rec["name"]))
                        block_entities.append(Cmp(**payload))
    schematic = Cmp(
        Version=I(2),
        DataVersion=I(DVER),
        Width=S(width),
        Height=S(height),
        Length=S(length),
        Offset=Cmp(x=I(0), y=I(0), z=I(0)),
        PaletteMax=I(len(palette)),
        Palette=(T_CMP, {k: I(v) for k, v in palette.items()}),
        BlockData=(T_BARR, bytes(data)),
        BlockEntities=Lst(block_entities, T_CMP),
        Metadata=Cmp(Name=Str(WORLD), Author=Str("mc-mapgen"),
                     Description=Str("OSM %s" % WORLD)),
    )
    raw = gzip.compress(enc_root(T_CMP, {"Schematic": schematic}), 6)
    path = _export_write_bytes(output_path, raw)
    return {"format": "sponge_schem", "path": path, "size": size,
            "blocks": len(records), "palette": len(palette),
            "block_entities": len(block_entities), "bytes": len(raw)}


def _write_datapack_json(path, obj):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, sort_keys=False)
        f.write("\n")
    os.replace(tmp, path)


def export_datapack(world_dir, namespace="mc_osm", structure_name="city",
                    emit=None, include_structure=True):
    """
    生成标准 Java 数据包：
      world/datapacks/mc_osm_city/
        pack.mcmeta
        data/mc_osm/structures/city.nbt
        data/mc_osm/worldgen/structure/city.json
        data/mc_osm/worldgen/template_pool/city.json
        data/mc_osm/worldgen/structure_set/city.json
        README.txt

    /locate structure mc_osm:city 可在新探索区块中定位；
    已存在的地图也可用 /place structure mc_osm:city ~ ~ ~ 直接放置整座城市。
    """
    world_dir = os.path.abspath(world_dir)
    dp_root = os.path.join(world_dir, "datapacks", "mc_osm_city")
    os.makedirs(os.path.join(dp_root, "data", namespace, "structures"), exist_ok=True)
    os.makedirs(os.path.join(dp_root, "data", namespace, "worldgen", "structure"), exist_ok=True)
    os.makedirs(os.path.join(dp_root, "data", namespace, "worldgen", "template_pool"), exist_ok=True)
    os.makedirs(os.path.join(dp_root, "data", namespace, "worldgen", "structure_set"), exist_ok=True)

    _write_datapack_json(os.path.join(dp_root, "pack.mcmeta"), {
        "pack": {
            "pack_format": 26,
            "description": "MC-OSM-Generator city datapack / use /locate structure mc_osm:city"
        }
    })

    structure_path = os.path.join(dp_root, "data", namespace, "structures",
                                  structure_name + ".nbt")
    structure_info = None
    if include_structure:
        try:
            structure_info = export_to_structure_nbt(world_dir, structure_path)
            _emit(emit, "[+] 数据包结构：%d 个方块，%d 种调色板，%.1f KB" % (
                structure_info.get("blocks", 0), structure_info.get("palette", 0),
                structure_info.get("bytes", 0) / 1024.0))
        except Exception as exc:
            _emit(emit, "[!] 数据包结构导出失败：%s" % exc)
            structure_info = None

    _write_datapack_json(
        os.path.join(dp_root, "data", namespace, "worldgen", "structure",
                     structure_name + ".json"), {
            "type": "minecraft:jigsaw",
            "biomes": "#minecraft:is_overworld",
            "step": "surface_structures",
            "spawn_overrides": {},
            "terrain_adaptation": "none",
            "start_pool": "%s:%s" % (namespace, structure_name),
            "size": 1,
            "start_height": {"absolute": 0},
            "project_start_to_heightmap": "WORLD_SURFACE_WG",
            "max_distance_from_center": 128,
            "use_expansion_hack": False
        })
    _write_datapack_json(
        os.path.join(dp_root, "data", namespace, "worldgen", "template_pool",
                     structure_name + ".json"), {
            "name": "%s:%s" % (namespace, structure_name),
            "fallback": "minecraft:empty",
            "elements": [{
                "weight": 1,
                "element": {
                    "element_type": "minecraft:single_pool_element",
                    "location": "%s:%s" % (namespace, structure_name),
                    "processors": "minecraft:empty",
                    "projection": "rigid"
                }
            }]
        })
    _write_datapack_json(
        os.path.join(dp_root, "data", namespace, "worldgen", "structure_set",
                     structure_name + ".json"), {
            "structures": [{"structure": "%s:%s" % (namespace, structure_name),
                            "weight": 1}],
            "placement": {
                "type": "minecraft:random_spread",
                "salt": 20261207,
                "spacing": 32,
                "separation": 8
            }
        })
    with open(os.path.join(dp_root, "README.txt"), "w", encoding="utf-8") as f:
        f.write(
            "MC-OSM-Generator DataPack\n"
            "=========================\n"
            "1. 把整个 mc_osm_city 文件夹放进存档的 datapacks/ 目录；\n"
            "2. /reload；\n"
            "3. /locate structure mc_osm:city 可定位新生成的结构；\n"
            "4. 若想在当前位置直接放置，执行：/place structure mc_osm:city ~ ~ ~\n"
            "5. 结构文件路径：data/mc_osm/structures/city.nbt\n"
        )
    _emit(emit, "[+] 数据包已生成：%s" % dp_root)
    return {"root": dp_root, "structure": structure_info,
            "structure_path": structure_path if structure_info else None,
            "locate": "/locate structure %s:%s" % (namespace, structure_name),
            "place": "/place structure %s:%s ~ ~ ~" % (namespace, structure_name)}


def _chunk_job(task):
    """子进程里跑一单：只吃纯数据，不碰事件循环，也不改全局状态。"""
    if isinstance(task, dict):
        cx, cz = int(task["cx"]), int(task["cz"])
        cols = task.get("cols") or {}
        extras = task.get("extras") or {}
        ents = task.get("ents") or []
        entities = task.get("entities") or []
    else:
        cx, cz, cols, extras, ents = task
        entities = []
    return cx, cz, enc_root(*build_chunk(cx, cz, cols, extras, ents, entities))


def _chunk_runtime_snapshot():
    """Windows spawn 子进程需要显式带过去的内核状态。"""
    names = ["BLOCKS", "PALETTE_PROPS", "SURF", "BIOME", "SEA_LEVEL", "SEA_ON",
             "MIN_SURFACE", "BASE_Y", "DVER", "SEC_MIN", "PLATFORM", "BEACH_BAND",
             "SNOW_LINE", "ROCK_LINE"]
    names.extend(n for n in globals() if n.startswith("BID_"))
    return {n: globals().get(n) for n in names}


def _chunk_worker_init(runtime):
    """在 spawn 出来的子进程里恢复 SURF / BIOME / 海平面等只读运行态。"""
    if runtime:
        globals().update(runtime)


def build_chunks(jobs, workers=1, emit=None, on_result=None, max_workers=None,
                 chunksize=CHUNK_BATCH):
    """
    ProcessPoolExecutor 区块流水线。
    每个 job 是轻量 dict：{"cx","cz","cols","extras","ents","entities"}；
    父进程只负责收 NBT bytes 并汇总 entries，子进程不碰 region 文件。
    使用 executor.map(..., chunksize=16) 批量派发，减少 IPC 开销；
    子进程异常 -> 取消剩余任务并回退串行；touched 去重避免重复计数。
    """
    jobs = list(jobs)
    out = []
    limit = max(1, int(max_workers or workers or 1))

    def handle(result):
        if on_result is not None:
            on_result(result)
        else:
            out.append(result)

    if limit <= 1 or len(jobs) <= 2:
        for j in jobs:
            handle(_chunk_job(j))
        return out

    import multiprocessing as mp
    method = "spawn" if os.name == "nt" else "fork"
    ctx = mp.get_context(method)
    runtime = _chunk_runtime_snapshot() if method == "spawn" else None
    executor = None
    try:
        kwargs = {"max_workers": min(limit, max(1, len(jobs))), "mp_context": ctx}
        if runtime is not None:
            kwargs["initializer"] = _chunk_worker_init
            kwargs["initargs"] = (runtime,)
        executor = ProcessPoolExecutor(**kwargs)
        # executor.map(chunksize=16) 把 16 个任务打包给一个子进程，
        # 显著减少主进程与子进程之间的 pickle/管道通信开销。
        for result in executor.map(_chunk_job, jobs, chunksize=max(1, int(chunksize))):
            handle(result)
        executor.shutdown(wait=True)
        _emit(emit, "[+] 并行编码完成：%d 个区块 / %d 进程" % (
            len(jobs), kwargs["max_workers"]))
        return out
    except Exception as exc:
        _emit(emit, "[!] 并行失败（%s），取消剩余任务并回退串行编码" % type(exc).__name__)
        if executor is not None:
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except TypeError:
                try:
                    executor.shutdown(wait=False)
                except Exception:
                    pass
            except Exception:
                pass
        seen = set()
        for j in jobs:
            cx, cz = (int(j["cx"]), int(j["cz"])) if isinstance(j, dict) else (j[0], j[1])
            if (cx, cz) in seen:
                continue
            seen.add((cx, cz))
            handle(_chunk_job(j))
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


_AIR_NAMES = frozenset(("minecraft:air", "minecraft:cave_air", "minecraft:void_air"))


def _palette_key(entry):
    """把调色板条目压成可比较的 (Name, sorted Properties) 键，保留原条目。"""
    name = entry.get("Name", (T_STR, "minecraft:air"))[1]
    props = entry.get("Properties")
    pv = props[1] if isinstance(props, tuple) and len(props) > 1 else {}
    if not isinstance(pv, dict):
        pv = {}
    pairs = []
    for k, v in pv.items():
        pairs.append((k, v[1] if isinstance(v, tuple) and len(v) > 1 else v))
    return (name, tuple(sorted(pairs)))


def _is_air_entry(entry):
    return _palette_key(entry)[0] in _AIR_NAMES


def _section_states(sec):
    """解出一个 section 的 4096 个方块调色板条目；缺失或损坏时按空气处理。"""
    air = {"Name": (T_STR, "minecraft:air")}
    try:
        bs = sec.get("block_states")
        if not bs:
            return [air] * 4096
        body = bs[1] if isinstance(bs, tuple) else bs
        palette = body.get("palette")
        entries = palette[1][1] if palette else [air]
        if not entries:
            entries = [air]
        data = body.get("data")
        if data and len(entries) > 1:
            arr = unpack(data[1], bits_for(len(entries)), 4096)
        else:
            arr = [0] * 4096
        return [entries[i] if 0 <= i < len(entries) else air for i in arr]
    except Exception:
        return [air] * 4096


def _section_map(root):
    out = {}
    try:
        for sec in root.get("sections", (T_LIST, (T_CMP, [])))[1][1]:
            out[int(sec["Y"][1])] = sec
    except Exception:
        pass
    return out


def _build_merged_section(sy, states, biome):
    """把合并后的方块条目重新编码成一个 section；全空气返回 None。"""
    if not any(not _is_air_entry(e) for e in states):
        return None
    key_to_idx = {}
    palette = []
    indices = []
    for entry in states:
        key = _palette_key(entry)
        idx = key_to_idx.get(key)
        if idx is None:
            idx = len(palette)
            key_to_idx[key] = idx
            palette.append(entry)
        indices.append(idx)
    bs = Cmp(palette=Lst(palette, T_CMP))
    if len(palette) > 1:
        bs[1]["data"] = LArr(pack(indices, bits_for(len(palette))))
    if biome is None:
        biome = Cmp(palette=Lst([Cmp(Name=Str("minecraft:plains"))], T_CMP))
    return Cmp(Y=S(sy), block_states=bs, biomes=biome)


def _heightmaps_for_sections(section_states):
    """按合并后的 section 重算 4 张 Heightmaps，避免新楼高于旧 WORLD_SURFACE。"""
    top = [MIN_SURFACE] * 256
    for sy, states in section_states.items():
        base = sy << 4
        for idx, entry in enumerate(states):
            if _is_air_entry(entry):
                continue
            off = idx & 255
            y = base + (idx >> 8)
            if y > top[off]:
                top[off] = y
    vals = [min(511, max(0, y + 65)) for y in top]
    return Cmp(MOTION_BLOCKING=LArr(pack(vals, 9)),
               MOTION_BLOCKING_NO_LEAVES=LArr(pack(vals, 9)),
               OCEAN_FLOOR=LArr(pack(vals, 9)),
               WORLD_SURFACE=LArr(pack(vals, 9)))


def _entity_pos(ent):
    try:
        return (int(ent["x"][1]), int(ent["y"][1]), int(ent["z"][1]))
    except Exception:
        return None


_PROTECT_BLOCK_SUFFIX = (
    "_bed", "chest", "barrel", "furnace", "blast_furnace", "smoker",
    "hopper", "dispenser", "dropper", "shulker_box", "brewing_stand")


def _is_protected_block_name(name):
    n = str(name)
    return any(n.endswith(sfx) or n == "minecraft:" + sfx for sfx in _PROTECT_BLOCK_SUFFIX)


def _protected_old_coords(old_root, old_secs):
    """
    玩家容器 / 床的绝对坐标保护集：
      - 旧 block_entities 的坐标（箱子、告示牌、熔炉等）；
      - 旧调色板里所有 *_bed 与容器方块。
    新生成即使是非空气，也不覆盖这些坐标。
    """
    protected = set()
    try:
        for ent in old_root.get("block_entities", (T_LIST, (T_CMP, [])))[1][1]:
            pos = _entity_pos(ent)
            if pos is not None:
                protected.add(pos)
    except Exception:
        pass
    for sy, sec in old_secs.items():
        base = int(sy) << 4
        for idx, entry in enumerate(_section_states(sec)):
            name = _palette_key(entry)[0]
            if not name or name in _AIR_NAMES:
                continue
            if _is_protected_block_name(name):
                protected.add((idx & 15, base + (idx >> 8), (idx >> 4) & 15))
    return protected


def merge_chunk_roots(old_root, new_root, protect_player=True,
                      overwrite_existing=False):
    """
    增量安全合并：
      - 旧空气格：新方块非空气就填入；
      - 旧非空气格：默认一律保留（玩家用石头搭的基地也不动）；
      - overwrite_existing=True 时才允许新非空气方块覆盖旧非空气方块；
      - 旧 block_entities 坐标、旧床/箱子/熔炉等容器坐标 -> 永远保留旧方块；
      - 旧区块独有的 section / 旧 block_entities 原样保留。
    返回新的 NBT 根节点，不修改入参。
    """
    old_secs = _section_map(old_root)
    new_secs = _section_map(new_root)
    protected = _protected_old_coords(old_root, old_secs) if protect_player else set()
    merged_secs = []
    states_by_y = {}
    for sy in sorted(set(old_secs) | set(new_secs)):
        old_sec = old_secs.get(sy)
        new_sec = new_secs.get(sy)
        if old_sec is None:
            states = _section_states(new_sec)
            biome = new_sec.get("biomes")
        elif new_sec is None:
            states = _section_states(old_sec)
            biome = old_sec.get("biomes")
        else:
            old_states = _section_states(old_sec)
            new_states = _section_states(new_sec)
            base = int(sy) << 4
            states = []
            for i in range(4096):
                old = old_states[i]
                new = new_states[i]
                if _is_air_entry(old):
                    states.append(new)
                    continue
                coord = (i & 15, base + (i >> 8), (i >> 4) & 15)
                if coord in protected:
                    states.append(old)
                elif _is_air_entry(new):
                    states.append(old)
                elif (overwrite_existing
                      and _palette_key(old) != _palette_key(new)):
                    states.append(new)
                else:
                    states.append(old)
            biome = old_sec.get("biomes", new_sec.get("biomes"))
        sec = _build_merged_section(sy, states, biome)
        if sec is not None:
            merged_secs.append(sec)
            states_by_y[sy] = states

    out = dict(new_root)
    out["sections"] = Lst(merged_secs, T_CMP)
    out["Heightmaps"] = _heightmaps_for_sections(states_by_y)

    old_ents = []
    try:
        old_ents = list(old_root.get("block_entities", (T_LIST, (T_CMP, [])))[1][1])
    except Exception:
        old_ents = []
    new_ents = []
    try:
        new_ents = list(new_root.get("block_entities", (T_LIST, (T_CMP, [])))[1][1])
    except Exception:
        new_ents = []
    old_pos = {_entity_pos(e) for e in old_ents if _entity_pos(e) is not None}
    merged_ents = list(old_ents)
    for ent in new_ents:
        pos = _entity_pos(ent)
        if pos is not None and pos not in old_pos:
            merged_ents.append(ent)
            old_pos.add(pos)
    out["block_entities"] = Lst(merged_ents, T_CMP)

    for key in ("structures", "InhabitedTime", "LastUpdate", "PostProcessing", "isLightOn"):
        if key in old_root:
            out[key] = old_root[key]
    return out


def merge_chunk_bytes(old_bytes, new_bytes, overwrite_existing=False):
    old_root = dec_root(old_bytes, gunzip=False)
    new_root = dec_root(new_bytes, gunzip=False)
    return enc_root(T_CMP, merge_chunk_roots(
        old_root, new_root, overwrite_existing=overwrite_existing))


class SaveWriteError(Exception):
    """存档写不进去（被游戏占用 / 没权限 / 磁盘满）时抛这个。"""


BACKUP_DIR_NAME = ".backup"
BACKUP_KEEP = 5


def backup_region(region_path, backup_dir=None, keep=BACKUP_KEEP, emit=None):
    """
    在正式写入 .mca 前，把旧文件复制到 <world>/.backup/，并只保留最近 keep 份。
    返回备份文件路径；旧文件不存在时返回 None。
    """
    region_path = os.path.abspath(os.path.expanduser(str(region_path)))
    if not os.path.isfile(region_path) or os.path.getsize(region_path) <= 0:
        return None
    if backup_dir is None:
        backup_dir = os.path.join(os.path.dirname(os.path.dirname(region_path)),
                                  BACKUP_DIR_NAME)
    backup_dir = os.path.abspath(os.path.expanduser(str(backup_dir)))
    try:
        os.makedirs(backup_dir, exist_ok=True)
        stamp = time.strftime("%Y%m%d%H%M%S")
        base = os.path.basename(region_path)
        dest = os.path.join(backup_dir, "%s.bak_%s" % (base, stamp))
        n = 1
        while os.path.exists(dest):
            dest = os.path.join(backup_dir, "%s.bak_%s_%d" % (base, stamp, n))
            n += 1
        tmp = dest + ".tmp"
        shutil.copy2(region_path, tmp)
        os.replace(tmp, dest)
        # 多 region 时按「同一 r.x.z.mca」分别保留 keep 份，
        # 避免 r.1.1 的写入把 r.0.0 的历史备份挤掉。
        backups = sorted(
            [os.path.join(backup_dir, f) for f in os.listdir(backup_dir)
             if f.startswith(base + ".bak_")
             and os.path.isfile(os.path.join(backup_dir, f))],
            key=lambda p: os.path.getmtime(p), reverse=True)
        for old in backups[max(1, int(keep)):]:
            try:
                os.remove(old)
            except OSError:
                pass
        _emit(emit, "[i] 时光机备份：%s" % os.path.basename(dest))
        return dest
    except Exception as exc:
        _emit(emit, "[!] 时光机备份失败（%s），继续写入" % type(exc).__name__)
        return None


def list_backups(world_dir):
    """列出 world/.backup 下的 .mca 备份，最新在前。"""
    world_dir = os.path.abspath(os.path.expanduser(str(world_dir)))
    backup_dir = os.path.join(world_dir, BACKUP_DIR_NAME)
    out = []
    if not os.path.isdir(backup_dir):
        return out
    for name in os.listdir(backup_dir):
        if ".bak_" not in name or name.endswith(".tmp"):
            continue
        path = os.path.join(backup_dir, name)
        if not os.path.isfile(path):
            continue
        try:
            st = os.stat(path)
        except OSError:
            continue
        out.append({"name": name, "path": path, "size": st.st_size,
                    "mtime": st.st_mtime})
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


def restore_backup(world_dir, backup_path):
    """把指定备份原子复制回 world/region/<原文件名>；返回目标路径。"""
    world_dir = os.path.abspath(os.path.expanduser(str(world_dir)))
    backup_path = os.path.abspath(os.path.expanduser(str(backup_path)))
    backup_root = os.path.join(world_dir, BACKUP_DIR_NAME)
    if os.path.commonpath([backup_path, backup_root]) != backup_root:
        raise ValueError("备份文件不在该世界的 .backup 目录中")
    name = os.path.basename(backup_path)
    if ".bak_" not in name:
        raise ValueError("备份文件名不合法")
    region_name = name.split(".bak_", 1)[0]
    if not region_name.endswith(".mca"):
        raise ValueError("备份不是 .mca 文件")
    target = os.path.join(world_dir, "region", region_name)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    tmp = target + ".restore_tmp"
    shutil.copy2(backup_path, tmp)
    os.replace(tmp, target)
    return target


def write_region(path, entries, incremental=False, merge_indices=None,
                 incremental_overwrite=False, backup=True):
    """
    写 region 文件。

    incremental=True 时先读取磁盘上的旧区块，对 merge_indices 指定的区块做
    逐方块安全合并；默认只填旧空气格，所有旧非空气方块（包括玩家基地）保留。
    旧箱子 / 床 / 容器坐标额外保护，未指定的旧区块原样保留。
    incremental_overwrite=True 时才允许新非空气方块覆盖旧非空气方块。
    backup=True 时，覆盖已有 .mca 前自动写一份 .backup 快照（最多 5 份）。
    merge_indices 为 None 时合并 entries 里的所有区块（供直接调用本函数的场景）。
    """
    if backup:
        backup_region(path)
    if incremental:
        old_entries = read_region(path)
        merged = dict(entries)
        targets = set(merged) if merge_indices is None else set(merge_indices)
        for idx in targets:
            if idx not in old_entries or idx not in merged:
                continue
            data, ts = merged[idx]
            try:
                data = merge_chunk_bytes(old_entries[idx][0], data,
                                         overwrite_existing=incremental_overwrite)
            except Exception as exc:
                raise SaveWriteError("区块 %d 增量合并失败（%s），已停止写入以保护旧存档"
                                     % (idx, type(exc).__name__))
            merged[idx] = (data, ts)
        for idx, value in old_entries.items():
            if idx not in merged:
                merged[idx] = value
        entries = merged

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
    # 先写同目录临时文件，再原子替换：写到一半断电 / 磁盘满也不会毁掉旧存档。
    tmp_path = path + ".tmp"
    try:
        with open(tmp_path, "wb") as f:
            f.write(bytes(head) + bytes(body))
        os.replace(tmp_path, path)
    except PermissionError:
        raise SaveWriteError("无法写入存档目录，请检查 Minecraft 是否正在运行"
                             "锁定了文件，或换一个路径再试")
    except OSError as exc:
        raise SaveWriteError("无法写入存档目录（%s），请检查磁盘空间、"
                             "路径权限，或换一个路径再试" % exc)
    finally:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
    return len(head) + len(body)


def chunk_index(cx, cz):
    return (cx & 31) + ((cz & 31) << 5)


def region_file(world_dir, cx, cz):
    """按全局区块坐标返回 region 文件路径；支持 2048 大图的多 region。"""
    return os.path.join(world_dir, "region", "r.%d.%d.mca" % (cx >> 5, cz >> 5))


def region_files(world_dir):
    """列出存档里的全部 region 文件，按坐标排序，便于自检/融合/导出。"""
    files = glob.glob(os.path.join(world_dir, "region", "r.*.*.mca"))
    def key(path):
        name = os.path.basename(path)
        try:
            a, b = name[2:-4].split(".")
            return (int(a), int(b))
        except Exception:
            return (0, 0)
    return sorted(files, key=key)


class ChunkSpool:
    """
    大图防 OOM 的分块落盘容器。

    接口与 dict 基本一致（get/setitem/contains/len/items/values），但每个区块的
    数据在缓存超过阈值时立刻 pickle 到临时目录，内存中只保留最近访问的少量列。
    这样 2048x2048 也不需要在内存里同时持有几百万个建筑/道路列。
    """

    def __init__(self, width=0, root=None, cache_limit=None):
        self.width = int(width or 0)
        self.root = root or tempfile.mkdtemp(prefix="mc_osm_spool_")
        os.makedirs(self.root, exist_ok=True)
        self.cache_limit = int(cache_limit or SPOOL_CACHE_LIMIT)
        self.cache = {}
        self.files = {}
        self.count = 0
        self.seq = 0
        self.lock = threading.RLock()

    def _ck(self, key):
        return (int(key[0]) >> 4, int(key[1]) >> 4)

    def _path(self, cx, cz):
        self.seq += 1
        return os.path.join(self.root, "c_%d_%d_%d.pkl" % (cx, cz, self.seq))

    def _save_group(self, cx, cz, mapping):
        if not mapping:
            return
        path = self._path(cx, cz)
        with open(path, "wb") as f:
            pickle.dump(mapping, f, protocol=4)
        self.files.setdefault((cx, cz), []).append(path)

    def _flush(self, force=False):
        with self.lock:
            if not self.cache:
                return
            if not force and len(self.cache) < self.cache_limit:
                return
            groups = {}
            for key, value in self.cache.items():
                groups.setdefault(self._ck(key), {})[key] = value
            for (cx, cz), mapping in groups.items():
                self._save_group(cx, cz, mapping)
            self.cache.clear()

    def _load_chunk(self, cx, cz):
        out = {}
        for path in self.files.get((cx, cz), []):
            try:
                with open(path, "rb") as f:
                    data = pickle.load(f)
                if isinstance(data, dict):
                    out.update(data)
            except Exception:
                continue
        return out

    def get(self, key, default=None):
        with self.lock:
            if key in self.cache:
                return self.cache[key]
            ck = self._ck(key)
            data = self._load_chunk(ck[0], ck[1])
            if key in data:
                # 只缓存本次访问的列，避免把整个区块重新塞回内存
                self.cache[key] = data[key]
                return data[key]
            return default

    def __getitem__(self, key):
        value = self.get(key, _MISSING)
        if value is _MISSING:
            raise KeyError(key)
        return value

    def __setitem__(self, key, value):
        with self.lock:
            if key not in self.cache and key not in self:
                self.count += 1
            self.cache[key] = value
            self._flush()

    def __contains__(self, key):
        with self.lock:
            if key in self.cache:
                return True
            ck = self._ck(key)
            return key in self._load_chunk(ck[0], ck[1])

    def __len__(self):
        return int(self.count)

    def setdefault(self, key, default):
        with self.lock:
            cur = self.get(key, _MISSING)
            if cur is not _MISSING:
                return cur
            self[key] = default
            return default

    def chunk_items(self, cx, cz):
        """返回一个区块的全部列（世界坐标键）；用于写区块时按需加载。"""
        with self.lock:
            data = self._load_chunk(cx, cz)
            for key, value in self.cache.items():
                if self._ck(key) == (cx, cz):
                    data[key] = value
            return data

    def purge_chunk(self, cx, cz):
        """
        删除一个区块已经落盘的 pickle 与内存缓存。

        流式写盘在 Region 的 .mca 生成后调用它，确保 extras/ground 不会因为
        临时缓存文件越积越多而把磁盘或 RSS 撑爆；返回值是释放的列数。
        """
        cx, cz = int(cx), int(cz)
        with self.lock:
            file_data = self._load_chunk(cx, cz)
            cache_keys = [key for key in self.cache if self._ck(key) == (cx, cz)]
            released = set(file_data) | set(cache_keys)
            for key in cache_keys:
                self.cache.pop(key, None)
            paths = self.files.pop((cx, cz), [])
            for path in paths:
                try:
                    os.remove(path)
                except OSError:
                    pass
            self.count = max(0, int(self.count) - len(released))
            return len(released)

    def purge_region(self, rx, rz):
        """删除一个 32x32 区块 Region 的全部列缓存，返回释放的列数。"""
        rx, rz = int(rx), int(rz)
        chunks = set()
        with self.lock:
            for cx, cz in list(self.files.keys()):
                if (cx >> 5, cz >> 5) == (rx, rz):
                    chunks.add((cx, cz))
            for key in list(self.cache.keys()):
                chunks.add(self._ck(key))
        released = 0
        for cx, cz in chunks:
            if (cx >> 5, cz >> 5) != (rx, rz):
                continue
            released += self.purge_chunk(cx, cz)
        return released

    def items(self):
        # 按区块遍历，避免一次性构造全量 dict
        width = self.width or MAP_W
        for cz in range(0, max(1, width), 16):
            for cx in range(0, max(1, width), 16):
                for key, value in self.chunk_items(cx >> 4, cz >> 4).items():
                    yield key, value

    def values(self):
        for _key, value in self.items():
            yield value

    def clear(self):
        with self.lock:
            self.cache.clear()
            for paths in self.files.values():
                for path in paths:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
            self.files.clear()
            self.count = 0

    def flush(self):
        self._flush(force=True)

    def cleanup(self):
        try:
            self.flush()
        except Exception:
            pass
        shutil.rmtree(self.root, ignore_errors=True)


_MISSING = object()


def existing_surface(path):
    """
    读出已有区块的 WORLD_SURFACE 高度，供 FIT_EXISTING 融合用。
    path 可以是单个 .mca，也可以是存档目录（自动扫描全部 r.*.*.mca）。
    2048 大图必须用目录形式，否则只会读到 r.0.0。
    """
    out = {}
    if os.path.isdir(path):
        files = region_files(path)
    else:
        files = [path]
    for region_path in files:
        try:
            entries = read_region(region_path)
        except Exception:
            continue
        for idx, (data, ts) in entries.items():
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


def export_bundle(world_dir, bundle_path=None, preview_path=None,
                  schematic_path=None, level_name=None):
    """
    一键下载包：world 文件夹 + 根目录 preview.png + 可选 .schem + 安装说明。
    和 export_zip 的区别是它把“打开游戏需要的全部东西”放在一个压缩包里，
    适合浏览器 / 桌面端的一次点击下载。
    """
    world_dir = os.path.abspath(world_dir)
    base = os.path.basename(world_dir.rstrip(os.sep)) or (level_name or "OSMWorld")
    if bundle_path is None:
        bundle_path = os.path.join(tempfile.gettempdir(), base + "-bundle.zip")
    os.makedirs(os.path.dirname(os.path.abspath(bundle_path)) or ".",
                exist_ok=True)
    preview_path = preview_path or os.path.join(world_dir, "preview.png")
    n = 0
    with zipfile.ZipFile(bundle_path, "w", zipfile.ZIP_DEFLATED,
                         compresslevel=6) as zf:
        for root, dirs, files in os.walk(world_dir):
            dirs[:] = [d for d in dirs if d not in (".backup", "__pycache__")]
            for fn in sorted(files):
                if fn in ("session.lock", "preview.png") and root == world_dir:
                    continue
                fp = os.path.join(root, fn)
                arc = os.path.join(base, os.path.relpath(fp, world_dir))
                zf.write(fp, arc)
                n += 1
        if preview_path and os.path.isfile(preview_path):
            zf.write(preview_path, "preview.png")
            n += 1
        if schematic_path and os.path.isfile(schematic_path):
            zf.write(schematic_path, os.path.basename(schematic_path))
            n += 1
        readme = (
            "MC-OSM-Generator 一键下载包\n"
            "===========================\n\n"
            "1. 解压本压缩包。\n"
            "2. 把 %s 文件夹整个放进 .minecraft/saves/。\n"
            "3. 启动 Minecraft Java Edition 1.20.4，选择存档 %s 进入。\n\n"
            "preview.png 是俯视预览；如果包内有 .schem，可用 WorldEdit / Litematica 粘贴。\n"
            "更多说明见 https://github.com/cyrus8765/MC-OSM-Generator\n"
        ) % (base, base)
        zf.writestr("安装说明.txt", readme)
        n += 1
    return {
        "bundle_path": bundle_path,
        "bundle_bytes": os.path.getsize(bundle_path),
        "files": n,
    }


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

# ============================================================================
# 网络管家 / 卫星底图 / 本地缓存
# ============================================================================

_PROXY_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
               "ALL_PROXY", "all_proxy")


@contextmanager
def _temporary_proxy(proxy):
    """在 generate_world 期间临时注入代理，退出时原样恢复用户环境。"""
    old = {k: os.environ.get(k) for k in _PROXY_KEYS}
    try:
        if proxy:
            value = str(proxy).strip()
            if value:
                for key in _PROXY_KEYS[:4]:
                    os.environ[key] = value
        yield
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def detect_proxy_candidates(ports=None, timeout=0.08):
    """探测本机常见代理端口，返回去重后的 http://127.0.0.1:port 列表。"""
    found = []
    for key in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        value = os.environ.get(key)
        if value and value not in found:
            found.append(value)
    ports = ports or (7890, 7891, 7897, 1080, 10809, 1087,
                      8080, 8888, 3128, 2080, 8118)
    for port in ports:
        try:
            with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
                url = "http://127.0.0.1:%d" % int(port)
                if url not in found:
                    found.append(url)
        except Exception:
            continue
    return found


def clear_osm_cache(cache_dir, emit=None):
    """清理本工具的 Overpass 缓存；返回 (文件数, 释放字节数)。"""
    if not cache_dir:
        return 0, 0
    cache_dir = os.path.abspath(os.path.expanduser(str(cache_dir)))
    if not os.path.isdir(cache_dir):
        return 0, 0
    count = 0
    total = 0
    patterns = ("osm_v2_*.json", "osm_v2_*.tmp", "*.osm.tmp")
    seen = set()
    try:
        import glob
        for pattern in patterns:
            for path in glob.glob(os.path.join(cache_dir, pattern)):
                if path in seen or not os.path.isfile(path):
                    continue
                seen.add(path)
                try:
                    total += os.path.getsize(path)
                    os.remove(path)
                    count += 1
                except OSError:
                    pass
    except Exception:
        pass
    _emit(emit, "[+] 缓存清理：%d 个文件，释放 %.1f KB" % (count, total / 1024.0))
    return count, total


def _lonlat_to_tile(lon, lat, zoom):
    n = float(1 << int(zoom))
    x = (float(lon) + 180.0) / 360.0 * n
    lat = max(-85.05112878, min(85.05112878, float(lat)))
    rad = math.radians(lat)
    y = (1.0 - math.log(math.tan(rad) + 1.0 / math.cos(rad)) / math.pi) / 2.0 * n
    return x, y


def fetch_satellite_image(bbox, output_path, size=640, zoom=None, emit=None):
    """
    下载真实卫星底图并裁剪到 bbox，供 GUI 生成“生成图 / 卫星图”对比滑块。
    使用 Esri World Imagery 公共瓦片；失败抛异常，由 GUI 降级为只显示生成图。
    """
    try:
        from PIL import Image
    except ImportError:
        raise RuntimeError("缺少 Pillow，无法生成卫星对比图")
    south, west, north, east = [float(v) for v in bbox]
    if not (south < north and west < east):
        raise ValueError("bbox 无效")
    if Image is None:
        raise RuntimeError("缺少 Pillow")
    if zoom is None:
        zoom = 17
        while zoom > 10:
            x0, y0 = _lonlat_to_tile(west, north, zoom)
            x1, y1 = _lonlat_to_tile(east, south, zoom)
            if (math.floor(x1) - math.floor(x0) + 1) * (math.floor(y1) - math.floor(y0) + 1) <= 16:
                break
            zoom -= 1
    zoom = int(zoom)
    x0f, y0f = _lonlat_to_tile(west, north, zoom)
    x1f, y1f = _lonlat_to_tile(east, south, zoom)
    x0, y0 = int(math.floor(x0f)), int(math.floor(y0f))
    x1, y1 = int(math.floor(x1f)), int(math.floor(y1f))
    n = 1 << zoom
    x0 = max(0, min(n - 1, x0)); x1 = max(0, min(n - 1, x1))
    y0 = max(0, min(n - 1, y0)); y1 = max(0, min(n - 1, y1))
    if x1 < x0: x0, x1 = x1, x0
    if y1 < y0: y0, y1 = y1, y0
    cols, rows = x1 - x0 + 1, y1 - y0 + 1
    mosaic = Image.new("RGB", (cols * 256, rows * 256), (18, 24, 32))
    got = 0
    errors = []
    headers = {"User-Agent": "MC-OSM-Generator/1.7 (+https://github.com/cyrus8765/MC-OSM-Generator)",
               "Accept": "image/avif,image/webp,image/png,image/*,*/*;q=0.8"}
    for ty in range(y0, y1 + 1):
        for tx in range(x0, x1 + 1):
            urls = [
                "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/%d/%d/%d" % (zoom, ty, tx),
                "https://tile.openstreetmap.org/%d/%d/%d.png" % (zoom, tx, ty),
            ]
            for url in urls:
                try:
                    req = urllib.request.Request(url, headers=headers)
                    with urllib.request.urlopen(req, timeout=18) as resp:
                        raw = resp.read()
                    tile = Image.open(BytesIO(raw)).convert("RGB")
                    tile = tile.resize((256, 256), Image.LANCZOS)
                    mosaic.paste(tile, ((tx - x0) * 256, (ty - y0) * 256))
                    got += 1
                    errors = []
                    break
                except Exception as exc:
                    errors.append("%s: %s" % (type(exc).__name__, str(exc)[:100]))
            if errors:
                _emit(emit, "[!] 卫星瓦片 %d/%d 下载失败：%s" % (tx, ty, errors[-1]))
    if got == 0:
        raise RuntimeError("卫星瓦片全部下载失败：%s" % (errors[-1] if errors else "unknown"))
    left = int(round((x0f - x0) * 256))
    top = int(round((y0f - y0) * 256))
    right = int(round((x1f - x0) * 256))
    bottom = int(round((y1f - y0) * 256))
    left = max(0, min(mosaic.width - 1, left)); top = max(0, min(mosaic.height - 1, top))
    right = max(left + 1, min(mosaic.width, right)); bottom = max(top + 1, min(mosaic.height, bottom))
    crop = mosaic.crop((left, top, right, bottom))
    crop = crop.resize((int(size), int(size)), Image.LANCZOS)
    output_path = os.path.abspath(os.path.expanduser(str(output_path)))
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    tmp = output_path + ".tmp"
    crop.save(tmp, "PNG")
    os.replace(tmp, output_path)
    _emit(emit, "[+] 卫星底图：%s（%d 块瓦片，zoom %d）" % (output_path, got, zoom))
    return {"path": output_path, "zoom": zoom, "tiles": got,
            "provider": "Esri World Imagery / OSM fallback"}

def load_plugins(plugin_dir=None, emit=None):
    """
    扫描根目录 plugins/ 下的所有 .py，动态导入并返回模块列表。
    单个插件导入失败只记录日志，不影响主生成流程。
    """
    base = plugin_dir or os.path.join(os.path.dirname(os.path.abspath(__file__)), "plugins")
    if not os.path.isdir(base):
        return []
    modules = []
    for fn in sorted(os.listdir(base)):
        if not fn.endswith(".py") or fn.startswith("_"):
            continue
        path = os.path.join(base, fn)
        name = "mc_osm_plugin_" + os.path.splitext(fn)[0]
        try:
            spec = importlib.util.spec_from_file_location(name, path)
            if spec is None or spec.loader is None:
                raise ImportError("无法创建模块 spec")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if callable(getattr(mod, "generate", None)):
                modules.append(mod)
                _emit(emit, "[+] 插件已加载：%s" % fn)
            else:
                _emit(emit, "[!] 插件缺少 generate(extras, H, proj)：%s" % fn)
        except Exception as exc:
            _emit(emit, "[!] 插件导入失败 %s：%s" % (fn, type(exc).__name__))
    return modules



# ============================================================================
# 插件生命周期 / 插件市场运行时（v2.1.3）
# ============================================================================
PLUGIN_API_VERSION = "1.0"
PLUGIN_STAGES = ("before_terrain", "after_terrain", "after_buildings",
                 "before_write", "after_write")
PLUGIN_SKIP_FILES = frozenset(("__init__.py", "plugin_template.py"))
PLUGIN_CONFIG_VERSION = 1


class GenerationCancelled(Exception):
    """用户主动跳过当前生成任务时抛出的协作式中断信号。"""


def _check_cancel(cancel_callback=None, emit=None, where=""):
    """在安全节点检查取消标志；True 时抛出 GenerationCancelled。"""
    if cancel_callback is None:
        return False
    try:
        cancelled = bool(cancel_callback())
    except Exception:
        return False
    if cancelled:
        if emit:
            _emit(emit, "[!] 收到跳过请求，正在安全中断当前任务%s" % (
                ("（%s）" % where) if where else ""))
        raise GenerationCancelled("用户跳过当前任务")


class PluginAPI:
    """
    传给插件的受控 API 上下文。

    插件不要直接改 core 的全局变量；需要写方块时用 add_block/add_column，
    需要箱子时用 add_chest。这样插件在普通 dict 和流式 ChunkSpool 两种
    后端下都能工作，也不会把主流程的统计逻辑弄乱。
    """

    def __init__(self, stage="unknown", context=None, manager=None, emit=None):
        ctx = context or {}
        self.stage = str(stage)
        self.manager = manager
        self.bbox = tuple(ctx.get("bbox") or (0.0, 0.0, 0.0, 0.0))
        self.size = int(ctx.get("size") or MAP_SIZE or 0)
        self.width = int(ctx.get("width") or MAP_W or 0)
        self.H = ctx.get("H")
        self.extras = ctx.get("extras")
        self.proj = ctx.get("proj")
        self.roads = ctx.get("roads") or []
        self.road_cells = ctx.get("road_cells") or set()
        self.buildings = ctx.get("buildings") or []
        self.block_entities = ctx.get("block_entities")
        if self.block_entities is None:
            self.block_entities = BLOCK_ENTITIES
        self.world_dir = ctx.get("world_dir") or ""
        self.level_name = ctx.get("level_name") or ""
        self.seed = ctx.get("seed")
        self.emit = emit or ctx.get("emit")
        self.meta = dict(ctx.get("meta") or {})
        self.plugin_id = str(ctx.get("plugin_id") or "")
        self.settings = dict(ctx.get("settings") or {})
        self._rng = random.Random(
            int(self.seed if self.seed is not None else SEED) ^ 0x5A17)

    def setting(self, key, default=None):
        """安全读取当前插件的参数值。"""
        return self.settings.get(str(key), default)

    def log(self, message, level="info"):
        """插件日志：error 用 [x] 让 GUI 显示红色，warn 用 [!]，其余用 [i]。"""
        prefix = {"error": "[x]", "warn": "[!]", "info": "[i]"}.get(
            str(level).lower(), "[i]")
        _emit(self.emit, "%s [插件] %s" % (prefix, message))

    @staticmethod
    def _normalize_block_name(name):
        text = str(name or "").strip()
        if not text:
            return "minecraft:air"
        if ":" not in text:
            return "minecraft:" + text
        return text

    def block_id(self, name):
        """把 minecraft:xxx（可省略命名空间）转成当前 BLOCKS 的 id。"""
        return NAME2BID.get(self._normalize_block_name(name))

    def block_name(self, bid):
        try:
            return BLOCKS[int(bid)]
        except Exception:
            return "minecraft:air"

    def height(self, x, z):
        if self.H is None:
            return None
        try:
            return int(self.H[int(z)][int(x)])
        except Exception:
            return None

    def in_bounds(self, x, z):
        return 0 <= int(x) < self.width and 0 <= int(z) < self.width

    def add_block(self, x, y, z, block, replace=False):
        """在指定坐标追加一个方块；block 可以是 BLOCKS id 或方块名。"""
        if self.extras is None:
            raise RuntimeError("当前阶段没有 extras，不能在 %s 阶段写方块" % self.stage)
        x, y, z = int(x), int(y), int(z)
        if not self.in_bounds(x, z):
            return None
        if isinstance(block, str):
            bid = self.block_id(block)
            if bid is None:
                raise ValueError("未知方块：%s" % block)
        else:
            bid = int(block)
        if not (0 < bid < len(BLOCKS)):
            raise ValueError("方块 id 越界：%s" % bid)
        key = (x, z)
        segs = list(self.extras.get(key, []) or [])
        if replace:
            kept = []
            for a, b, old in segs:
                a, b = int(a), int(b)
                if y < a or y > b:
                    kept.append((a, b, old))
                else:
                    if a <= y - 1:
                        kept.append((a, y - 1, old))
                    if y + 1 <= b:
                        kept.append((y + 1, b, old))
            segs = kept
        else:
            # 同一坐标同一方块已经存在就不重复写；不同方块后写覆盖先写。
            for a, b, old in segs:
                if int(a) <= y <= int(b) and int(old) == bid:
                    return bid
        segs.append((y, y, bid))
        self.extras[key] = segs
        return bid

    def add_column(self, x, z, y0, y1, block, replace=False):
        """从 y0 到 y1 写一整段；逐格调用 add_block，兼容 ChunkSpool。"""
        if int(y1) < int(y0):
            return 0
        count = 0
        for y in range(int(y0), int(y1) + 1):
            if self.add_block(x, y, z, block, replace=replace) is not None:
                count += 1
        return count

    def add_chest(self, x, y, z, items=None, loot_table=None):
        """放一个带战利品表的箱子；items 为 [(slot, 物品名, 数量)]。"""
        bid = self.block_id("minecraft:chest")
        if bid is None:
            raise RuntimeError("当前方块表没有 chest")
        self.add_block(x, y, z, bid, replace=True)
        if items is None:
            items = loot_items(self._rng)
        if loot_table:
            self.block_entities[(int(x), int(z))] = {
                "y": int(y), "loot_table": str(loot_table),
                "loot_seed": int(self._rng.randrange(1, 2147483647)),
                "items": list(items or [])}
        else:
            self.block_entities[(int(x), int(z))] = {
                "y": int(y), "items": list(items or [])}
        return bid

    def add_beacon(self, x, y, z):
        bid = self.block_id("minecraft:beacon")
        if bid is None:
            raise RuntimeError("当前方块表没有 beacon")
        self.add_block(x, y, z, bid, replace=True)
        return bid


class PluginManager:
    """
    插件热加载与生命周期管理器。

    - 扫描 plugins/*.py，importlib 动态加载；
    - 文件 mtime 变化时 reload，无需重启；
    - 每个插件的导入 / run / 生命周期回调都被 try-except 隔离；
    - enabled_plugins 由 config.json 提供；None 表示全部启用，[] 表示全部关闭。
    """

    def __init__(self, plugin_dir=None, enabled=None, emit=None, settings=None):
        self.plugin_dir = os.path.abspath(os.path.expanduser(
            plugin_dir or os.path.join(os.path.dirname(os.path.abspath(__file__)), "plugins")))
        self.emit = emit
        self.enabled = None if enabled is None else {str(v) for v in enabled}
        self.modules = {}
        self.metadata = {}
        self.errors = {}
        self.file_state = {}
        self.last_ran = []
        self.lock = threading.RLock()
        self.config_path = os.path.join(self.plugin_dir, "config.json")
        self.config = self._read_config()
        self.runtime_settings = {}
        if isinstance(settings, dict):
            for key, value in settings.items():
                if isinstance(value, dict):
                    self.runtime_settings[str(key)] = dict(value)
        try:
            os.makedirs(self.plugin_dir, exist_ok=True)
        except OSError:
            pass
        self.scan(force=True)
        self._sync_config(save=True)

    def _read_config(self):
        """读取 plugins/config.json；兼容旧版扁平 {stem: {key: value}}。"""
        raw = None
        try:
            if os.path.isfile(self.config_path):
                with open(self.config_path, "r", encoding="utf-8") as fp:
                    raw = json.load(fp)
        except Exception:
            raw = None
        if not isinstance(raw, dict):
            return {"schema_version": PLUGIN_CONFIG_VERSION, "plugins": {}}
        plugins = raw.get("plugins")
        if not isinstance(plugins, dict):
            # 旧格式：顶层直接是插件名 -> 参数值
            plugins = {}
            for key, value in raw.items():
                if key in ("schema_version", "version", "updated"):
                    continue
                if isinstance(value, dict):
                    plugins[key] = {"values": dict(value)}
        clean = {}
        for stem, entry in plugins.items():
            if not isinstance(entry, dict):
                continue
            if isinstance(entry.get("values"), dict):
                values = dict(entry["values"])
            else:
                values = dict(entry)
                values.pop("schema", None)
            clean[str(stem)] = {
                "schema": entry.get("schema") if isinstance(entry.get("schema"), list) else [],
                "values": values,
            }
        return {"schema_version": PLUGIN_CONFIG_VERSION, "plugins": clean}

    def _save_config(self, config=None):
        """原子写入 plugins/config.json，失败只记日志不打断生成。"""
        data = config if isinstance(config, dict) else self.config
        try:
            os.makedirs(self.plugin_dir, exist_ok=True)
            tmp = self.config_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fp:
                json.dump(data, fp, ensure_ascii=False, indent=2)
                fp.write("\n")
            os.replace(tmp, self.config_path)
            return True
        except Exception as exc:
            self._log("插件参数写入失败：%s" % exc, "error")
            return False

    @staticmethod
    def _normalize_schema(raw):
        """把插件模块里的 PLUGIN_CONFIG 统一成 GUI 可渲染的字段列表。"""
        if isinstance(raw, dict):
            items = []
            for key, value in raw.items():
                spec = dict(value) if isinstance(value, dict) else {"default": value}
                spec.setdefault("key", key)
                items.append(spec)
        elif isinstance(raw, (list, tuple)):
            items = [dict(item) for item in raw if isinstance(item, dict)]
        else:
            return []
        out = []
        for spec in items:
            key = str(spec.get("key") or spec.get("name") or "").strip()
            if not key:
                continue
            label = str(spec.get("label") or spec.get("title") or key)
            kind = str(spec.get("type") or spec.get("kind") or "").strip().lower()
            default = spec.get("default", "")
            if kind in ("bool", "boolean", "switch"):
                kind = "bool"
                default = bool(default)
            elif kind in ("int", "integer"):
                kind = "int"
                try:
                    default = int(default if default not in (None, "") else 0)
                except (TypeError, ValueError):
                    default = 0
            elif kind in ("float", "number", "double"):
                kind = "float"
                try:
                    default = float(default if default not in (None, "") else 0)
                except (TypeError, ValueError):
                    default = 0.0
            elif kind in ("choice", "select", "enum", "option"):
                kind = "choice"
            elif kind in ("text", "multiline", "textarea"):
                kind = "text"
                default = "" if default is None else str(default)
            elif kind in ("str", "string", ""):
                kind = "str" if isinstance(default, str) else (
                    "float" if isinstance(default, float) else "int"
                    if isinstance(default, int) and not isinstance(default, bool) else "str")
                default = "" if default is None else default
            choices = spec.get("choices", spec.get("options", []))
            if isinstance(choices, dict):
                choices = [{"value": k, "label": v} for k, v in choices.items()]
            elif isinstance(choices, (list, tuple)):
                choices = [
                    dict(c) if isinstance(c, dict) else {"value": c, "label": str(c)}
                    for c in choices
                ]
            else:
                choices = []
            if kind == "choice" and not choices:
                kind = "str"
            item = {
                "key": key,
                "label": label,
                "type": kind,
                "default": default,
                "help": str(spec.get("help") or spec.get("description") or ""),
                "placeholder": str(spec.get("placeholder") or ""),
            }
            if choices:
                item["choices"] = choices
            for bound in ("min", "max", "step"):
                if spec.get(bound) is not None:
                    try:
                        item[bound] = (int(spec[bound]) if kind == "int"
                                       else float(spec[bound]))
                    except (TypeError, ValueError):
                        pass
            out.append(item)
        return out

    def _module_schema(self, stem):
        module = self.modules.get(str(stem))
        if module is None:
            return []
        return self._normalize_schema(getattr(module, "PLUGIN_CONFIG", None))

    def _sync_config(self, save=False):
        """把模块里的参数定义同步到 config.json，并补齐默认值。"""
        with self.lock:
            plugins = self.config.setdefault("plugins", {})
            changed = False
            for stem in self.metadata:
                schema = self._module_schema(stem)
                if not schema:
                    continue
                entry = plugins.get(stem)
                if not isinstance(entry, dict):
                    entry = {}
                old_schema = entry.get("schema")
                if schema != old_schema:
                    entry["schema"] = schema
                    changed = True
                values = entry.get("values")
                if not isinstance(values, dict):
                    values = {}
                    changed = True
                for spec in schema:
                    key = spec["key"]
                    if key not in values:
                        values[key] = spec.get("default")
                        changed = True
                entry["values"] = values
                plugins[stem] = entry
            if changed and save:
                self._save_config()
            return changed

    def get_config_schema(self, stem):
        """返回插件参数定义；优先读 config.json，其次读模块 PLUGIN_CONFIG。"""
        stem = str(stem)
        entry = (self.config.get("plugins") or {}).get(stem) or {}
        schema = self._normalize_schema(entry.get("schema"))
        if not schema:
            schema = self._module_schema(stem)
        return schema

    def _settings_key(self, stem):
        stem = str(stem)
        module = self.modules.get(stem)
        pid = str(getattr(module, "PLUGIN_ID", "") or "") if module else ""
        return pid

    def get_settings(self, stem):
        """返回插件当前参数；config.json 值 + 本次生成的运行时覆盖。"""
        stem = str(stem)
        schema = self.get_config_schema(stem)
        entry = (self.config.get("plugins") or {}).get(stem) or {}
        values = dict(entry.get("values") or {})
        out = {}
        for spec in schema:
            key = spec["key"]
            out[key] = values.get(key, spec.get("default"))
        pid = self._settings_key(stem)
        for key in (stem, pid):
            override = self.runtime_settings.get(str(key)) if key else None
            if isinstance(override, dict):
                for k, v in override.items():
                    if k in out:
                        out[k] = v
        return out

    def all_settings(self):
        return {stem: self.get_settings(stem) for stem in self.metadata
                if self.get_config_schema(stem)}

    @staticmethod
    def _coerce_setting(spec, value):
        kind = spec.get("type", "str")
        label = spec.get("label") or spec.get("key")
        if kind == "bool":
            if isinstance(value, str):
                return value.strip().lower() in ("1", "true", "yes", "on", "是", "开启")
            return bool(value)
        if kind == "int":
            try:
                number = int(float(str(value).strip()))
            except (TypeError, ValueError):
                raise ValueError("参数「%s」必须是整数" % label)
            if spec.get("min") is not None and number < int(spec["min"]):
                number = int(spec["min"])
            if spec.get("max") is not None and number > int(spec["max"]):
                number = int(spec["max"])
            return number
        if kind == "float":
            try:
                number = float(str(value).strip())
            except (TypeError, ValueError):
                raise ValueError("参数「%s」必须是数字" % label)
            if spec.get("min") is not None:
                number = max(float(spec["min"]), number)
            if spec.get("max") is not None:
                number = min(float(spec["max"]), number)
            return number
        if kind == "choice":
            text = str(value)
            allowed = [str(c.get("value")) for c in spec.get("choices", [])]
            if allowed and text not in allowed:
                raise ValueError("参数「%s」只能选择：%s" % (label, "、".join(allowed)))
            return text
        return str(value)

    def update_settings(self, stem, values):
        """校验并保存单个插件的参数；返回合并后的完整参数。"""
        stem = str(stem)
        schema = self.get_config_schema(stem)
        if not schema:
            raise ValueError("插件 %s 没有声明可配置参数" % stem)
        if not isinstance(values, dict):
            raise ValueError("插件参数必须是 JSON 对象")
        current = self.get_settings(stem)
        for spec in schema:
            key = spec["key"]
            if key in values:
                current[key] = self._coerce_setting(spec, values[key])
        with self.lock:
            entry = self.config.setdefault("plugins", {}).setdefault(stem, {})
            entry["schema"] = schema
            entry["values"] = dict(current)
            self._save_config()
        self._log("参数已保存：%s（%s）" % (stem, ", ".join(
            "%s=%s" % (k, v) for k, v in current.items())))
        return current

    def reset_settings(self, stem):
        schema = self.get_config_schema(stem)
        if not schema:
            return {}
        values = {spec["key"]: spec.get("default") for spec in schema}
        return self.update_settings(stem, values)

    def _log(self, message, level="info"):
        prefix = {"error": "[x]", "warn": "[!]", "info": "[i]"}.get(level, "[i]")
        _emit(self.emit, "%s [插件] %s" % (prefix, message))

    @staticmethod
    def _stem(path):
        return os.path.splitext(os.path.basename(path))[0]

    def _call_lifecycle(self, mod, hook_name, api):
        target = getattr(mod, "PLUGIN", None)
        fn = getattr(target, hook_name, None) if target is not None else None
        if not callable(fn):
            fn = getattr(mod, hook_name, None)
        if callable(fn):
            try:
                fn(api)
            except Exception:
                self._log("%s.%s 生命周期失败：%s" % (
                    self._stem(getattr(mod, "__file__", "plugin")),
                    hook_name, traceback.format_exc(limit=2)), "error")

    def _load_file(self, path, force=False):
        stem = self._stem(path)
        if stem in PLUGIN_SKIP_FILES or stem.startswith("_"):
            return None
        old = self.modules.get(stem)
        if old is not None and not force:
            return old
        if old is not None:
            self._call_lifecycle(old, "on_unload",
                                 PluginAPI("on_unload", {"manager": self}, manager=self,
                                           emit=self.emit))
        importlib.invalidate_caches()
        mod_name = "mc_osm_plugin_%s_%d" % (stem, int(time.time() * 1000) % 1000000)
        try:
            spec = importlib.util.spec_from_file_location(mod_name, path)
            if spec is None or spec.loader is None:
                raise ImportError("无法创建模块 spec")
            mod = importlib.util.module_from_spec(spec)
            setattr(mod, "__plugin_file__", path)
            setattr(mod, "__plugin_stem__", stem)
            spec.loader.exec_module(mod)
            meta = {
                "id": str(getattr(mod, "PLUGIN_ID", stem) or stem),
                "stem": stem,
                "name": str(getattr(mod, "PLUGIN_NAME", stem) or stem),
                "author": str(getattr(mod, "PLUGIN_AUTHOR", "unknown") or "unknown"),
                "version": str(getattr(mod, "PLUGIN_VERSION", "0.0.0") or "0.0.0"),
                "description": str(getattr(mod, "PLUGIN_DESCRIPTION", "") or ""),
                "api_version": str(getattr(mod, "PLUGIN_API_VERSION", PLUGIN_API_VERSION)),
                "stages": tuple(getattr(mod, "PLUGIN_STAGES", ()) or ()),
                "file": os.path.basename(path),
                "path": path,
            }
            self.modules[stem] = mod
            self.metadata[stem] = meta
            self.errors.pop(stem, None)
            self.file_state[stem] = os.path.getmtime(path)
            self._log("已加载 %s v%s（%s）" % (meta["name"], meta["version"], stem))
            self._call_lifecycle(mod, "on_load",
                                 PluginAPI("on_load", {"manager": self}, manager=self,
                                           emit=self.emit))
            return mod
        except Exception:
            self.errors[stem] = traceback.format_exc(limit=4)
            self._log("加载失败 %s：%s" % (stem, traceback.format_exc(limit=2)), "error")
            return None

    def scan(self, force=False):
        """扫描插件目录；mtime 变化的文件自动 reload，删除的文件自动卸载。"""
        with self.lock:
            try:
                files = [os.path.join(self.plugin_dir, fn)
                         for fn in sorted(os.listdir(self.plugin_dir))
                         if fn.endswith(".py") and fn not in PLUGIN_SKIP_FILES
                         and not fn.startswith("_")]
            except Exception:
                files = []
            seen = set()
            for path in files:
                stem = self._stem(path)
                seen.add(stem)
                try:
                    mtime = os.path.getmtime(path)
                except OSError:
                    continue
                if (force or stem not in self.modules
                        or self.file_state.get(stem) != mtime):
                    self._load_file(path, force=force)
            for stem in list(self.modules):
                if stem not in seen:
                    old = self.modules.pop(stem, None)
                    if old is not None:
                        self._call_lifecycle(old, "on_unload",
                                             PluginAPI("on_unload", {"manager": self},
                                                       manager=self, emit=self.emit))
                    self.metadata.pop(stem, None)
                    self.file_state.pop(stem, None)
                    self._log("已卸载被删除的插件 %s" % stem, "warn")
            self._sync_config(save=True)
            return dict(self.modules)

    def reload(self):
        """下载/覆盖插件后调用，强制重新导入所有文件。"""
        return self.scan(force=True)

    def reload_plugin(self, name):
        """只重载一个插件；name 可以是文件名 stem 或 PLUGIN_ID。"""
        target = None
        for stem, meta in self.metadata.items():
            if name in (stem, meta.get("id")):
                target = meta.get("path")
                break
        if target:
            return self._load_file(target, force=True)
        return None

    def _key(self, name):
        text = str(name or "")
        if text.endswith(".py"):
            text = text[:-3]
        return text

    def is_enabled(self, name, module=None):
        if self.enabled is None:
            return True
        key = self._key(name)
        if key in self.enabled:
            return True
        if module is not None:
            pid = str(getattr(module, "PLUGIN_ID", "") or "")
            if pid and pid in self.enabled:
                return True
        return False

    def set_enabled(self, name, enabled=True):
        key = self._key(name)
        if self.enabled is None:
            self.enabled = set(self.metadata.keys())
            for meta in self.metadata.values():
                self.enabled.add(meta.get("id"))
        if enabled:
            self.enabled.add(key)
            module = self.modules.get(key)
            if module is not None:
                self.enabled.add(str(getattr(module, "PLUGIN_ID", key)))
        else:
            self.enabled.discard(key)
            module = self.modules.get(key)
            if module is not None:
                self.enabled.discard(str(getattr(module, "PLUGIN_ID", key)))
        return self.enabled

    def enabled_ids(self):
        if self.enabled is None:
            return [m.get("id", s) for s, m in self.metadata.items()]
        return sorted(self.enabled)

    def list_plugins(self):
        out = []
        for stem, meta in sorted(self.metadata.items()):
            out.append({
                "id": meta.get("id", stem), "stem": stem,
                "name": meta.get("name", stem), "author": meta.get("author", ""),
                "version": meta.get("version", ""), "description": meta.get("description", ""),
                "file": meta.get("file", stem + ".py"),
                "enabled": self.is_enabled(stem, self.modules.get(stem)),
                "error": self.errors.get(stem),
                "has_settings": bool(self.get_config_schema(stem)),
                "settings": self.get_settings(stem),
            })
        return out

    def run_plugins(self, stage, api_context=None):
        """
        在所有已启用插件上触发一个阶段；单个插件失败只记录红字日志。

        api.settings 会在调用每个插件前切换为该插件在 plugins/config.json
        中的参数，插件用 api.setting("key", default) 读取。
        """
        stage = str(stage)
        if stage not in PLUGIN_STAGES:
            self._log("未知阶段 %s，按自定义阶段继续执行" % stage, "warn")
        api = api_context if isinstance(api_context, PluginAPI) else PluginAPI(
            stage, api_context or {}, manager=self, emit=self.emit)
        api.stage = stage
        api.manager = self
        self.last_ran = []
        for stem, mod in list(self.modules.items()):
            if not self.is_enabled(stem, mod):
                continue
            allowed = getattr(mod, "PLUGIN_STAGES", ())
            if allowed and stage not in tuple(allowed):
                continue
            api.plugin_id = str(getattr(mod, "PLUGIN_ID", stem) or stem)
            api.settings = self.get_settings(stem)
            target = getattr(mod, "PLUGIN", None)
            try:
                if target is not None and callable(getattr(target, "run", None)):
                    result = target.run(api)
                elif callable(getattr(mod, "run", None)):
                    result = mod.run(api)
                elif (callable(getattr(mod, "generate", None))
                      and stage in ("after_buildings", "before_write")):
                    # 旧版插件兼容：generate(extras, H, proj)
                    result = mod.generate(api.extras, api.H, api.proj)
                else:
                    continue
                if isinstance(result, dict):
                    if "extras" in result:
                        api.extras = result["extras"]
                    elif result and all(isinstance(k, (tuple, list)) for k in result):
                        api.extras = result
                self.last_ran.append(stem)
            except Exception:
                self.errors[stem] = traceback.format_exc(limit=4)
                self._log("%s 在 %s 阶段失败（已隔离，主流程继续）：\n%s" % (
                    stem, stage, traceback.format_exc(limit=3)), "error")
        if self.last_ran:
            self._log("阶段 %s 完成：%d 个插件" % (stage, len(self.last_ran)))
        return api


def _plugin_buildings(items, proj, H):
    """把建筑条目压缩成插件可读的摘要（投影后的轮廓、屋顶高度、名称）。"""
    out = []
    for idx, b in enumerate(items or []):
        try:
            pts = [proj(lon, lat) for lon, lat in b.get("ring", [])]
        except Exception:
            pts = []
        if not pts:
            continue
        try:
            roof_cells = {(int(x), int(z)) for x, z in polygon_fill(pts)}
        except Exception:
            roof_cells = {(int(x), int(z)) for x, z in pts}
        roof_cells = {(x, z) for x, z in roof_cells
                      if 0 <= x < MAP_W and 0 <= z < MAP_W}
        if not roof_cells:
            continue
        xs = [x for x, _z in roof_cells]
        zs = [z for _x, z in roof_cells]
        base = max(int(H[z][x]) for x, z in roof_cells)
        out.append({
            "index": idx,
            "name": str(b.get("name") or ""),
            "type": str(b.get("type") or "building"),
            "levels": int(b.get("levels", 1) or 1),
            "height": int(b.get("h", LEVEL_HEIGHT) or LEVEL_HEIGHT),
            "base": base,
            "roof_y": base + int(b.get("h", LEVEL_HEIGHT) or LEVEL_HEIGHT),
            "center": (sum(xs) // len(xs), sum(zs) // len(zs)),
            "min_x": min(xs), "max_x": max(xs),
            "min_z": min(zs), "max_z": max(zs),
            "ring": pts,
        })
    return out


def _chunk_entity_indices(width, H=None):
    """把方块实体和轻量实体按区块分桶，流式写盘时按需取。"""
    ent_by_chunk = {}
    entity_by_chunk = {}
    for rec in ENTITY_LIST:
        ex, ez = int(rec.get("x", 0)), int(rec.get("z", 0))
        if not (0 <= ex < width and 0 <= ez < width):
            continue
        entity_by_chunk.setdefault((ex >> 4, ez >> 4), []).append(rec)
    for (ex, ez), info in BLOCK_ENTITIES.items():
        if not (0 <= ex < width and 0 <= ez < width):
            continue
        ey = int(info.get("y", (H[ez][ex] if H is not None else MIN_SURFACE + 1) + 1))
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
        if info.get("loot_table"):
            # 插件可以用原版战利品表生成随机战利品；Items 为空时由 MC 开箱时滚动。
            ent_by_chunk.setdefault((ex >> 4, ez >> 4), []).append(Cmp(
                id=Str("minecraft:chest"), x=I(ex), y=I(ey), z=I(ez),
                LootTable=Str(str(info["loot_table"])),
                LootTableSeed=L(int(info.get("loot_seed", 0) or 0))))
            continue
        item_list = []
        for (slot, name, cnt) in info.get("items", []):
            item_list.append(Cmp(Slot=B(slot), id=Str(name), Count=B(cnt)))
        ent_by_chunk.setdefault((ex >> 4, ez >> 4), []).append(Cmp(
            id=Str("minecraft:chest"), x=I(ex), y=I(ey), z=I(ez),
            Items=Lst(item_list, T_CMP)))
    return ent_by_chunk, entity_by_chunk


def _stream_rss_mb():
    """返回当前进程 RSS（MB）；psutil 缺失时回退 resource，再不行返回 0。"""
    if psutil is not None:
        try:
            return psutil.Process(os.getpid()).memory_info().rss / (1024.0 * 1024.0)
        except Exception:
            pass
    try:
        import resource
        value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # Linux 是 KB，macOS 是 bytes；按数值量级判断，避免平台误判。
        if value > 10 ** 7:
            return value / (1024.0 * 1024.0)
        return value / 1024.0
    except Exception:
        return 0.0


def stream_memory_check(emit=None, limit_mb=None, label=""):
    """
    流式落盘的内存阀值检查。

    超过限制时先执行 gc.collect()，再打印明确日志；返回是否触发降载。
    这个函数不直接清空业务数据，清理由调用它的 Region 循环负责。
    """
    limit = float(limit_mb if limit_mb is not None else STREAM_MEMORY_LIMIT_MB)
    used = _stream_rss_mb()
    if limit <= 0 or used <= limit:
        return False
    gc.collect()
    after = _stream_rss_mb()
    where = (" " + str(label)) if label else ""
    _emit(emit, "[!] 内存达到阈值，已执行流式降载%s：RSS %.0f MB > %.0f MB，"
                "gc 后 %.0f MB" % (where, used, limit, after))
    return True


class RegionNbtCache:
    """
    流式导出的 Region NBT 临时缓存。

    每个 32x32 区块 Region 的 chunk NBT 字节流按顺序写入一个 .nbtcache 文件：
        MAGIC(8) + count(u32) + [index(u16), timestamp(u32), length(u64), nbt...]*
    这样写盘阶段不需要把整个世界的方块/区块留在内存；最终由
    assemble_cached_regions() 逐个 Region 读回并合并成 .mca。
    """

    MAGIC = b"MCOSMREG1"

    def __init__(self, root=None):
        self.root = os.path.abspath(root or tempfile.mkdtemp(prefix="mc_osm_regions_"))
        os.makedirs(self.root, exist_ok=True)

    def region_path(self, rx, rz):
        return os.path.join(self.root, "r.%d.%d.nbtcache" % (int(rx), int(rz)))

    def put_region(self, rx, rz, entries):
        """把一个 Region 的 {chunk_index: (nbt_bytes, timestamp)} 原子落盘。"""
        if not entries:
            return None
        path = self.region_path(rx, rz)
        tmp = path + ".tmp"
        payload = []
        for idx in sorted(entries):
            data, ts = entries[idx]
            if not isinstance(data, (bytes, bytearray, memoryview)):
                raise TypeError("chunk NBT 必须是 bytes，实际是 %s" % type(data).__name__)
            data = bytes(data)
            payload.append((int(idx), int(ts or 0), data))
        try:
            with open(tmp, "wb") as fp:
                fp.write(self.MAGIC)
                fp.write(struct.pack(">I", len(payload)))
                for idx, ts, data in payload:
                    fp.write(struct.pack(">HIQ", idx, ts & 0xFFFFFFFF, len(data)))
                    fp.write(data)
                fp.flush()
                os.fsync(fp.fileno())
            os.replace(tmp, path)
        finally:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
        return path

    def read_region(self, path):
        """读回单个 Region 的 NBT 条目；只保留当前 Region，读完即可释放。"""
        with open(path, "rb") as fp:
            magic = fp.read(len(self.MAGIC))
            if magic != self.MAGIC:
                raise ValueError("不是有效的 RegionNbtCache 文件：%s" % path)
            raw = fp.read(4)
            if len(raw) != 4:
                raise ValueError("RegionNbtCache 头部损坏：%s" % path)
            count = struct.unpack(">I", raw)[0]
            entries = {}
            for _ in range(count):
                head = fp.read(2 + 4 + 8)
                if len(head) != 14:
                    raise ValueError("RegionNbtCache 条目头部损坏：%s" % path)
                idx, ts, length = struct.unpack(">HIQ", head)
                if idx > 1023:
                    raise ValueError("RegionNbtCache chunk index 越界：%d" % idx)
                data = fp.read(length)
                if len(data) != length:
                    raise ValueError("RegionNbtCache 条目被截断：%s" % path)
                entries[idx] = (data, ts)
        return entries

    @staticmethod
    def parse_region_name(path):
        name = os.path.basename(path)
        if not (name.startswith("r.") and name.endswith(".nbtcache")):
            return None
        try:
            rx, rz = name[2:-9].split(".")
            return int(rx), int(rz)
        except Exception:
            return None

    def list_regions(self):
        out = []
        try:
            names = sorted(os.listdir(self.root))
        except OSError:
            return out
        for name in names:
            if not name.endswith(".nbtcache"):
                continue
            path = os.path.join(self.root, name)
            parsed = self.parse_region_name(path)
            if parsed is not None:
                out.append((parsed[0], parsed[1], path))
        return out

    def remove_region(self, path):
        try:
            os.remove(path)
        except OSError:
            pass

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)


def assemble_cached_regions(cache, world_dir, emit=None, incremental=False,
                            incremental_overwrite=False, backup_on=True,
                            cancel_callback=None):
    """
    从 RegionNbtCache 逐个读回 Region，调用 write_region 合并成 .mca。

    关键点：每次只把一个 Region 的 NBT 读进内存，写完立即 del/clear；
    incremental=True 时 write_region 会先读旧 .mca 并逐方块安全合并，
    因此旧玩家基地不会被流式覆盖。
    """
    total_chunks = 0
    total_bytes = 0
    regions = 0
    for rx, rz, path in cache.list_regions():
        _check_cancel(cancel_callback, emit, "最终合并 Region r.%d.%d 前" % (rx, rz))
        entries = cache.read_region(path)
        if not entries:
            cache.remove_region(path)
            continue
        region_path = os.path.join(world_dir, "region", "r.%d.%d.mca" % (rx, rz))
        touched = set(entries.keys())
        nbytes = write_region(region_path, entries, incremental=incremental,
                              merge_indices=touched,
                              incremental_overwrite=incremental_overwrite,
                              backup=bool(backup_on))
        total_chunks += len(entries)
        total_bytes += nbytes
        regions += 1
        _emit(emit, "[+] region 落盘：r.%d.%d.mca，%d 区块，%.1f MB" % (
            rx, rz, len(entries), nbytes / (1024.0 * 1024.0)))
        entries.clear()
        cache.remove_region(path)
        del entries
        gc.collect()
    return total_chunks, total_bytes, regions


def stream_write_world(world_dir, H, extras, ground, width, emit=None,
                       progress_preview=None, incremental=False,
                       incremental_overwrite=False, backup_on=True,
                       batch_chunks=128, cache_dir=None,
                       memory_limit_mb=None, cancel_callback=None):
    """
    流式写盘：一次只处理一个 region（32x32 区块）的一批区块。

    cache_dir 不为空时，每个 Region 的 NBT 字节流先写入 RegionNbtCache 临时
    文件，全部 Region 生成完后再逐个读回、调用 write_region 合并成 .mca；
    每个 Region 处理完立即清空 entries，并调用 ChunkSpool.purge_region()
    释放 extras/ground 的内存/磁盘分片。extras/ground 由 ChunkSpool 按需从
    磁盘取，因此 2048x2048 的峰值只跟“一个 Region + 一批任务”有关，而不是
    整张地图。incremental=True 时最终 write_region 会读旧 .mca 逐方块合并，
    旧玩家基地不会被覆盖。
    """
    width = int(width)
    chunks_per_axis = (width + 15) // 16
    total_chunks = chunks_per_axis * chunks_per_axis
    ent_by_chunk, entity_by_chunk = _chunk_entity_indices(width, H)
    cache = RegionNbtCache(cache_dir) if cache_dir else None
    written = 0
    total_bytes = 0
    regions = 0
    progress_step = max(1, total_chunks // 10)
    region_total = ((chunks_per_axis + 31) // 32) ** 2

    for rz in range((chunks_per_axis + 31) // 32):
        for rx in range((chunks_per_axis + 31) // 32):
            _check_cancel(cancel_callback, emit, "流式 Region r.%d.%d 前" % (rx, rz))
            region_path = os.path.join(world_dir, "region", "r.%d.%d.mca" % (rx, rz))
            entries = {}
            touched = set()
            job_buffer = []

            def accept(result):
                nonlocal written
                ccx, ccz, payload = result
                if not (0 <= ccx < chunks_per_axis and 0 <= ccz < chunks_per_axis):
                    return
                idx = chunk_index(ccx, ccz)
                entries[idx] = (payload, int(time.time()))
                touched.add(idx)
                written += 1
                if written == 1 or written % progress_step == 0 or written == total_chunks:
                    _emit(emit, "[>] 流式区块 %d/%d 完成" % (written, total_chunks))
                    if progress_preview:
                        progress_preview(force=True)

            def flush_jobs():
                # 每一批只把当前 16~128 个 chunk 交给编码器；返回后立刻丢掉
                # cols/extras 引用，避免一个 Region 的 1024 个任务同时留在内存。
                nonlocal job_buffer
                if not job_buffer:
                    return
                _check_cancel(cancel_callback, emit, "流式区块批次前")
                if MAX_WORKERS > 1 and len(job_buffer) > 2:
                    build_chunks(job_buffer, MAX_WORKERS, emit, on_result=accept,
                                 max_workers=MAX_WORKERS, chunksize=CHUNK_BATCH)
                else:
                    for job in job_buffer:
                        accept(_chunk_job(job))
                job_buffer = []

            for lcz in range(32):
                cz = (rz << 5) + lcz
                if cz >= chunks_per_axis:
                    continue
                for lcx in range(32):
                    cx = (rx << 5) + lcx
                    if cx >= chunks_per_axis:
                        continue
                    cols = {}
                    for lz in range(16):
                        for lx in range(16):
                            cols[(lx, lz)] = H[(cz << 4) + lz][(cx << 4) + lx]

                    ex_local = {}
                    if hasattr(extras, "chunk_items"):
                        ex_items = extras.chunk_items(cx, cz)
                    else:
                        ex_items = {k: v for k, v in (extras or {}).items()
                                    if (k[0] >> 4, k[1] >> 4) == (cx, cz)}
                    for (wx, wz), segs in ex_items.items():
                        lx, lz = wx & 15, wz & 15
                        off = (lz << 4) | lx
                        if off in ex_local:
                            ex_local[off].extend(segs)
                        else:
                            ex_local[off] = list(segs)

                    if hasattr(ground, "chunk_items"):
                        gr_items = ground.chunk_items(cx, cz)
                    else:
                        gr_items = {k: v for k, v in (ground or {}).items()
                                    if (k[0] >> 4, k[1] >> 4) == (cx, cz)}
                    for (wx, wz), segs in gr_items.items():
                        off = ((wz & 15) << 4) | (wx & 15)
                        if off in ex_local:
                            ex_local[off] = list(segs) + ex_local[off]
                        else:
                            ex_local[off] = list(segs)

                    job_buffer.append({"cx": cx, "cz": cz, "cols": cols,
                                       "extras": ex_local,
                                       "ents": ent_by_chunk.get((cx, cz), []),
                                       "entities": entity_by_chunk.get((cx, cz), [])})
                    if len(job_buffer) >= max(1, int(batch_chunks)):
                        flush_jobs()
            flush_jobs()

            if not entries:
                continue

            _check_cancel(cancel_callback, emit, "Region r.%d.%d 落盘前" % (rx, rz))
            if cache is not None:
                # 只把当前 Region 的 NBT 字节流落盘；entries 立刻释放。
                cached_chunks = len(entries)
                cache.put_region(rx, rz, entries)
                entries.clear()
                touched.clear()
                _emit(emit, "[>] Region NBT 缓存：r.%d.%d（%d 区块，等待最终合并）" % (
                    rx, rz, cached_chunks))
            else:
                nbytes = write_region(region_path, entries, incremental=incremental,
                                      merge_indices=touched,
                                      incremental_overwrite=incremental_overwrite,
                                      backup=bool(backup_on))
                total_bytes += nbytes
                regions += 1
                _emit(emit, "[+] region %d/%d 写入：r.%d.%d.mca，%d 区块，%.1f MB" % (
                    regions, region_total, rx, rz, len(entries),
                    nbytes / (1024.0 * 1024.0)))
                entries.clear()
                touched.clear()

            # 写盘后立刻释放 extras/ground 的 Region 分片，不保留整城字典。
            released = 0
            for spool in (extras, ground):
                if hasattr(spool, "purge_region"):
                    released += int(spool.purge_region(rx, rz) or 0)
            if released:
                _emit(emit, "[i] 已释放 Region r.%d.%d 的 %d 列方块缓存" % (
                    rx, rz, released))
            stream_memory_check(emit, memory_limit_mb, "Region r.%d.%d" % (rx, rz))

    if cache is not None:
        # 所有 Region 的 NBT 已经落盘；最后逐个读回合并成真正的 .mca。
        written, total_bytes, regions = assemble_cached_regions(
            cache, world_dir, emit=emit, incremental=incremental,
            incremental_overwrite=incremental_overwrite, backup_on=backup_on,
            cancel_callback=cancel_callback)
        cache.cleanup()
    return written, total_bytes, regions



def generate_world(bbox, save_path, status_callback,
                   map_size=100, heightmap_path=None, world_name=None,
                   use_osm=True, use_cache=True, fit_existing=False,
                   window_on=True, roof_on=True, platform_guard=True,
                   seed=None, osm_file="", cache_dir=None,
                   run_verify=True, road_on=True, water_on=True,
                   tree_on=True, roof_style="gable", make_zip=False,
                   dem=None, schematic=False, workers=None, max_workers=None,
                   bridge_on=True, metro_on=True,
                   incremental=False, incremental_overwrite=False,
                   custom_geojson_path=None, local_osm_path=None,
                   palette_path=None, progress_preview_path=None,
                   proxy=None, backup_on=True, biome_on=True,
                   streaming=None, datapack_on=True, create_on=True,
                   landuse_detail_on=True, seam_smooth_on=True,
                   stream_batch_chunks=128, plugins_enabled=(),
                   plugin_dir=None, plugin_settings=None,
                   cancel_callback=None,
                   stream_cache_dir=None,
                   stream_memory_limit_mb=STREAM_MEMORY_LIMIT_MB,
                   translate_on=False, translate_target="zh",
                   translate_provider="off", translate_source="auto",
                   translate_engine="bing", translate_model="",
                   translate_endpoint="", translate_api_key="",
                   translate_cache_path=None, translate_max_items=80):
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
    bridge_on : bool
        是否生成跨水桥梁；关闭后只保留道路，不做桥梁结构。
    metro_on : bool
        是否解析 OSM subway 并生成地下铁；关闭后跳过 subway 解析。
    incremental : bool
        增量安全合并。为 True 时先读取磁盘旧区块，只把新非空气方块填入旧空气格；
        旧非空气方块（包括玩家自己搭的基地）默认一律保留，绝不抹掉。
    incremental_overwrite : bool
        仅高级场景使用。为 True 时允许新非空气方块覆盖旧非空气方块；默认 False。
    custom_geojson_path : str
        本地 GeoJSON 路径。传入后跳过所有 Overpass 网络请求，直接把
        Polygon 当建筑、LineString 当道路送入现有栅格化流程。
    local_osm_path : str
        本地 OSM 文件（.json / .osm / .xml）。传入后完全不请求 Overpass；
        XML 会解析 node / way / relation，JSON 支持 Overpass 或 GeoJSON。
    palette_path : str
        自定义材质映射 JSON，例如 {"bricks": "minecraft:quartz_block"}。
    workers : int | None
        多进程编码数量，默认 1；max_workers 优先。建议不超过物理核心数，
        超过核心数只会增加 IPC 与内存开销。
    max_workers : int
        本次生成的进程上限；优先于 workers，默认 1。
    progress_preview_path : str
        生成过程中的低分辨率缩略图输出路径。GUI 轮询该文件实现动态预览；
        为 None 时不写进度图。
    proxy : str
        HTTP/HTTPS 代理，例如 http://127.0.0.1:7890。仅在本函数执行期间注入，
        退出后恢复原环境变量；为 None 时沿用系统环境。
    backup_on : bool
        覆盖 region 前是否自动写时光机备份。
    biome_on : bool
        是否按纬度 / 真实海拔强制映射雪原、热带沙漠、温带森林等群系。
    streaming : bool | None
        None 时按地图尺寸自动选择（>=384 自动流式；>512 强制流式，传 False
        也不能关闭）。流式是内存策略，不是加速开关：它用临时磁盘换峰值内存。
    datapack_on : bool
        是否额外生成 datapacks/mc_osm_city（pack.mcmeta + 结构 + /locate 定义）。
    create_on : bool
        是否把 man_made=works 的厂房内部替换成 Create 静态机械。
    landuse_detail_on : bool
        是否生成农田小麦、森林密植树、住宅灌木。
    seam_smooth_on : bool
        FIT_EXISTING 时是否做线性接缝插值 + 坡度限制。
    plugins_enabled : list | tuple | None
        启用的插件 ID / 文件名（不带 .py）。默认 () 全部关闭；None 表示全部启用。
    plugin_dir : str
        插件目录，默认是 core.py 同级的 plugins/。GUI 打包后应传 exe 同级的
        plugins/，否则 PyInstaller 单文件模式会去 _MEIPASS 临时目录找插件。
    plugin_settings : dict | None
        本次生成使用的插件参数快照，格式 {插件 stem 或 id: {key: value}}。
        未提供的插件会读取 plugins/config.json 中的已保存值。
    cancel_callback : callable | None
        协作式取消回调；返回 True 时在安全节点抛出 GenerationCancelled，
        用于 GUI 的“跳过当前任务”。
    stream_cache_dir : str
        流式 NBT 临时缓存目录；为空时自动 tempfile.mkdtemp()，生成结束清理。
    stream_memory_limit_mb : int
        流式写盘的 RSS 阈值（MB），默认 2048；超过后 gc.collect() 并打印降载日志。
    translate_on : bool
        是否翻译会写进告示牌的建筑名 / 地铁站名。默认 False，完全保持旧行为。
    translate_target : str
        目标语言，默认 zh；也支持 en / ja / ko / de / fr / es / ru 等。
    translate_provider : str
        off / auto / argos / translators / ollama / openai / libretranslate。
        auto 按“Argos 离线 → Ollama 本地 → Translators 在线”的顺序选择。
    translate_source : str
        源语言，默认 auto；Argos 这类必须显式源语言的翻译器会做保守判断。
    translate_engine : str
        Translators 库的引擎名，默认 bing；例如 google / bing / alibaba。
    translate_model : str
        Ollama / OpenAI 兼容接口的模型名；Ollama 默认 qwen2.5:7b。
    translate_endpoint : str
        自定义服务地址；Ollama 默认 http://127.0.0.1:11434，OpenAI 兼容默认
        http://127.0.0.1:8000/v1，LibreTranslate 默认 http://127.0.0.1:5000。
    translate_api_key : str
        OpenAI 兼容接口的 Bearer Token；默认读 MC_OSM_TRANSLATE_API_KEY。
    translate_cache_path : str
        翻译缓存 JSON；默认 ~/.mc_osm_generator/translation_cache.json。
    translate_max_items : int
        单次生成最多翻译多少个唯一名称，默认 80，防止公共实例被长文本拖死。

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
    if custom_geojson_path:
        custom_geojson_path = os.path.abspath(os.path.expanduser(str(custom_geojson_path)))
        if not os.path.isfile(custom_geojson_path):
            raise ValueError("自定义 GeoJSON 不存在：%s" % custom_geojson_path)
    if local_osm_path:
        local_osm_path = os.path.abspath(os.path.expanduser(str(local_osm_path)))
        if not os.path.isfile(local_osm_path):
            raise ValueError("本地 OSM 文件不存在：%s" % local_osm_path)
    if palette_path:
        palette_path = os.path.abspath(os.path.expanduser(str(palette_path)))
        if not os.path.isfile(palette_path):
            raise ValueError("palette.json 不存在：%s" % palette_path)
    if progress_preview_path:
        progress_preview_path = os.path.abspath(os.path.expanduser(str(progress_preview_path)))
        os.makedirs(os.path.dirname(progress_preview_path) or ".", exist_ok=True)
    try:
        import PIL
        del PIL
    except ImportError:
        raise RuntimeError("缺少 Pillow，请先执行：pip install Pillow")

    emit = status_callback
    _check_cancel(cancel_callback, emit, "启动前")
    t_start = time.time()
    warnings = []
    spool_root = None
    stream_cache_root = None
    stream_cache_owned = False
    world_dir = os.path.abspath(str(save_path))
    level_name = str(world_name or os.path.basename(world_dir.rstrip(os.sep)) or "TestWorld")

    with _temporary_proxy(proxy), _LOCK:
        snap = _snapshot()
        try:
            globals()["WORLD"] = level_name
            globals()["MAP_SIZE"] = int(map_size)
            globals()["MAP_W"] = ((int(map_size) + 15) // 16) * 16
            streaming_mode = (bool(streaming) if streaming is not None
                              else int(map_size) >= STREAM_MAP_THRESHOLD)
            # 512 以上必须多 region；普通路径只写 r.0.0，强行关闭流式会区块碰撞
            if int(map_size) > 512:
                streaming_mode = True
            if streaming_mode:
                if stream_cache_dir:
                    stream_cache_root = os.path.abspath(os.path.expanduser(
                        str(stream_cache_dir)))
                    os.makedirs(stream_cache_root, exist_ok=True)
                else:
                    stream_cache_root = tempfile.mkdtemp(prefix="mc_osm_regions_")
                    stream_cache_owned = True
                _emit(emit, "[i] 流式 NBT 临时缓存：%s（生成结束自动清理）" % (
                    stream_cache_root))
            globals()["DATAPACK_ON"] = bool(datapack_on)
            globals()["CREATE_ON"] = bool(create_on)
            globals()["LANDUSE_DETAIL_ON"] = bool(landuse_detail_on)
            globals()["SEAM_SMOOTH_ON"] = bool(seam_smooth_on)
            globals()["FIT_EXISTING"] = bool(fit_existing)
            globals()["BIOME_ON"] = bool(biome_on)
            globals()["REGION_LAT"] = (south + north) / 2.0
            globals()["WINDOW_ON"] = bool(window_on)
            globals()["ROOF_ON"] = bool(roof_on)
            globals()["PLATFORM"] = bool(platform_guard)
            globals()["ROAD_ON"] = bool(road_on)
            globals()["BRIDGE_ON"] = bool(bridge_on)
            globals()["METRO_ON"] = bool(metro_on)
            globals()["WATER_ON"] = bool(water_on)
            globals()["TREE_ON"] = bool(tree_on)
            globals()["PARKS_ON"] = bool(tree_on)
            globals()["ROOF_STYLE"] = str(roof_style)
            selected_workers = max_workers if max_workers is not None else workers
            if selected_workers is not None:
                globals()["WORKERS"] = max(1, int(selected_workers))
            globals()["MAX_WORKERS"] = max(1, int(globals()["WORKERS"]))
            globals()["ENTITY_LIST"] = []
            BLOCK_ENTITIES.clear()

            translator = None
            translation_stats = {}
            if translate_on:
                translator = translation.Translator(
                    target=translate_target,
                    provider=translate_provider,
                    source=translate_source,
                    cache_path=translate_cache_path,
                    max_items=translate_max_items,
                    engine=translate_engine,
                    model=translate_model,
                    endpoint=translate_endpoint,
                    api_key=translate_api_key,
                )
                _emit(emit, "[i] 告示牌翻译：%s → %s（provider=%s）" % (
                    translate_source, translator.target,
                    translator.resolved_provider))
                if translator.resolved_provider == "off":
                    _emit(emit, "[!] 没有可用的翻译器；本次保留 OSM 原始名称")

            if palette_path:
                load_palette(palette_path)
                _emit(emit, "[+] 自定义材质表：%s" % palette_path)
            if seed is not None:
                globals()["SEED"] = int(seed)

            size = MAP_SIZE
            width = MAP_W
            _emit(emit, "[i] 目标存档：%s（显示名 %s）" % (world_dir, level_name))
            _emit(emit, "[i] bbox：south=%.6f west=%.6f north=%.6f east=%.6f" % (
                south, west, north, east))
            _emit(emit, "[i] 地图 %d x %d 方块，实际写入 %d x %d（补齐到 16 的倍数）" % (
                size, size, width, width))

            plugin_manager = PluginManager(plugin_dir=plugin_dir,
                                           enabled=plugins_enabled, emit=emit,
                                           settings=plugin_settings)
            _check_cancel(cancel_callback, emit, "插件初始化后")
            _emit(emit, "[i] 插件目录：%s（已启用 %d 个）" % (
                plugin_manager.plugin_dir, len(plugin_manager.enabled_ids())))
            plugin_manager.run_plugins("before_terrain", {
                "bbox": (south, west, north, east), "size": size, "width": width,
                "H": None, "extras": None, "proj": None, "roads": [],
                "road_cells": set(), "buildings": [], "block_entities": BLOCK_ENTITIES,
                "seed": SEED, "meta": {"world_name": level_name},
            })

            # ---------- 1. 地形 ----------
            _check_cancel(cancel_callback, emit, "地形生成前")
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
                existing = existing_surface(world_dir if streaming_mode else region_path)
                _emit(emit, "[+] FIT_EXISTING：可融合区块 %d 个" % len(existing))
            _emit(emit, "[>] 计算地表高度（防虚空夹取）")
            H = build_heights(gray, existing, dem=is_dem, low_memory=streaming_mode)
            _emit(emit, "[+] 地表高度完成：最低 %d，最高 %d" % (
                min(min(r) for r in H), max(max(r) for r in H)))
            if size > 200:
                _emit(emit, "[!] 当前地图尺寸过大（%d x %d 方块，%d 个区块），"
                            "可能消耗大量内存，建议先降到 200 以内试跑"
                      % (size, size, (size // 16 + 1) ** 2))
                warnings.append("地图尺寸 %d 超过 200，内存占用较高" % size)
            apply_edge(H)
            if FIT_EXISTING and existing and SEAM_SMOOTH_ON:
                seam_cells = smooth_fit_seams(H, existing)
                _emit(emit, "[+] FIT_EXISTING 接缝平滑：%d 格线性插值，坡度已限制" % seam_cells)
            if is_dem:
                globals()["ELEV_M"] = [[
                    float(gray[min(z, size - 1)][min(x, size - 1)])
                    for x in range(MAP_W)] for z in range(MAP_W)]
            else:
                globals()["ELEV_M"] = [[
                    max(0.0, (H[z][x] - SEA_LEVEL) * 8.0)
                    for x in range(MAP_W)] for z in range(MAP_W)]
            sea_now = resolve_sea(H)
            if sea_now is None:
                globals()["SEA_ON"] = False
                _emit(emit, "[!] 这片地形整体低于海平面，自动关闭灌水，"
                            "只保留 OSM 河湖水面")
                warnings.append("地形过低，已跳过海平面灌水")
            else:
                globals()["SEA_LEVEL"] = sea_now
            build_surface(H)
            if streaming_mode:
                stream_memory_check(emit, stream_memory_limit_mb, "after_terrain")
            plugin_manager.run_plugins("after_terrain", {
                "bbox": (south, west, north, east), "size": size, "width": width,
                "H": H, "extras": None, "proj": None, "roads": [],
                "road_cells": set(), "buildings": [], "block_entities": BLOCK_ENTITIES,
                "seed": SEED, "meta": {"world_name": level_name},
            })
            _emit(emit, "[+] 生态群系：%s（纬度 %.2f°，DEM %s，海拔 %.0f ~ %.0f m）" % (
                "开启" if BIOME_ON else "关闭", REGION_LAT,
                "真实" if is_dem else "灰度估算",
                min(min(r) for r in ELEV_M), max(max(r) for r in ELEV_M)))
            if progress_preview_path:
                _write_progress_preview(H, progress_preview_path, None, size=256)
            sea_cells = 0
            for z in range(width):
                for x in range(width):
                    if SEA_ON and H[z][x] < SEA_LEVEL:
                        sea_cells += 1
            _emit(emit, "[+] 边缘风格 %s，海平面 Y=%d，水域 %d 格，地表材质与群系已就绪"
                  % (EDGE_STYLE, SEA_LEVEL, sea_cells))

            # ---------- 2. OSM 建筑 ----------
            if streaming_mode:
                spool_root = tempfile.mkdtemp(prefix="mc_osm_stream_")
                extras = ChunkSpool(width, root=os.path.join(spool_root, "extras"))
                _emit(emit, "[i] 大图流式模式：建筑列/地表列将分块落盘，内存峰值受控")
            else:
                extras = {}
            progress_last = [0.0]

            def progress_preview(force=False):
                if not progress_preview_path:
                    return
                now = time.time()
                if not force and now - progress_last[0] < 1.0:
                    return
                progress_last[0] = now
                _write_progress_preview(H, progress_preview_path, extras, size=256)

            footprint = 0
            building_count = 0
            osm_elements = 0
            road_cells = 0
            water_cells = 0
            park_count = 0
            tree_count = 0
            proj = None
            traffic_stats = {"intersections": 0, "lights": 0, "rails": 0, "minecarts": 0}
            binfo = {"windows": 0, "roofs": 0, "floors": 0, "stairs": 0, "used": 0}
            plugin_buildings = []
            plugin_roads = []
            plugin_results = []
            if local_osm_path or custom_geojson_path or (use_osm and OSM_ENABLED):
                if local_osm_path:
                    _emit(emit, "[>] 使用本地 OSM：%s" % local_osm_path)
                    _emit(emit, "[i] 已跳过所有 Overpass 网络请求")
                    try:
                        elements = load_local_osm(local_osm_path, emit)
                    except Exception as exc:
                        raise ValueError("本地 OSM 解析失败：%s" % exc)
                    _emit(emit, "[+] 本地 OSM 读取完成：%d 个元素" % len(elements))
                elif custom_geojson_path:
                    _emit(emit, "[>] 使用本地 GeoJSON：%s" % custom_geojson_path)
                    _emit(emit, "[i] 已跳过所有 Overpass 网络请求")
                    try:
                        elements = load_custom_geojson(custom_geojson_path)
                    except Exception as exc:
                        raise ValueError("GeoJSON 解析失败：%s" % exc)
                    _emit(emit, "[+] GeoJSON 读取完成：%d 个 way" % len(elements))
                else:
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
                    if translator is not None:
                        items, translation_stats = translation.translate_buildings(
                            items, translator, emit=emit)
                    plugin_buildings = _plugin_buildings(items, proj, H)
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

                    if streaming_mode:
                        ground = ChunkSpool(width, root=os.path.join(spool_root, "ground"))
                    else:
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
                    plugin_roads = []
                    for r in roads:
                        try:
                            line = [proj(lon, lat) for lon, lat in r.get("line", [])]
                        except Exception:
                            line = []
                        if line:
                            plugin_roads.append({
                                "kind": r.get("kind", ""),
                                "name": r.get("name", ""),
                                "width": r.get("width", 1),
                                "line": line,
                            })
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
                    merged = _merge_ground_into_extras(extras, ground)
                    _emit(emit, "[i] 合并地表层：%d 格（水面 / 路面）" % merged)

                    rnd_s = random.Random((SEED or 0) ^ 0xA11E)
                    apply_street_props(extras, H, roads, proj, occupied,
                                       road_keys, rnd_s, emit)
                    traffic_stats = apply_traffic(extras, H, roads, proj, occupied,
                                                  road_keys, rnd_s, emit)
                    poi_stats = apply_poi(extras, H, elements, proj, occupied,
                                          road_keys, rnd_s, emit)
                    if tree_on:
                        tree_count += street_trees(extras, H, roads, proj, occupied,
                                                   road_keys, rnd_s, emit)
                    if metro_on:
                        subway = parse_subways(elements)
                        if translator is not None:
                            sub_stats = translation.translate_subway(
                                subway, translator, emit=emit)
                            translation_stats["tag_hits"] = (
                                int(translation_stats.get("tag_hits", 0))
                                + int(sub_stats.pop("tag_hits", 0)))
                            translation_stats.update(sub_stats)
                        sub_cells, sub_st = build_subway(extras, H, subway, proj, emit)
                    else:
                        sub_cells, sub_st = set(), 0
                        _emit(emit, "[i] 地铁已关闭（metro_on=False），跳过 subway 解析")

                    rnd_v = random.Random((SEED or 0) ^ 0x5EED)
                    if tree_on:
                        veg = apply_vegetation(extras, H,
                                               set(occupied) | set(wet_cells) | set(road_keys),
                                               rnd_v)
                        ring = ring_trees(extras, H, rnd_v)
                        tree_count += veg + ring
                    else:
                        veg = ring = 0
                    if LANDUSE_DETAIL_ON:
                        # 即使 tree_on=False，也要保留农田小麦和住宅灌木；
                        # 森林补树属于额外植被，跟随 tree_on 开关。
                        land = apply_landuse_details(extras, H, occupied,
                                                     wet_cells | set(road_keys),
                                                     wet_cells, rnd_v,
                                                     extra_trees=bool(tree_on))
                        tree_count += land.get("forest_trees", 0)
                        _emit(emit, "[+] 植被 %d 丛，边缘云杉 %d 棵；"
                                    "农田小麦 %d 格，森林补树 %d 棵，住宅灌木 %d 格" % (
                                        veg, ring, land.get("wheat", 0),
                                        land.get("forest_trees", 0),
                                        land.get("bushes", 0)))
                else:
                    warnings.append("没有取到 OSM 数据，本次只有地形")
            else:
                _emit(emit, "[i] 已关闭 OSM，生纯地形")

            # ---------- 2.2 插件生命周期：建筑完成（纯地形也会触发） ----------
            _check_cancel(cancel_callback, emit, "建筑阶段完成后")
            plugin_api = plugin_manager.run_plugins("after_buildings", {
                "bbox": (south, west, north, east), "size": size, "width": width,
                "H": H, "extras": extras, "proj": proj, "roads": plugin_roads,
                "road_cells": set(road_keys) if "road_keys" in locals() else set(),
                "buildings": plugin_buildings, "block_entities": BLOCK_ENTITIES,
                "seed": SEED, "meta": {"world_name": level_name},
            })
            extras = plugin_api.extras if plugin_api.extras is not None else extras
            plugin_results.extend(plugin_manager.last_ran)

            # ---------- 2.5 插件生命周期：全部地形/建筑完成、写区块之前 ----------
            plugin_api = plugin_manager.run_plugins("before_write", {
                "bbox": (south, west, north, east), "size": size, "width": width,
                "H": H, "extras": extras, "proj": proj, "roads": plugin_roads,
                "road_cells": set(road_keys) if "road_keys" in locals() else set(),
                "buildings": plugin_buildings, "block_entities": BLOCK_ENTITIES,
                "seed": SEED, "meta": {"world_name": level_name},
            })
            extras = plugin_api.extras if plugin_api.extras is not None else extras
            plugin_results.extend(plugin_manager.last_ran)
            if plugin_results:
                _emit(emit, "[+] 插件生命周期执行完成：%d 次调用" % len(plugin_results))
            for _stem, _err in list(plugin_manager.errors.items()):
                warnings.append("插件失败：%s" % _stem)

            progress_preview(force=True)
            if streaming_mode:
                if stream_memory_check(emit, stream_memory_limit_mb, "before_write"):
                    # 阈值触发时把 extras/ground 的缓存列也刷到磁盘，确保
                    # gc 能真正回收 ChunkSpool.cache，而不是只回收临时对象。
                    for _spool in (extras, ground if 'ground' in locals() else None):
                        if hasattr(_spool, "flush"):
                            _spool.flush()

            # ---------- 3. 写区块 ----------
            _check_cancel(cancel_callback, emit, "写区块前")
            if streaming_mode:
                _emit(emit, "[>] 流式写盘：按 region 分块编码，单次内存只保留一个批次")
                total_chunks = max(1, ((width // 16) ** 2))
                written, nbytes, region_count = stream_write_world(
                    world_dir, H, extras, (ground if 'ground' in locals() else {}),
                    width, emit=emit, progress_preview=progress_preview,
                    incremental=incremental,
                    incremental_overwrite=incremental_overwrite,
                    backup_on=bool(backup_on),
                    batch_chunks=int(stream_batch_chunks),
                    cache_dir=stream_cache_root,
                    memory_limit_mb=stream_memory_limit_mb,
                    cancel_callback=cancel_callback)
                stale = 0
                touched = set()
                _emit(emit, "[+] 流式写盘完成：%d 个区块，%d 个 region，%d 字节" % (
                    written, region_count, nbytes))
            else:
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
                entity_by_chunk = {}
                for rec in ENTITY_LIST:
                    ex, ez = int(rec.get("x", 0)), int(rec.get("z", 0))
                    if not (0 <= ex < width and 0 <= ez < width):
                        continue
                    entity_by_chunk.setdefault((ex >> 4, ez >> 4), []).append(rec)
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
                    if info.get("loot_table"):
                        ent_by_chunk.setdefault((ex >> 4, ez >> 4), []).append(Cmp(
                            id=Str("minecraft:chest"), x=I(ex), y=I(ey), z=I(ez),
                            LootTable=Str(str(info["loot_table"])),
                            LootTableSeed=L(int(info.get("loot_seed", 0) or 0))))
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
                jobs = [{"cx": cx, "cz": cz, "cols": cols,
                         "extras": extra_by_chunk.get((cx, cz), {}),
                         "ents": ent_by_chunk.get((cx, cz), []),
                         "entities": entity_by_chunk.get((cx, cz), [])}
                        for (cx, cz), cols in sorted(cols_by_chunk.items())]
                touched = set()
                progress_step = max(1, total_chunks // 10)

                def accept_chunk(result):
                    nonlocal written
                    cx, cz, payload = result
                    idx = chunk_index(cx, cz)
                    if idx in touched:
                        return
                    entries[idx] = (payload, now)
                    touched.add(idx)
                    written += 1
                    if written == 1 or written % progress_step == 0 or written == total_chunks:
                        _emit(emit, "[>] 区块 %d/%d 完成" % (written, total_chunks))
                        progress_preview(force=True)

                if incremental:
                    _emit(emit, "[>] 增量安全模式：只填旧空气格；已有方块与玩家基地全部保留")
                _check_cancel(cancel_callback, emit, "编码区块前")
                if MAX_WORKERS > 1 and len(jobs) > 2:
                    _emit(emit, "[>] 并行编码 %d 个区块（%d 进程）" % (len(jobs), MAX_WORKERS))
                    build_chunks(jobs, MAX_WORKERS, emit, on_result=accept_chunk,
                                 max_workers=MAX_WORKERS, chunksize=CHUNK_BATCH)
                    _check_cancel(cancel_callback, emit, "并行编码结束后")
                    _emit(emit, "[>] 区块 %d/%d 完成" % (written, total_chunks))
                else:
                    for job_index, j in enumerate(jobs):
                        if job_index % 64 == 0:
                            _check_cancel(cancel_callback, emit, "编码区块批次前")
                        accept_chunk(_chunk_job(j))
                progress_preview(force=True)
                _check_cancel(cancel_callback, emit, "region 落盘前")
                try:
                    nbytes = write_region(region_path, entries, incremental=incremental,
                                          merge_indices=touched,
                                          incremental_overwrite=incremental_overwrite,
                                          backup=bool(backup_on))
                except SaveWriteError as exc:
                    _emit(emit, "[!] %s" % exc)
                    raise
                _emit(emit, "[+] region 写入完成：%d 个新区块，文件共 %d 个区块条目，%d 字节" % (
                    written, len(entries), nbytes))
                if stale:
                    _emit(emit, "[i] 文件里原有 %d 个区块，本次写入 %d 个，其余保留" % (
                        stale, written))

            _check_cancel(cancel_callback, emit, "写盘完成，后处理前")
            schem = None
            if schematic:
                try:
                    # 流式模式写完后 extras 已按 Region 释放；从 .mca 回读，
                    # 保证 .schem 仍包含完整城市，而不是空字典。
                    schem = export_to_schematic(
                        world_dir, os.path.join(world_dir, "export.schem"),
                        None if streaming_mode else H,
                        None if streaming_mode else extras)
                    _emit(emit, "[+] 投影文件：%s（%d x %d x %d，%d 种方块，%.1f KB）" % (
                        schem["path"], schem["size"][0], schem["size"][1],
                        schem["size"][2], schem["palette"], schem["bytes"] / 1024.0))
                except Exception as exc:
                    _emit(emit, "[!] 投影导出失败：%s" % exc)
                    warnings.append("投影文件导出失败")

            datapack_info = None
            if datapack_on:
                try:
                    include_structure = not streaming_mode
                    datapack_info = export_datapack(
                        world_dir, emit=emit, include_structure=include_structure)
                    if not include_structure:
                        warnings.append("大图流式模式跳过 DataPack 结构 NBT，"
                                        "可对小块地图单独导出完整结构")
                    _emit(emit, "[i] 数据包定位命令：%s" % datapack_info["locate"])
                except Exception as exc:
                    _emit(emit, "[!] 数据包生成失败：%s" % exc)
                    warnings.append("数据包生成失败")

            preview = render_height_preview(H, os.path.join(world_dir, "preview.png"), size=256)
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

            # ---------- 4.5 插件生命周期：区域文件写完之后 ----------
            plugin_api = plugin_manager.run_plugins("after_write", {
                "bbox": (south, west, north, east), "size": size, "width": width,
                "H": H, "extras": extras, "proj": proj, "roads": plugin_roads,
                "road_cells": set(road_keys) if "road_keys" in locals() else set(),
                "buildings": plugin_buildings, "block_entities": BLOCK_ENTITIES,
                "world_dir": world_dir, "seed": SEED,
                "meta": {"world_name": level_name, "written_chunks": written,
                         "region_bytes": nbytes},
            })
            extras = plugin_api.extras if plugin_api.extras is not None else extras
            plugin_results.extend(plugin_manager.last_ran)
            if plugin_manager.last_ran:
                _emit(emit, "[+] after_write 插件：%s" % ", ".join(plugin_manager.last_ran))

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
            if incremental:
                _emit(emit, "[i] 增量模式：旧存档里可能有玩家建筑，跳过逐格自检")
            elif streaming_mode:
                _emit(emit, "[i] 流式大图：跳过逐格自检（自检只支持单 region 小图）")
            elif run_verify:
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
                "lights": binfo.get("lights", 0),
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
                "incremental": bool(incremental),
                "incremental_overwrite": bool(incremental_overwrite),
                "custom_geojson": custom_geojson_path,
                "local_osm": local_osm_path,
                "palette": palette_path,
                "traffic": traffic_stats,
                "plugins": sorted(set(plugin_results)),
                "translation": translation_stats,
                "workers": MAX_WORKERS,
                "progress_preview": progress_preview_path,
                "proxy": proxy or "",
                "backup_on": bool(backup_on),
                "biome_on": bool(biome_on),
                "streaming": bool(streaming_mode),
                "stream_cache": bool(stream_cache_root),
                "stream_memory_limit_mb": int(stream_memory_limit_mb),
                "datapack": datapack_info,
                "datapack_root": datapack_info["root"] if datapack_info else None,
                "create_on": bool(create_on),
                "seam_smooth": bool(seam_smooth_on),
                "latitude": REGION_LAT,
                "verify": report,
                "elapsed": elapsed,
                "warnings": warnings,
            }
        finally:
            _restore(snap)
            if spool_root:
                shutil.rmtree(spool_root, ignore_errors=True)
            if stream_cache_owned and stream_cache_root:
                shutil.rmtree(stream_cache_root, ignore_errors=True)


__all__ = ["generate_world", "verify_world", "export_zip", "export_bundle", "read_dem",
           "Projector", "mercator", "make_demo_heightmap", "parse_buildings",
           "parse_roads", "parse_water", "parse_parks", "apply_roads",
           "apply_water", "apply_parks", "build_structure", "fetch_osm",
           "load_custom_geojson", "load_local_osm", "load_palette",
           "load_plugins", "apply_traffic", "render_height_preview",
           "write_region", "build_chunks", "BLOCKS",
           "detect_proxy_candidates", "clear_osm_cache",
           "fetch_satellite_image", "backup_region", "list_backups",
           "restore_backup", "export_to_structure_nbt", "export_to_obj",
           "export_to_sponge_schem", "export_to_schematic", "export_datapack",
           "stream_write_world", "smooth_fit_seams", "apply_landuse_details",
           "ChunkSpool", "SurfGrid", "ZoneGrid", "region_file", "region_files",
           "RegionNbtCache", "assemble_cached_regions", "stream_memory_check",
           "STREAM_MEMORY_LIMIT_MB", "PluginManager", "PluginAPI",
           "PLUGIN_API_VERSION", "PLUGIN_STAGES", "BID_SLIME"]
