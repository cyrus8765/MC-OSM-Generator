# -*- coding: utf-8 -*-
"""
server.py —— Minecraft 地图生成器的 FastAPI 后端。

它把原来 Streamlit 的单文件界面拆成"后端 + 静态前端"：
1. GET  /             返回同目录下的 index.html（纯静态页面，不经过模板引擎）；
2. WS   /ws/generate  收到 JSON 参数后，在线程里跑 core.generate_world，
                      把 status_callback 接成 WebSocket 文本帧实时推日志；
3. GET  /api/zip      生成结束后的存档压缩包下载（只有后端登记过的路径才可下载）。

日志不走主线程：生成任务在 threading.Thread 里跑，进度先塞进 queue.Queue，
再由一个协程把队列清空并 send_text 出去。这样生成再慢也不会卡住事件循环。

启动：
    pip install fastapi "uvicorn[standard]"
    uvicorn server:app --host 0.0.0.0 --port 8000 --reload
"""

import asyncio
import hashlib
import json
import os
import queue
import tempfile
import threading
import traceback

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

import core


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INDEX_FILE = os.path.join(BASE_DIR, "index.html")

app = FastAPI(title="Minecraft 地图生成器", version="1.0")

# 同一时刻只允许一个生成任务：core 内部虽然有锁，但排队等锁的体验很差，
# 这里直接用一把非阻塞锁，忙的时候立刻回一句"正在生成"。
BUSY = threading.Lock()

# 只有这里登记过的 zip 才允许 /api/zip 下载，避免变成任意文件读取
ZIP_TOKENS = {}
ZIP_LOCK = threading.Lock()


def default_saves_dir():
    """Windows 上就是 %APPDATA%\\.minecraft\\saves，其它系统退回用户目录。"""
    appdata = os.getenv("APPDATA")
    if appdata:
        return os.path.join(appdata, ".minecraft", "saves")
    return os.path.join(os.path.expanduser("~"), ".minecraft", "saves")


def register_zip(zip_path):
    """把 zip 路径登记成一个短 token，前端拿 token 去下载。"""
    if not zip_path:
        return None
    raw = ("mc-zip:%s:%d" % (zip_path, os.path.getmtime(zip_path))).encode("utf-8")
    token = hashlib.sha1(raw).hexdigest()[:16]
    with ZIP_LOCK:
        ZIP_TOKENS[token] = zip_path
    return token


# ============================================================================
# 静态页面
# ============================================================================
@app.get("/", response_class=HTMLResponse)
async def index():
    """把 index.html 原样吐回去；文件不在就明确报错，别让前端白屏。"""
    if not os.path.exists(INDEX_FILE):
        return HTMLResponse(
            "<h1>缺少 index.html</h1><p>请把 index.html 放在 server.py 同目录。</p>",
            status_code=500,
        )
    return FileResponse(INDEX_FILE, media_type="text/html; charset=utf-8")


@app.get("/api/health")
async def health():
    return {"ok": True, "busy": BUSY.locked(), "saves": default_saves_dir()}


@app.get("/api/file")
async def download_file(token: str):
    """下载登记过的任意产物（预览图 / 投影文件），同样只认登记过的短 token。"""
    with ZIP_LOCK:
        path = ZIP_TOKENS.get(token)
    if not path or not os.path.exists(path):
        return JSONResponse({"ok": False, "msg": "链接已失效，请重新生成"}, status_code=404)
    name = os.path.basename(path)
    media = "application/octet-stream"
    if name.endswith(".png"):
        media = "image/png"
    return FileResponse(path, media_type=media, filename=name)


@app.get("/api/zip")
async def download_zip(token: str):
    """下载登记过的存档压缩包。"""
    with ZIP_LOCK:
        path = ZIP_TOKENS.get(token)
    if not path or not os.path.exists(path):
        return JSONResponse({"ok": False, "msg": "链接已失效，请重新生成"}, status_code=404)
    return FileResponse(path, media_type="application/zip",
                        filename=os.path.basename(path))


