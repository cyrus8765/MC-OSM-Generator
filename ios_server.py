#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ios_server.py —— 手机上用的本地网页版（纯标准库，不依赖 Streamlit / FastAPI）。

为什么单独写一个：
    iPhone 上装 a-Shell 或 Pythonista 后，pip 装 Streamlit 基本不现实（体积、性能、
    缺少编译环境）。所以这里只用 http.server + json + threading，起一个 127.0.0.1
    的小服务，Safari 打开就是一个为拇指设计的生成面板：填 bbox、点开始、看进度、
    下载 zip / .schem / 预览图。

运行（a-Shell / Pythonista / 电脑都一样）：
    python3 ios_server.py            # 默认 127.0.0.1:8765
    python3 ios_server.py --port 9000 --host 0.0.0.0

然后在 Safari 打开 http://127.0.0.1:8765
"""

import argparse
import json
import os
import re
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import core

BUILD_RE = re.compile(r"生成建筑\s*(\d+)\s*/\s*(\d+)")
MAX_LOG = 400

STATE = {
    "running": False,
    "pct": 0.0,
    "logs": [],
    "result": None,
    "error": "",
    "files": {},
    "started": 0.0,
    "elapsed": 0.0,
}
LOCK = threading.Lock()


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
    if "写入区块" in line or "编码区块" in line:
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


PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="theme-color" content="#070b14">
<title>MC-OSM · 手机生成器</title>
<style>
  :root{
    --bg:#070b14; --panel:rgba(12,19,33,.9); --line:rgba(34,230,255,.28);
    --cyan:#22e6ff; --violet:#a855f7; --pink:#ff4ecd; --text:#dbe7f3; --dim:#8ea7c4;
  }
  *{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
  body{
    margin:0;padding:14px 14px calc(24px + env(safe-area-inset-bottom));
    background:
      radial-gradient(680px 320px at 8% -10%, rgba(168,85,247,.26), transparent 60%),
      radial-gradient(560px 280px at 96% 0%, rgba(34,230,255,.18), transparent 58%),
      var(--bg);
    color:var(--text);font:15px/1.5 -apple-system,"SF Pro Text","PingFang SC",sans-serif;
    min-height:100vh;
  }
  h1{font-size:19px;margin:4px 0 2px;letter-spacing:.02em;
     background:linear-gradient(92deg,var(--cyan),var(--violet) 60%,var(--pink));
     -webkit-background-clip:text;background-clip:text;color:transparent}
  .sub{color:var(--dim);font-size:12px;margin-bottom:14px}
  .card{background:var(--panel);border:1px solid var(--line);border-radius:16px;
        padding:14px;margin-bottom:12px;box-shadow:0 0 26px rgba(34,230,255,.07)}
  .card h2{font-size:12px;letter-spacing:.16em;color:#9ecbff;margin:0 0 10px;
           font-weight:600;text-transform:uppercase}
  .grid{display:grid;grid-template-columns:1fr 1fr;gap:8px}
  label{display:block;font-size:11px;color:var(--dim);margin:0 0 4px;letter-spacing:.08em}
  input{
    width:100%;padding:11px 10px;border-radius:11px;border:1px solid rgba(34,230,255,.22);
    background:#0a1120;color:var(--text);font:15px ui-monospace,Menlo,monospace;
  }
  input:focus{outline:none;border-color:var(--cyan);box-shadow:0 0 0 3px rgba(34,230,255,.14)}
  .row{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-top:10px}
  .row .lab{font-size:13px;color:var(--text)}
  .row .hint{font-size:11px;color:var(--dim)}
  .switch{position:relative;width:48px;height:28px;flex:0 0 auto}
  .switch input{position:absolute;opacity:0;width:100%;height:100%;margin:0}
  .switch i{position:absolute;inset:0;border-radius:999px;background:#0a1120;
            border:1px solid rgba(34,230,255,.3);transition:.2s}
  .switch i::after{content:"";position:absolute;top:4px;left:4px;width:18px;height:18px;
                   border-radius:50%;background:#3b4c63;transition:.2s}
  .switch input:checked + i{background:linear-gradient(92deg,rgba(34,230,255,.35),rgba(168,85,247,.4))}
  .switch input:checked + i::after{transform:translateX(20px);background:var(--cyan)}
  button.primary{
    width:100%;padding:15px;border:0;border-radius:14px;font-size:16px;font-weight:700;
    letter-spacing:.06em;color:#04121a;background:linear-gradient(92deg,var(--cyan),var(--violet));
    box-shadow:0 8px 24px rgba(168,85,247,.3);transition:transform .15s,filter .15s;
  }
  button.primary:active{transform:scale(.985);filter:brightness(1.08)}
  button.primary[disabled]{opacity:.55;box-shadow:none}
  .bar{height:12px;border-radius:999px;background:#0a1120;border:1px solid var(--line);
       overflow:hidden;margin-top:10px}
  .bar > i{display:block;height:100%;width:0;border-radius:999px;
           background:linear-gradient(90deg,var(--cyan),var(--violet),var(--pink));
           background-size:200% 100%;animation:flow 2.2s linear infinite;
           transition:width .4s cubic-bezier(.2,.8,.2,1);box-shadow:0 0 14px rgba(34,230,255,.6)}
  @keyframes flow{0%{background-position:0 0}100%{background-position:200% 0}}
  .meta{display:flex;justify-content:space-between;font-size:11px;color:var(--dim);margin-top:6px}
  .meta b{color:var(--cyan);font-size:13px}
  pre.log{margin:10px 0 0;padding:10px;border-radius:12px;background:#05080f;
          border:1px solid rgba(34,230,255,.14);color:#9ef0ff;font-size:11px;line-height:1.5;
          max-height:190px;overflow:auto;white-space:pre-wrap;word-break:break-all}
  .dl{display:grid;gap:8px;margin-top:10px}
  a.dl-item{display:flex;justify-content:space-between;align-items:center;padding:12px 14px;
            border-radius:12px;border:1px solid rgba(34,230,255,.3);color:#cfe9ff;
            text-decoration:none;background:rgba(34,230,255,.06);font-size:14px}
  a.dl-item span{color:var(--dim);font-size:11px}
  img.pv{width:100%;border-radius:12px;border:1px solid var(--line);margin-top:10px;display:none}
  .pill{display:inline-block;font-size:10px;padding:2px 8px;border-radius:999px;
        border:1px solid rgba(34,230,255,.35);color:var(--cyan);margin-left:6px;vertical-align:2px}
  .err{color:#ffb4c8;font-size:12px;margin-top:8px;display:none}
  footer{color:#5a6d84;font-size:11px;text-align:center;margin-top:16px}
</style>
</head>
<body>
  <h1>MC-OSM-GENERATOR<span class="pill">iOS</span></h1>
  <div class="sub">现实世界 → Minecraft 存档 · 本地运行，不联网也能算</div>

  <div class="card">
    <h2>选择范围（bbox）</h2>
    <div class="grid">
      <div><label>south 南</label><input id="south" inputmode="decimal" value="47.3720"></div>
      <div><label>north 北</label><input id="north" inputmode="decimal" value="47.3800"></div>
      <div><label>west 西</label><input id="west" inputmode="decimal" value="8.5380"></div>
      <div><label>east 东</label><input id="east" inputmode="decimal" value="8.5480"></div>
    </div>
    <div class="grid" style="margin-top:8px">
      <div><label>地图边长（方块）</label><input id="size" inputmode="numeric" value="96"></div>
      <div><label>世界名</label><input id="name" value="OSMWorld"></div>
    </div>
  </div>

  <div class="card">
    <h2>选项</h2>
    <div class="row">
      <div><div class="lab">导出投影 .schem</div><div class="hint">WorldEdit / Litematica 可直接粘贴</div></div>
      <label class="switch"><input id="schem" type="checkbox"><i></i></label>
    </div>
    <div class="row">
      <div><div class="lab">打包 zip</div><div class="hint">方便分享 / 转基岩版</div></div>
      <label class="switch"><input id="zip" type="checkbox" checked><i></i></label>
    </div>
  </div>

  <button id="go" class="primary">开始生成</button>

  <div class="card" style="margin-top:12px">
    <h2>进度</h2>
    <div class="bar"><i id="fill"></i></div>
    <div class="meta"><span id="stage">待命</span><b id="pct">0%</b></div>
    <div class="err" id="err"></div>
    <pre class="log" id="log">等待开始…</pre>
    <div class="dl" id="dl"></div>
    <img class="pv" id="pv" alt="预览">
  </div>

  <footer>本地服务 · 关掉这页 Safari 后仍会继续算完</footer>

<script>
const $ = id => document.getElementById(id);
let timer = null;

function setBar(p, stage){
  $("fill").style.width = p + "%";
  $("pct").textContent = Math.round(p) + "%";
  if (stage) $("stage").textContent = stage;
}

async function poll(){
  try{
    const r = await fetch("/api/state", {cache:"no-store"});
    const s = await r.json();
    setBar(s.pct, (s.logs[s.logs.length-1] || "").slice(0, 42));
    $("log").textContent = s.logs.slice(-40).join("\\n") || "等待开始…";
    $("log").scrollTop = $("log").scrollHeight;
    if (s.error){ $("err").style.display="block"; $("err").textContent = s.error; }
    if (!s.running && s.result){
      $("go").disabled = false; $("go").textContent = "再生成一次";
      setBar(100, "完成");
      renderDownloads(s.result);
      clearInterval(timer); timer = null;
    } else if (!s.running){
      $("go").disabled = false;
    }
  }catch(e){}
}

function renderDownloads(res){
  const box = $("dl"); box.innerHTML = "";
  const items = [];
  if (res.zip) items.push(["下载存档 zip", res.zip, res.zip_size]);
  if (res.schematic) items.push(["下载投影 .schem", res.schematic, res.schem_size]);
  for (const [label, url, size] of items){
    const a = document.createElement("a");
    a.className = "dl-item"; a.href = url; a.setAttribute("download","");
    a.innerHTML = "<span style='color:#cfe9ff'>" + label + "</span><span>" + (size||"") + "</span>";
    box.appendChild(a);
  }
  if (res.preview){
    $("pv").src = res.preview + "&t=" + Date.now();
    $("pv").style.display = "block";
  }
  if (!items.length){ box.innerHTML = "<div class='hint'>本次没有可下载文件</div>"; }
}

$("go").addEventListener("click", async () => {
  const payload = {
    south: parseFloat($("south").value), west: parseFloat($("west").value),
    north: parseFloat($("north").value), east: parseFloat($("east").value),
    size: parseInt($("size").value, 10) || 96,
    name: $("name").value || "OSMWorld",
    schem: $("schem").checked, zip: $("zip").checked
  };
  if (!(payload.south < payload.north && payload.west < payload.east)){
    alert("bbox 需要 south < north 且 west < east"); return;
  }
  $("go").disabled = true; $("go").textContent = "生成中…";
  $("err").style.display="none"; $("dl").innerHTML=""; $("pv").style.display="none";
  setBar(0, "已提交，准备中");
  const r = await fetch("/api/generate", {method:"POST", headers:{"Content-Type":"application/json"},
                                          body: JSON.stringify(payload)});
  const j = await r.json();
  if (!j.ok){ $("err").style.display="block"; $("err").textContent = j.error || "启动失败";
              $("go").disabled=false; $("go").textContent="开始生成"; return; }
  if (timer) clearInterval(timer);
  timer = setInterval(poll, 700); poll();
});
poll();
</script>
</body>
</html>
"""


