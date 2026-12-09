# -*- coding: utf-8 -*-
"""
MC-OSM-Generator 无头服务器入口。

设计目标：腐竹不用打开 GUI，只要给容器一个 BBOX 环境变量，就能在后台静默
生成城市并写入 /data。所有参数都可以用环境变量覆盖，也可以命令行传参。

示例：
  BBOX="39.90,116.39,39.92,116.42" MAP_SIZE=2048 WORLD_NAME=BeijingCity \
      python headless_server.py

  docker run --rm -v "$PWD/output:/data" \
      -e BBOX="39.90,116.39,39.92,116.42" -e MAP_SIZE=2048 \
      mc-osm-generator

BBOX 顺序固定为 (south, west, north, east)，与 core.generate_world 一致；
也兼容 "west,south,east,north" 的常见写法（自动识别纬度/经度范围）。
"""

import json
import multiprocessing
import os
import sys
import time
import traceback
from typing import Tuple

import core


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "y", "on", "是")


def _env_int(name: str, default: int) -> int:
    try:
        return int(float(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


def _parse_bbox(raw: str) -> Tuple[float, float, float, float]:
    text = str(raw or "").strip().replace("，", ",")
    parts = [p.strip() for p in text.split(",") if p.strip()]
    if len(parts) != 4:
        raise ValueError("BBOX 必须是四个数字：south,west,north,east")
    a, b, c, d = [float(v) for v in parts]
    # 优先按 core 的 south,west,north,east 解释
    south, west, north, east = a, b, c, d
    ok = (-90 <= south < north <= 90) and (-180 <= west < east <= 180)
    if not ok:
        # 兼容 west,south,east,north 写法
        west, south, east, north = a, b, c, d
        ok = (-90 <= south < north <= 90) and (-180 <= west < east <= 180)
    if not ok:
        raise ValueError("BBOX 不合法：请使用 south,west,north,east（纬度 south<north，经度 west<east）")
    return south, west, north, east


def _log(msg: str) -> None:
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def main() -> int:
    # PyInstaller / Windows spawn 的兜底；容器里也安全
    try:
        multiprocessing.freeze_support()
    except Exception:
        pass

    raw_bbox = os.environ.get("BBOX", "")
    if not raw_bbox and len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        raw_bbox = sys.argv[1]
    try:
        bbox = _parse_bbox(raw_bbox)
    except Exception as exc:
        _log("[!] %s" % exc)
        _log("用法：BBOX='39.90,116.39,39.92,116.42' python headless_server.py")
        return 2

    output_dir = os.path.abspath(os.path.expanduser(
        os.environ.get("OUTPUT_DIR") or os.environ.get("SAVE_PATH") or "/data"))
    world_name = (os.environ.get("WORLD_NAME") or "OSMWorld").strip() or "OSMWorld"
    save_path = os.path.abspath(os.path.expanduser(
        os.environ.get("WORLD_DIR") or os.path.join(output_dir, world_name)))
    os.makedirs(output_dir, exist_ok=True)
    os.makedirs(save_path, exist_ok=True)

    map_size = max(16, _env_int("MAP_SIZE", 2048))
    streaming = _env_bool("STREAMING", map_size >= core.STREAM_MAP_THRESHOLD)
    workers = max(1, _env_int("WORKERS", 1))
    if _env_int("MAX_WORKERS", 0):
        workers = max(1, _env_int("MAX_WORKERS", workers))

    kwargs = dict(
        map_size=map_size,
        world_name=world_name,
        use_osm=_env_bool("USE_OSM", True),
        use_cache=_env_bool("USE_CACHE", True),
        fit_existing=_env_bool("FIT_EXISTING", False),
        seed=_env_int("SEED", core.SEED),
        streaming=streaming,
        datapack_on=_env_bool("DATAPACK", True),
        create_on=_env_bool("CREATE_FACTORY", True),
        landuse_detail_on=_env_bool("LANDUSE_DETAIL", True),
        seam_smooth_on=_env_bool("SEAM_SMOOTH", True),
        run_verify=_env_bool("RUN_VERIFY", False),
        workers=workers,
        max_workers=workers,
        backup_on=_env_bool("BACKUP", True),
        make_zip=_env_bool("MAKE_ZIP", False),
        incremental=_env_bool("INCREMENTAL", False),
        incremental_overwrite=_env_bool("INCREMENTAL_OVERWRITE", False),
    )

    # 本地 OSM / GeoJSON / 高程图：全部可选
    for env_name, arg_name in (("LOCAL_OSM", "local_osm_path"),
                               ("CUSTOM_GEOJSON", "custom_geojson_path"),
                               ("HEIGHTMAP", "heightmap_path"),
                               ("PALETTE", "palette_path")):
        value = os.environ.get(env_name)
        if value:
            kwargs[arg_name] = os.path.abspath(os.path.expanduser(value))
    if os.environ.get("PROXY"):
        kwargs["proxy"] = os.environ["PROXY"]
    if os.environ.get("PROGRESS_PREVIEW"):
        kwargs["progress_preview_path"] = os.path.abspath(
            os.path.expanduser(os.environ["PROGRESS_PREVIEW"]))

    _log("MC-OSM-Generator 无头模式启动")
    _log("bbox=%s  map=%d  流式=%s  进程=%d" % (bbox, map_size, streaming, workers))
    _log("输出目录=%s" % save_path)

    try:
        result = core.generate_world(bbox, save_path, _log, **kwargs)
    except Exception:
        traceback.print_exc()
        _log("[!] 生成失败")
        return 1

    summary_path = os.path.join(save_path, "headless_result.json")
    try:
        with open(summary_path, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2, default=str)
    except Exception as exc:
        _log("[!] 结果摘要写入失败：%s" % exc)

    _log("生成完成：%d 个区块，%d 字节，存档 %s" % (
        result.get("chunks", 0), result.get("region_bytes", 0),
        result.get("world_dir", save_path)))
    if result.get("datapack_root"):
        _log("DataPack：%s" % result["datapack_root"])
    _log("结果摘要：%s" % summary_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