# ============================================================================
# 参数整理
# ============================================================================
def parse_job(payload):
    """
    把前端发来的 JSON 整理成 core.generate_world 的参数。
    缺参数就抛 ValueError，前端能直接看到哪一项填错了。
    """
    bbox = payload.get("bbox")
    if not (isinstance(bbox, (list, tuple)) and len(bbox) == 4):
        raise ValueError("bbox 必须是 [south, west, north, east] 四个数字")
    try:
        south, west, north, east = [float(v) for v in bbox]
    except (TypeError, ValueError):
        raise ValueError("bbox 里有非数字")
    if not (-90.0 <= south < north <= 90.0):
        raise ValueError("纬度不合法：需要 -90 <= south < north <= 90")
    if not (-180.0 <= west < east <= 180.0):
        raise ValueError("经度不合法：需要 -180 <= west < east <= 180")

    world_name = str(payload.get("world_name") or "OSMWorld").strip() or "OSMWorld"
    save_path = str(payload.get("save_path") or "").strip()
    saves_dir = str(payload.get("saves_dir") or "").strip()
    if not save_path:
        if not saves_dir:
            saves_dir = default_saves_dir()
        save_path = os.path.join(saves_dir, world_name)
    save_path = os.path.abspath(save_path)

    try:
        map_size = int(payload.get("map_size") or 100)
    except (TypeError, ValueError):
        raise ValueError("map_size 必须是整数")
    map_size = max(64, min(256, map_size))

    roof_style = str(payload.get("roof_style") or "gable").lower()
    if roof_style not in ("gable", "flat"):
        roof_style = "gable"

    kwargs = {
        "bbox": (south, west, north, east),
        "save_path": save_path,
        "map_size": map_size,
        "world_name": world_name,
        "use_osm": bool(payload.get("use_osm", True)),
        "fit_existing": bool(payload.get("fit_existing", False)),
        "road_on": bool(payload.get("road_on", True)),
        "water_on": bool(payload.get("water_on", True)),
        "tree_on": bool(payload.get("tree_on", True)),
        "roof_style": roof_style,
        "make_zip": True,
        "schematic": bool(payload.get("schematic", True)),
    }
    if payload.get("workers") is not None:
        kwargs["workers"] = max(1, min(16, int(payload["workers"])))
    heightmap_path = payload.get("heightmap_path")
    if heightmap_path:
        kwargs["heightmap_path"] = os.path.abspath(str(heightmap_path))
    dem = payload.get("dem")
    if dem is not None:
        kwargs["dem"] = bool(dem)
    osm_file = payload.get("osm_file")
    if osm_file:
        kwargs["osm_file"] = os.path.abspath(str(osm_file))
    cache_dir = payload.get("cache_dir")
    if cache_dir:
        kwargs["cache_dir"] = os.path.abspath(str(cache_dir))
    if payload.get("seed") is not None:
        kwargs["seed"] = int(payload["seed"])
    return kwargs


def slim_result(result):
    """
    done 帧里的 result 要瘦一下：自检明细可能几百条，
    日志里已经逐条推过了，这里只留前后各 8 条，避免前端 JSON 太大。
    """
    out = dict(result)
    verify = out.get("verify")
    if isinstance(verify, dict):
        msgs = list(verify.get("messages") or [])
        out["verify"] = dict(verify)
        out["verify"]["messages"] = msgs[:8] + msgs[-8:] if len(msgs) > 16 else msgs
        out["verify"]["message_total"] = len(msgs)
    return out


# ============================================================================
# WebSocket 主流程
# ============================================================================
async def send_json(ws, obj):
    await ws.send_text(json.dumps(obj, ensure_ascii=False, default=str))


async def run_job(ws, payload):
    """跑一次生成：开线程、推日志、发 done。"""
    if not BUSY.acquire(blocking=False):
        await send_json(ws, {"type": "error", "msg": "已有任务在生成，请等它跑完"})
        return

    try:
        kwargs = parse_job(payload)
    except ValueError as e:
        BUSY.release()
        await send_json(ws, {"type": "error", "msg": str(e)})
        return
    except Exception as e:
        BUSY.release()
        await send_json(ws, {"type": "error",
                             "msg": "%s: %s" % (type(e).__name__, e)})
        return

    box = queue.Queue()
    loop = asyncio.get_running_loop()

    def on_progress(msg):
        # 这个函数在生成线程里被调用，只做入队，绝不碰事件循环
        loop.call_soon_threadsafe(box.put_nowait, {"type": "log", "msg": str(msg)})

    kwargs["status_callback"] = on_progress

    def worker():
        try:
            result = core.generate_world(**kwargs)
            payload_out = {"type": "done", "result": slim_result(result)}
            token = register_zip(result.get("zip_path"))
            if token:
                payload_out["download_url"] = "/api/zip?token=%s" % token
            files = {}
            for key in ("preview", "schematic"):
                t = register_zip(result.get(key))
                if t:
                    files[key] = "/api/file?token=%s" % t
            payload_out["files"] = files
            loop.call_soon_threadsafe(box.put_nowait, payload_out)
        except Exception as e:
            loop.call_soon_threadsafe(box.put_nowait, {
                "type": "error",
                "msg": "%s: %s" % (type(e).__name__, e),
                "traceback": traceback.format_exc(),
            })
        finally:
            BUSY.release()
            loop.call_soon_threadsafe(box.put_nowait, None)

    await send_json(ws, {"type": "start", "msg": "开始生成", "save_path": kwargs["save_path"]})
    threading.Thread(target=worker, name="mc-generate", daemon=True).start()

    closed = False
    while True:
        item = await loop.run_in_executor(None, box.get)
        if item is None:
            break
        if closed:
            continue
        try:
            await ws.send_text(json.dumps(item, ensure_ascii=False, default=str))
        except (WebSocketDisconnect, RuntimeError):
            # 前端关掉了页面：生成线程会继续跑完并落盘，只是不再推送
            closed = True


@app.websocket("/ws/generate")
async def ws_generate(ws: WebSocket):
    await ws.accept()
    await send_json(ws, {"type": "hello", "msg": "已连接",
                         "busy": BUSY.locked(), "saves": default_saves_dir()})
    while True:
        try:
            raw = await ws.receive_text()
        except WebSocketDisconnect:
            break
        if not raw or not raw.strip():
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            await send_json(ws, {"type": "error", "msg": "收到的东西不是合法 JSON"})
            continue
        if not isinstance(payload, dict):
            await send_json(ws, {"type": "error", "msg": "参数必须是一个 JSON 对象"})
            continue
        await run_job(ws, payload)


if __name__ == "__main__":
    uvicorn.run("server:app", host="0.0.0.0", port=8000, reload=False)