def job(payload):
    """后台线程：跑 core.generate_world，把状态写进 STATE。"""
    south = float(payload["south"])
    west = float(payload["west"])
    north = float(payload["north"])
    east = float(payload["east"])
    size = max(32, min(256, int(payload.get("size") or 96)))
    name = (str(payload.get("name") or "OSMWorld")).strip() or "OSMWorld"
    base = os.path.abspath(payload.get("out") or os.path.join(os.getcwd(), "mc_worlds"))
    os.makedirs(base, exist_ok=True)
    world_dir = os.path.join(base, name)

    def on_progress(msg):
        text = str(msg)
        with LOCK:
            STATE["logs"].append(text)
            if len(STATE["logs"]) > MAX_LOG:
                STATE["logs"] = STATE["logs"][-MAX_LOG:]
            STATE["pct"] = percent_from_line(text, STATE["pct"])

    with LOCK:
        STATE.update({"running": True, "pct": 0.0, "logs": [], "result": None,
                      "error": "", "files": {}, "started": time.time()})

    try:
        result = core.generate_world(
            bbox=(south, west, north, east),
            save_path=world_dir,
            status_callback=on_progress,
            map_size=size,
            schematic=bool(payload.get("schem")),
            workers=1,
            osm_file=str(payload.get("osm_json") or ""),
            use_osm=not bool(payload.get("osm_json")),
        )
    except Exception:
        with LOCK:
            STATE["running"] = False
            STATE["error"] = traceback.format_exc().splitlines()[-1][:300]
            STATE["logs"].append("[x] " + STATE["error"])
        return

    zip_path = ""
    if payload.get("zip"):
        try:
            info = core.export_zip(world_dir, os.path.join(base, name + ".zip"))
            zip_path = info["zip_path"] if isinstance(info, dict) else (info or "")
        except Exception:
            zip_path = ""

    schem_path = result.get("schematic") or ""
    if payload.get("schem") and not schem_path:
        try:
            info = core.export_to_schematic(world_dir,
                                            os.path.join(world_dir, "export.schem"))
            schem_path = info["path"]
        except Exception:
            schem_path = ""

    preview = result.get("preview") or ""
    files = {}
    if zip_path and os.path.exists(zip_path):
        files["zip"] = {"path": zip_path, "size": human_size(os.path.getsize(zip_path))}
    if schem_path and os.path.exists(schem_path):
        files["schem"] = {"path": schem_path,
                          "size": human_size(os.path.getsize(schem_path))}
    if preview and os.path.exists(preview):
        files["preview"] = {"path": preview, "size": ""}

    with LOCK:
        STATE["running"] = False
        STATE["pct"] = 100.0
        STATE["result"] = {
            "ok": bool(result.get("ok")),
            "problems": (result.get("verify") or {}).get("problems", 0),
            "buildings": result.get("buildings", 0),
            "trees": result.get("trees", 0),
            "elapsed": round(float(result.get("elapsed", 0)), 2),
            "world_dir": result.get("world_dir"),
            "zip": "/api/file?k=zip" if "zip" in files else "",
            "zip_size": files.get("zip", {}).get("size", ""),
            "schematic": "/api/file?k=schem" if "schem" in files else "",
            "schem_size": files.get("schem", {}).get("size", ""),
            "preview": "/api/file?k=preview" if "preview" in files else "",
        }
        STATE["files"] = files
        STATE["elapsed"] = round(time.time() - STATE["started"], 2)
        STATE["logs"].append("[+] 完成，用时 %.1fs" % STATE["elapsed"])


