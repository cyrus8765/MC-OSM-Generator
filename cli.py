#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
cli.py —— 无界面命令行入口（桌面、服务器、iPhone 上的 a-Shell / Pythonista 都能跑）。

它只依赖 core.py 和一个标准库 argparse，不碰 Streamlit、不碰 Tk，
所以是 iOS 端最省事的形态：一条命令，吐出存档目录 + zip + 投影 + 预览图。

例子：
    python3 cli.py --bbox 47.3720,8.5380,47.3800,8.5480 --size 128 --zip
    python3 cli.py --bbox 47.3720,8.5380,47.3800,8.5480 --size 96 --schem --out ./MyCity
"""

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.request

import core

BUILD_RE = re.compile(r"生成建筑\s*(\d+)\s*/\s*(\d+)")


CURRENT_VERSION = "2.1.5"


def _configure_stdio():
    """Windows 控制台默认可能是 cp1252，中文 help/日志会直接抛 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def parse_bbox(text):
    parts = [p for p in re.split(r"[,\s]+", str(text).strip()) if p]
    if len(parts) != 4:
        raise ValueError("bbox 需要 4 个数字：south,west,north,east")
    south, west, north, east = [float(p) for p in parts]
    if not (south < north and west < east):
        raise ValueError("bbox 要求 south < north 且 west < east")
    return south, west, north, east


def percent_from_line(line, current):
    pct = current
    hit = BUILD_RE.search(line)
    if hit:
        done, total = int(hit.group(1)), int(hit.group(2))
        if total > 0:
            pct = max(pct, 8.0 + 62.0 * done / total)
    if "生态分区" in line:
        pct = max(pct, 12.0)
    if "水系" in line:
        pct = max(pct, 16.0)
    if "道路" in line:
        pct = max(pct, 24.0)
    if "桥梁" in line:
        pct = max(pct, 34.0)
    if "地铁" in line:
        pct = max(pct, 42.0)
    if "建筑：" in line:
        pct = max(pct, 72.0)
    if "植被" in line or "行道树" in line:
        pct = max(pct, 80.0)
    if "写入区块" in line or "编码区块" in line or "流式区块" in line:
        pct = max(pct, 88.0)
    if "俯视预览图" in line:
        pct = max(pct, 94.0)
    if "自检" in line:
        pct = max(pct, 97.0)
    return min(pct, 99.0)


def human_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return "%.1f %s" % (n, unit)
        n /= 1024.0
    return "%.1f GB" % n


RELEASE_API = "https://api.github.com/repos/cyrus8765/MC-OSM-Generator/releases/latest"