class Handler(BaseHTTPRequestHandler):
    server_version = "MCiOS/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            self._send(200, PAGE, "text/html; charset=utf-8")
            return
        if path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
            return
        if path == "/api/state":
            with LOCK:
                data = {
                    "running": STATE["running"],
                    "pct": round(STATE["pct"], 1),
                    "logs": STATE["logs"][-80:],
                    "result": STATE["result"],
                    "error": STATE["error"],
                    "elapsed": STATE["elapsed"],
                }
            self._send(200, json.dumps(data, ensure_ascii=False))
            return
        if path == "/api/file":
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            key = (qs.get("k") or [""])[0]
            with LOCK:
                info = STATE["files"].get(key)
            if not info or not os.path.exists(info["path"]):
                self._send(404, json.dumps({"ok": False, "error": "文件不存在"}))
                return
            fp = info["path"]
            if key == "preview":
                ctype = "image/png"
            elif key == "zip":
                ctype = "application/zip"
            else:
                ctype = "application/octet-stream"
            with open(fp, "rb") as f:
                blob = f.read()
            name = os.path.basename(fp)
            self._send(200, blob, ctype, {"Content-Disposition":
                                          "attachment; filename=\"%s\"" % name})
            return
        self._send(404, json.dumps({"ok": False, "error": "not found"}))

    def do_POST(self):
        path = self.path.split("?")[0]
        if path != "/api/generate":
            self._send(404, json.dumps({"ok": False, "error": "not found"}))
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except Exception:
            self._send(400, json.dumps({"ok": False, "error": "参数不是合法 JSON"}))
            return
        try:
            south = float(payload["south"])
            west = float(payload["west"])
            north = float(payload["north"])
            east = float(payload["east"])
        except Exception:
            self._send(400, json.dumps({"ok": False, "error": "bbox 四个数必填"}))
            return
        if not (south < north and west < east):
            self._send(400, json.dumps({"ok": False,
                                        "error": "要求 south < north 且 west < east"}))
            return
        with LOCK:
            if STATE["running"]:
                self._send(409, json.dumps({"ok": False, "error": "正在生成，请稍候"}))
                return
            STATE["running"] = True
        threading.Thread(target=job, args=(payload,), daemon=True).start()
        self._send(200, json.dumps({"ok": True}))


def main():
    ap = argparse.ArgumentParser(description="手机本地网页版生成器（纯标准库）")
    ap.add_argument("--host", default="127.0.0.1", help="监听地址，默认仅本机")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print("[i] MC-OSM 手机版已启动")
    print("[i] Safari 打开： http://%s:%d" % (args.host, args.port))
    print("[i] 存档目录：%s" % os.path.abspath("mc_worlds"))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[i] 已停止")


if __name__ == "__main__":
    main()