def _github_json(url):
    headers = {
        "User-Agent": "MC-OSM-CLI/%s" % CURRENT_VERSION,
        "Accept": "application/vnd.github+json",
    }
    token = os.getenv("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = "Bearer %s" % token
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _latest_release_fallback():
    """
    GitHub API 对未登录 IP 有 60 次/小时限制；被限流时改用 Release 页重定向。
    资产名沿用本仓库约定：MC-OSM-Generator-<tag>-windows.zip。
    """
    page = "https://github.com/cyrus8765/MC-OSM-Generator/releases/latest"
    req = urllib.request.Request(page, headers={
        "User-Agent": "MC-OSM-CLI/%s" % CURRENT_VERSION})
    with urllib.request.urlopen(req, timeout=30) as resp:
        final_url = resp.geturl()
        html = resp.read().decode("utf-8", "replace")
    match = re.search(r"/releases/tag/([^/?#]+)", final_url)
    if not match:
        raise RuntimeError("无法从 Release 页面解析最新版本号")
    tag = match.group(1)
    base = ("https://github.com/cyrus8765/MC-OSM-Generator/releases/download/"
            + tag + "/")
    name = "MC-OSM-Generator-%s-windows.zip" % tag
    assets = [{
        "name": name,
        "browser_download_url": base + name,
        "size": 0,
    }]
    if "SHA256SUMS.txt" in html:
        assets.append({
            "name": "SHA256SUMS.txt",
            "browser_download_url": base + "SHA256SUMS.txt",
            "size": 0,
        })
    print("[i] API 被限流，已改用 Release 页面：%s" % tag)
    return {"tag_name": tag, "assets": assets}


def download_latest(out_dir="."):
    """从 GitHub 最新 Release 下载 Windows 单包，并用 SHA256SUMS.txt 校验。"""
    out_dir = os.path.abspath(os.path.expanduser(out_dir or "."))
    os.makedirs(out_dir, exist_ok=True)
    print("[>] 查询最新 Release…")
    try:
        release = _github_json(RELEASE_API)
    except Exception as exc:
        print("[!] GitHub API 查询失败：%s" % exc)
        release = _latest_release_fallback()
    tag = release.get("tag_name") or "latest"
    assets = release.get("assets") or []
    zips = [a for a in assets if str(a.get("name", "")).lower().endswith(".zip")]
    if not zips:
        raise RuntimeError("最新 Release 没有 zip 资产：%s" % tag)
    asset = zips[0]
    name = asset["name"]
    target = os.path.join(out_dir, name)
    url = asset["browser_download_url"]
    print("[i] 版本 %s" % tag)
    print("[i] 下载 %s（%s）" % (name, human_size(asset.get("size", 0))))
    req = urllib.request.Request(url, headers={
        "User-Agent": "MC-OSM-CLI/%s" % CURRENT_VERSION})
    digest = hashlib.sha256()
    done = 0
    total = int(asset.get("size") or 0)
    with urllib.request.urlopen(req, timeout=60) as resp, open(target, "wb") as fp:
        while True:
            chunk = resp.read(1024 * 256)
            if not chunk:
                break
            fp.write(chunk)
            digest.update(chunk)
            done += len(chunk)
            if total and sys.stdout.isatty():
                sys.stdout.write("\r[%3d%%] %s" % (
                    int(done * 100 / total), human_size(done)))
                sys.stdout.flush()
    if sys.stdout.isatty():
        sys.stdout.write("\n")
    print("[+] 已保存：%s（%s）" % (target, human_size(done)))

    sums = next((a for a in assets
                 if str(a.get("name", "")).lower() == "sha256sums.txt"), None)
    if sums:
        try:
            req = urllib.request.Request(sums["browser_download_url"], headers={
                "User-Agent": "MC-OSM-CLI/%s" % CURRENT_VERSION})
            with urllib.request.urlopen(req, timeout=30) as resp:
                text = resp.read().decode("utf-8", "replace")
            expected = ""
            for line in text.splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[-1].lstrip("*") == name:
                    expected = parts[0].lower()
                    break
            actual = digest.hexdigest().lower()
            if expected and expected != actual:
                raise RuntimeError("SHA-256 不匹配：期望 %s，实际 %s" % (expected, actual))
            if expected:
                print("[+] SHA-256 校验通过：%s" % actual)
            else:
                print("[!] SHA256SUMS.txt 里没有 %s，跳过比对" % name)
        except Exception as exc:
            print("[!] 校验失败：%s" % exc, file=sys.stderr)
            return {"path": target, "verified": False, "ok": False}
    else:
        print("[!] Release 没有 SHA256SUMS.txt，跳过校验")
    return {"path": target, "verified": bool(sums), "ok": True}


def main(argv=None):
    _configure_stdio()
    ap = argparse.ArgumentParser(
        prog="cli.py", description="现实世界 → Minecraft 存档（无界面版）")
    ap.add_argument("--version", action="version",
                    version="MC-OSM-CLI %s" % CURRENT_VERSION)
    ap.add_argument("--bbox", default="",
                    help="south,west,north,east，例如 47.3720,8.5380,47.3800,8.5480")
    ap.add_argument("--download-latest", nargs="?", const=".", default=None,
                    metavar="DIR",
                    help="一键下载最新 Windows 单包到 DIR（默认当前目录）并校验 SHA-256")
    ap.add_argument("--size", type=int, default=96, help="地图边长（方块），默认 96")
    ap.add_argument("--out", default="", help="输出目录，默认 ./<name>")
    ap.add_argument("--name", default="OSMWorld", help="世界名，默认 OSMWorld")
    ap.add_argument("--schem", action="store_true", help="额外导出 export.schem 投影")
    ap.add_argument("--zip", action="store_true", help="额外打包 <name>.zip")
    ap.add_argument("--workers", type=int, default=1,
                    help="多进程编码数量，默认 1；建议不超过物理核心数，iOS 上保持 1")
    ap.add_argument("--osm-json", default="", help="离线 OSM JSON（不联网时用）")
    ap.add_argument("--heightmap", default="", help="灰度高程图 / GeoTIFF 路径")
    ap.add_argument("--no-verify", action="store_true", help="跳过逐格自检（更快）")
    ap.add_argument("--no-datapack", action="store_true", help="不生成 DataPack")
    ap.add_argument("--no-create", action="store_true", help="不生成 Create 静态工厂")
    ap.add_argument("--stream", dest="streaming", action="store_true",
                    help="强制流式写盘（大图默认自动开启）")
    ap.add_argument("--no-stream", dest="streaming", action="store_false",
                    help="关闭流式写盘（仅 <=512 小图可关闭；>512 强制流式）")
    ap.set_defaults(streaming=None)
    ap.add_argument("--quiet", action="store_true", help="只输出最终 JSON")
    ap.add_argument("--plugins", default="",
                    help="启用的插件 ID，逗号分隔；all 表示全部启用，留空表示关闭")
    ap.add_argument("--plugin-dir", default="",
                    help="插件目录，默认 cli.py 同级的 plugins/")
    ap.add_argument("--translate", nargs="?", const="auto", default="off",
                    choices=("off", "auto", "argos", "translators",
                             "ollama", "openai", "libretranslate"),
                    help="翻译告示牌名称：off/auto/argos/translators/ollama/"
                         "openai/libretranslate；不带值等价于 auto")
    ap.add_argument("--translate-to", default="zh",
                    help="翻译目标语言，默认 zh（简体中文）")
    ap.add_argument("--translate-from", default="auto",
                    help="源语言，默认 auto；Argos 会按文字脚本做保守判断")
    ap.add_argument("--translate-engine", default="bing",
                    help="Translators 库的引擎，默认 bing；如 google / alibaba")
    ap.add_argument("--translate-model", default="",
                    help="Ollama / OpenAI 兼容接口的模型名")
    ap.add_argument("--translate-endpoint", default="",
                    help="自定义翻译服务地址；Ollama 默认 127.0.0.1:11434")
    ap.add_argument("--translate-api-key", default="",
                    help="OpenAI 兼容接口 Token；默认读 MC_OSM_TRANSLATE_API_KEY")
    ap.add_argument("--translate-cache", default="",
                    help="翻译缓存 JSON 路径，默认用户目录下")
    ap.add_argument("--translate-max-items", type=int, default=80,
                    help="单次最多翻译多少个唯一名称，默认 80")
    args = ap.parse_args(argv)

    if args.download_latest is not None:
        try:
            info = download_latest(args.download_latest)
        except Exception as exc:
            print("[x] 下载失败：%s" % exc, file=sys.stderr)
            return 1
        if not args.quiet:
            print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0 if info.get("ok") else 1

    if not args.bbox:
        print("[x] 缺少 --bbox；或者使用 --download-latest 只下载 Windows 包",
              file=sys.stderr)
        return 2

    try:
        bbox = parse_bbox(args.bbox)
    except ValueError as exc:
        print("[x] %s" % exc, file=sys.stderr)
        return 2

    size = max(16, min(4096, int(args.size)))
    name = (args.name or "OSMWorld").strip() or "OSMWorld"
    out_dir = os.path.abspath(args.out or os.path.join(os.getcwd(), name))
    parent = os.path.dirname(out_dir) or "."
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)

    state = {"pct": 0.0}
    last_line = {"text": ""}

    def on_progress(msg):
        text = str(msg)
        last_line["text"] = text
        state["pct"] = percent_from_line(text, state["pct"])
        if not args.quiet and sys.stdout.isatty():
            sys.stdout.write("\r[%3d%%] %-70s" % (int(state["pct"]), text[:70]))
            sys.stdout.flush()
        elif not args.quiet:
            print("[%3d%%] %s" % (int(state["pct"]), text))

    if not args.quiet:
        print("[i] bbox = (%.6f, %.6f, %.6f, %.6f)  size = %d" % (bbox + (size,)))
        print("[i] 输出：%s" % out_dir)

    try:
        result = core.generate_world(
            bbox=bbox,
            save_path=out_dir,
            status_callback=on_progress,
            map_size=size,
            heightmap_path=args.heightmap or None,
            use_osm=not bool(args.osm_json),
            osm_file=args.osm_json or "",
            schematic=bool(args.schem),
            workers=int(args.workers or 1),
            run_verify=not args.no_verify,
            streaming=args.streaming,
            datapack_on=not bool(args.no_datapack),
            create_on=not bool(args.no_create),
            plugins_enabled=(None if str(args.plugins).strip().lower() == "all"
                             else [p.strip() for p in str(args.plugins).split(",")
                                   if p.strip()]),
            plugin_dir=(args.plugin_dir or
                        os.path.join(os.path.dirname(os.path.abspath(__file__)), "plugins")),
            translate_on=(args.translate != "off"),
            translate_target=args.translate_to,
            translate_provider=args.translate,
            translate_source=args.translate_from,
            translate_engine=args.translate_engine,
            translate_model=args.translate_model,
            translate_endpoint=args.translate_endpoint,
            translate_api_key=args.translate_api_key,
            translate_cache_path=(args.translate_cache or None),
            translate_max_items=int(args.translate_max_items),
        )
    except KeyboardInterrupt:
        print("\n[x] 已中断", file=sys.stderr)
        return 130
    except Exception as exc:
        print("\n[x] 生成失败：%s" % exc, file=sys.stderr)
        if not args.quiet:
            import traceback
            traceback.print_exc()
        return 1

    if not args.quiet and sys.stdout.isatty():
        sys.stdout.write("\r" + " " * 90 + "\r")
        sys.stdout.flush()

    schem_path = result.get("schematic") or ""
    if args.schem and not schem_path:
        # 内存里没有结构物时（空地/纯地形），回读 region 重新导出一份完整投影
        try:
            info = core.export_to_schematic(
                result["world_dir"],
                os.path.join(result["world_dir"], "export.schem"))
            schem_path = info["path"]
            print("[+] 投影（回读 region）：%s（%.1f KB）" % (
                schem_path, info["bytes"] / 1024.0))
        except Exception as exc:
            print("[!] 投影导出失败：%s" % exc, file=sys.stderr)

    zip_path = ""
    if args.zip:
        try:
            info = core.export_zip(result["world_dir"],
                                   os.path.join(os.path.dirname(result["world_dir"]),
                                                name + ".zip"))
            zip_path = info["zip_path"] if isinstance(info, dict) else (info or "")
        except Exception as exc:
            print("[!] 打包失败：%s" % exc, file=sys.stderr)

    summary = {
        "version": CURRENT_VERSION,
        "ok": bool(result.get("ok")),
        "problems": (result.get("verify") or {}).get("problems", 0),
        "world_dir": result.get("world_dir"),
        "preview": result.get("preview"),
        "schematic": schem_path,
        "zip": zip_path,
        "buildings": result.get("buildings", 0),
        "doors": result.get("doors", 0),
        "roads": result.get("roads", 0),
        "trees": result.get("trees", 0),
        "chests": result.get("chests", 0),
        "biomes": result.get("biomes", 0),
        "floor_area": result.get("floor_area", 0),
        "road_area": result.get("road_area", 0),
        "elapsed": round(float(result.get("elapsed", 0)), 2),
    }

    if not args.quiet:
        print("=" * 62)
        print("自检：%s（问题 %d 处）" % ("通过" if summary["ok"] else "未通过",
                                          summary["problems"]))
        print("建筑 %d · 门 %d · 道路格 %d · 树 %d · 宝箱 %d · 群系 %d" % (
            summary["buildings"], summary["doors"], summary["roads"],
            summary["trees"], summary["chests"], summary["biomes"]))
        print("建筑面积 %.0f m² · 道路 %.0f m² · 耗时 %.2fs" % (
            summary["floor_area"], summary["road_area"], summary["elapsed"]))
        print("存档：%s" % summary["world_dir"])
        if summary["preview"]:
            print("预览：%s" % summary["preview"])
        if summary["schematic"]:
            print("投影：%s（%s）" % (summary["schematic"],
                                     human_size(os.path.getsize(summary["schematic"]))))
        if summary["zip"]:
            print("压缩包：%s（%s）" % (summary["zip"],
                                       human_size(os.path.getsize(summary["zip"]))))

    print(json.dumps(summary, ensure_ascii=False))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()
    sys.exit(main())
