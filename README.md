<div align="center">

# MC-OSM-Generator

### 把现实世界，编译成 Minecraft 世界。

输入一个经纬度矩形框，输出一个**原版 Java 版 Minecraft 可以直接打开**的存档。

OSM 提供路网、建筑、水系与城市设施，DEM 提供真实地形；纯 Python 直写 NBT / `.mca`，不需要 WorldEdit、服务端插件，也不需要先打开游戏。

[![Version](https://img.shields.io/badge/version-v2.1.5-22e6ff?style=flat-square)](CHANGELOG.md)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Minecraft](https://img.shields.io/badge/Minecraft-Java%201.20.4-62B47A?style=flat-square)](https://www.minecraft.net/)
[![Windows](https://img.shields.io/badge/Windows-ZIP-0078D4?style=flat-square&logo=windows&logoColor=white)](https://github.com/cyrus8765/MC-OSM-Generator/releases/latest)
[![License](https://img.shields.io/badge/license-MIT-black?style=flat-square)](LICENSE)

[**项目主页**](https://cyrus8765.github.io/MC-OSM-Generator/) ·
[**Windows 一键下载**](https://github.com/cyrus8765/MC-OSM-Generator/releases/download/v2.1.5/MC-OSM-Generator-v2.1.5-windows.zip) ·
[**在线演示**](https://qo28wqgxb43y.streamlit.app) ·
[**Data Console**](demo/app.html) ·
[**插件仓库**](https://github.com/cyrus8765/MC-OSM-Plugins) ·
[**更新日志**](CHANGELOG.md)

> [!TIP]
> **在线演示打不开？**
> - 首次访问显示 “This will take just a sec! Your app is waking up!”：实例在冷启动，等 20–60 秒，不要连续刷新。
> - 出现 “Huh. This isn’t supposed to happen.” / `Received no response from server` / `Code: 1ST`：这是 Streamlit 前端与实例的 WebSocket 断开，不是地图生成报错。先刷新一次；仍失败请在系统浏览器（Safari / Chrome）打开，不要用聊天软件内置浏览器；最后在右下角 “Manage app” → “Reboot” 重启实例。
> - 公开演示是单实例，多个访客的生成任务会串行排队；生成过程中不要锁屏或把页面切到后台，完成后临时 Region 缓存会自动清理。
> - 演示实例默认限制 `map_size=128`、选区约 `400 km²`，并支持 `DEMO_PASSWORD` 访问口令；需要 1024 / 2048 格请用桌面版、CLI 或 Docker，不要拿公共实例跑大图。

<img src="docs/ui-streamlit.png" width="920" alt="MC-OSM-Generator Streamlit 界面">

</div>

---

## 30 秒理解

1. 在地图上框选一块真实地点，或者直接输入 `south,west,north,east`。
2. 程序拉取 OpenStreetMap 矢量与 DEM 高程，栅格化成体素。
3. 直接写出 `level.dat` 与 `region/*.mca`。
4. 把世界文件夹放进 `.minecraft/saves/`，启动游戏即可进入。

生成的是**原版存档**，不是截图、不是 3D 预览，也不是 WorldEdit 蓝图。默认不要求安装任何模组；可选的 Create 工厂会写入 `create:*` 方块，需要对应模组才能正常显示。

## 为什么不一样

- **真实世界，不是随机城市。** 每条路、每栋楼、每段河岸都来自 OSM 数据；生成结果可以回到地图上核对。
- **原版存档，不是套壳编辑器。** NBT 标签、调色板位压缩、section 索引、区块坐标全部由 `core.py` 手写，产物直接进游戏。
- **可以扩建，不是一次性覆盖。** `incremental=True` 保留旧非空气方块与容器；`fit_existing` 平滑新老地形接缝；覆盖前自动备份最近 5 份 `.mca`。
- **从桌面到服务器，一条链路。** Windows 单包双入口（GUI / CLI）、GUI 批量队列、CLI、FastAPI、Streamlit、Docker 无头模式共用同一个内核。

---

## 一分钟开始

### Windows：下载即用

#### 一键下载

- **浏览器**：打开 [Releases · latest](https://github.com/cyrus8765/MC-OSM-Generator/releases/latest)，点 `MC-OSM-Generator-v2.1.5-windows.zip`。
- **Windows CLI**：在下载目录执行 `MC-OSM-CLI.exe --download-latest .`，自动抓取最新 Windows 包并校验 SHA-256。
- **源码 / macOS / Linux**：`python cli.py --download-latest .`。
- **生成结果**：Streamlit 结果区点「⬇️ 一键下载完整包」，桌面端预览区点「⬇ 一键打包」；包内含 world 文件夹、`preview.png`、可选 `.schem` 与 `安装说明.txt`。

从 [v2.1.5 Release](https://github.com/cyrus8765/MC-OSM-Generator/releases/latest) 下载：

```text
MC-OSM-Generator-v2.1.5-windows.zip
```

Release 的 Windows 包只有一个：`MC-OSM-Generator-v2.1.5-windows.zip`（另有 `SHA256SUMS.txt` 校验文件，不是第二个 EXE 包）。**不是两个独立 EXE 下载**；解压这个 zip 后得到两个独立单文件：

| 文件 | 用途 |
| --- | --- |
| `MC-OSM-Generator.exe` | 图形界面，内置主题资源、官方插件与插件索引 |
| `MC-OSM-CLI.exe` | 命令行，参数与 `python cli.py` 一致 |

不需要安装 Python。首次启动会在 EXE 同级目录释放 `plugins/`、`plugins.json` 与 `plugins/config.json`，断网也能看到官方插件。

> 当前构建未做代码签名，Windows 首次运行可能提示“未知发布者”。确认文件来自本仓库 Release 后，选择“更多信息 → 仍要运行”。

#### 校验下载包

Release 同时提供 `SHA256SUMS.txt`。Windows 自带 `certutil`，在下载目录执行：

```bat
certutil -hashfile MC-OSM-Generator-v2.1.5-windows.zip SHA256
```

把输出的 64 位哈希与 `SHA256SUMS.txt` 中的值逐字比对；macOS / Linux 用：

```bash
shasum -a 256 MC-OSM-Generator-v2.1.5-windows.zip
```

当前 zip 的 SHA-256：`d315cd41c142d5bf44492fc7d87ead3b761d5342aa02f3fcb8f692a73e679377`。

#### 历史版本

- **v2.1.0**：已补 tag `v2.1.0`（commit `6fa7aea`）与 GitHub Release，提供源码归档；当时没有发布 Windows 二进制。
- **v2.1.1 / v2.1.2**：未单独发布，仓库历史中没有对应提交或版本号；v2.1.0 之后直接进入 v2.1.3。旧链接若指向这两个版本，请改用 v2.1.0 或 v2.1.3。
- **v2.1.5**：当前 Windows zip、`SHA256SUMS.txt`、告示牌翻译与一键下载；v2.1.4 / v2.1.3 仍可在 Releases 历史中下载。

### 源码运行

```bash
git clone https://github.com/cyrus8765/MC-OSM-Generator.git
cd MC-OSM-Generator

python -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate

pip install -r requirements.txt
python gui.py
```

`rasterio` 只在读取 GeoTIFF 时需要；`customtkinter` 只在桌面端需要。缺少可选依赖时，程序会回退到灰度图或程序地形。

### Docker 无头生成

```bash
docker build -t mc-osm-generator .
docker run --rm -v "$PWD/output:/data" \
  -e BBOX="39.90,116.39,39.92,116.42" \
  -e WORLD_NAME="BeijingCity" \
  -e MAP_SIZE=2048 \
  -e WORKERS=4 \
  mc-osm-generator
```

输出在 `/data/<WORLD_NAME>`，日志直接走 stdout。适合面板服、NAS 定时任务与无桌面环境。

---

## 能生成什么

| 层面 | 读取的数据 / 规则 | 生成结果 |
| --- | --- | --- |
| **地形** | DEM / 灰度高度图 / 程序地形兜底 | 真实海拔映射到 Y 轴，边缘 taper，`fit_existing` 平滑接缝 |
| **路网** | `highway`、`lanes`、`oneway`、`sidewalk` | 车道宽度、双黄线、斑马线、路口接顺、人行道、路灯、行道树 |
| **建筑** | `building`、`amenity`、`shop`、`historic`、`building:levels` | 住宅坡屋顶、写字楼平顶、教堂尖顶、厂房；楼板、楼梯、门窗、底商玻璃、阳台、店招 |
| **水系与桥** | `waterway`、`natural=water`、道路交叉 | 河道、湖泊、瀑布；拱桥、引桥、桥墩、护栏、通航孔 |
| **地铁** | `railway=subway` | Y=-30 隧道、铁轨、9×9 站台、站名告示牌 |
| **生态与土地** | `landuse`、`natural`、纬度、海拔 | 农田小麦、密林、住宅灌木、雪原/温带/热带树种切换 |
| **城市家具** | POI、公交站、ATM、便利店、长椅 | 小卖部、站牌、路灯、长椅、箱子与告示牌 |
| **模组联动** | `man_made=works` | 可选 Create 静态工厂（`create:shaft` / `cogwheel` / `press` 等），需要 Create 模组 |
| **数据包** | 结构 NBT + worldgen 定义 | `datapacks/mc_osm_city/`，支持 `/locate structure mc_osm:city` |

> 没有 OSM 数据时，可以使用本地 `.osm` / `.pbf` / `.json`，或者关闭 OSM 只生成地形。没有 DEM 时，使用灰度图或确定性程序地形。

## 输出物

| 产物 | 说明 |
| --- | --- |
| `level.dat` + `region/*.mca` | 可直接放进 `.minecraft/saves/` 的原版存档 |
| `.zip` | 整个世界文件夹的压缩包，便于分发 |
| `.schem` | Sponge Schematic v2，可给 WorldEdit / Litematica |
| `.nbt` | 1.13+ structure 格式，可导入结构方块 |
| `.obj` + `.mtl` | 手写文本 3D 模型，可进 Blender |
| `datapacks/mc_osm_city/` | 原版 DataPack，含结构定义与 `/locate` 支持 |
| `preview.png` | 俯视高度预览图 |
| `.backup/` | 覆盖 `.mca` 前的自动备份，默认保留 5 份 |

---

## 多端入口

| 入口 | 启动方式 | 适合 |
| --- | --- | --- |
| **Windows 单包** | 下载 Release 的 `MC-OSM-Generator-v2.1.5-windows.zip`，解压后双击 `MC-OSM-Generator.exe`；命令行用同目录的 `MC-OSM-CLI.exe` | Windows 10/11 最终用户，免 Python |
| **Data Console** | 浏览器直接打开 `demo/app.html` | 选地块、核对面积/区块/MC 边界、导出 Blocks JSON 或 CLI 指令 |
| **Streamlit** | `streamlit run app.py` | 地图框选、实时日志、zip / `.schem` / 预览图下载 |
| **Desktop** | `python gui.py` 或双击启动器 | 批量队列、插件市场、SFTP、时光机、增量生成 |
| **CLI** | `python cli.py --bbox ...` | 脚本化、离线 OSM、服务器与 CI |
| **FastAPI** | `uvicorn server:app --port 8000` | 自定义前端、WebSocket 进度推送 |
| **Docker** | `docker run ... mc-osm-generator` | 无头服务器、定时任务、NAS |

所有入口共用 `core.py`，参数语义与产物一致。Windows 单包只是把 Desktop 与 CLI 打包成免安装形式，不是另一套内核。

### 公共网页入口

- **项目主页（静态）**：[cyrus8765.github.io/MC-OSM-Generator](https://cyrus8765.github.io/MC-OSM-Generator/)，由 `main` 分支的 `/docs` 目录发布，只负责介绍、截图与下载，不运行生成器。
- **在线演示（Streamlit）**：[qo28wqgxb43y.streamlit.app](https://qo28wqgxb43y.streamlit.app)，用于地图框选和 `map_size ≤ 128` 的轻量试玩；受公共实例资源限制，不承诺大图或长时间任务。
- **本地 FastAPI UI**：运行 `uvicorn server:app --port 8000` 后访问 `http://127.0.0.1:8000`。仓库根目录的 `index.html` 需要 `ws://.../ws/generate`，**不能**直接交给 GitHub Pages 静态托管。

## 界面

Windows 桌面端（`MC-OSM-Generator.exe`，与仓库 `gui.py` 同一份代码；下列三张为源码版在 Xvfb 实跑截取——Linux 的 Tk 不渲染彩色 emoji，截图里的按钮图标因此省略）：

生成完成 · 2D 高度预览、队列与一键打包 / 卫星对比入口：

![桌面端生成完成](docs/gui-desktop-preview.webp)

启动初始界面：

![桌面端初始界面](docs/gui-desktop-home.webp)

卫星对比窗（左：生成图；右：Esri 真实卫星底图；拖动中间青线对比）：

![卫星对比窗](docs/gui-satellite-compare.webp)

Streamlit 网页版：

![Streamlit UI](docs/ui-streamlit.png)

Data Console（iPhone 尺寸，地图框选 + Inspector + 导出）：

![Data Console](docs/ui-inspector.png)

插件市场（v2.1.0 基础布局示意；v2.1.3 在已安装卡片上增加了 `⚙️ 设置`）：

![插件市场界面示意图](docs/ui-plugin-market.png)

---

## 工作方式

```text
bbox / 本地 OSM / DEM
          │
          ▼
  Geo 归一化：WGS84 → Web Mercator，裁剪、去重、校验
          │
          ▼
  栅格化：道路 / 水系 / 建筑 / 土地利用 / 铁路
          │
          ▼
  体素装配：地表 + 结构 + 桥梁 + 地铁 + 植被 + 家具
          │
          ▼
  NBT / MCA 写入：调色板位压缩 + section 索引 + 区域合并
          │
          ▼
  saves/<World>/region/*.mca · datapack · preview · 其他导出
```

### 代码地图

| 文件 | 职责 |
| --- | --- |
| `core.py` | 8,400+ 行内核：投影、栅格化、建筑/道路/水系/桥/地铁/植被、NBT/MCA 写入、增量合并、流式 Region、DataPack、Create 工厂、插件生命周期、自检与导出 |
| `gui.py` | CustomTkinter 桌面端：批量队列、插件市场、参数弹窗、日志过滤、全局异常、SFTP、时光机、智能路径 |
| `cli.py` | 标准库 argparse 命令行入口 |
| `app.py` | Streamlit 前端：地图框选、参数面板、进度、下载 |
| `demo/app.html` | 单文件 Data Console：Leaflet、Inspector、比例尺、Blocks JSON、CLI 指令 |
| `server.py` / `index.html` | FastAPI + WebSocket 前后端分离入口 |
| `headless_server.py` / `Dockerfile` | 无头容器入口：`BBOX` 环境变量 + `/data` 卷 |
| `plugins/` | 官方插件、参数 schema、第三方模板与开发文档 |

---

## 核心实现

### 纯 Python 写 NBT / MCA

`core.py` 自己实现 NBT 读写、1.16+ `block_states` 调色板、位压缩、动态 section 索引、负 Y、`level.dat`、区域文件坐标与时间戳。生成后按列回读 `.mca`，与内存期望逐格比对，避免“游戏能开，但内容悄悄错了”。

细节与四个底层 Bug 的复盘见 [docs/ENGINEERING.md](docs/ENGINEERING.md)。

### 真实地形与接缝

DEM 先做双线性采样，再映射到 Y 轴；边缘 taper 收敛，避免“地形墙”。开启 `fit_existing` 后，新区域向旧地形做线性插值，再做邻格坡度限制，扩建时不会出现垂直悬崖；旧区块内部和玩家基地不被改写。

### 程序化城市

建筑不是随机盒子。生成器读取 `building` / `amenity` / `shop` / `historic` 与 `building:levels`，按类别选择屋顶、楼层、楼梯、门窗、底商玻璃、阳台和店招；道路与水系相交时生成拱桥、引桥、桥墩与护栏；`railway=subway` 在 Y=-30 生成隧道、轨道与站台。

### 流式大图

`map_size >= 384` 自动切换到 `ChunkSpool` + Region 临时缓存：每个 32×32 区块的 NBT 先落盘，Region 完成后合并成 `r.x.z.mca`，立即释放 `extras` / `ground` 分片。RSS 超过阈值时输出降载日志并 `gc.collect()`。`incremental=True` 在 Region 合并时读取旧 `.mca`，保留旧非空气方块与容器。

### 插件系统

`PluginManager` 用 `importlib` 动态加载 `plugins/*.py`，支持 `before_terrain` / `after_terrain` / `after_buildings` / `before_write` / `after_write` 五个阶段；插件通过 `PLUGIN_CONFIG` 声明参数，桌面端自动生成 `⚙️ 设置` 表单，生成时以 `plugin_settings` 注入。

单个插件抛异常只会写红色日志，不会中断主生成流程。但这是**异常隔离，不是安全沙箱**：插件在进程内运行，只安装可信来源的 `.py`。

## 插件市场

- 桌面端内置独立“插件市场”Tab：搜索、全部/已安装/未安装筛选、卡片式开关。
- `🔄 刷新索引` 优先请求云端 `plugins.json`；断网时静默回退本地缓存或 EXE 内置索引。
- 已声明参数的插件显示 `⚙️ 设置`，保存后写入 `plugins/config.json`，下一次生成立即生效。
- 官方示例：星空测绘师、街道跑酷、楼顶大逃杀；第三方模板见 `plugins/plugin_template.py`。

插件开发、生命周期、参数 schema 与 API 上下文见 [plugins/README.md](plugins/README.md)。

---

## 性能与边界

- 默认建议 `map_size=128`；384 以上自动流式落盘，大于 512 强制多 Region。2048 格是 2048×2048 方块，即 128×128 = 16,384 个 16×16 区块、16 个 512×512 Region；实际内存取决于插件、导出格式与磁盘速度。
- 流式模式的目标是把峰值内存压在约 2GB 阈值附近，而不是承诺所有 2048 城市都在 2GB 内完成；它是内存策略，不是加速开关。
- `.obj` 会按可见面生成顶点/面，2048 全城导出请预留磁盘与时间；大图优先 `.mca` + `.zip`。
- `incremental=True` 会跳过逐格自检：旧存档里的玩家方块本来就不在本次预期中。
- Data Console 的 Blocks JSON 有硬上限：300,000 个方块 / 80,000 个地形柱，超出会截断并提示。
- 默认目标为 Java Edition 1.20.4；区块格式面向 1.16+。Create 工厂写入 `create:*` 方块，需要 Create 模组才能正常显示。
- Windows 包内的 EXE 未签名，可能出现 SmartScreen 提示；Release 提供 `SHA256SUMS.txt`，用 `certutil -hashfile <zip> SHA256` 核对后再运行。

---

## CLI 与 Python API

```bash
python cli.py \
  --bbox 47.3720,8.5380,47.3800,8.5480 \
  --size 128 \
  --name OSMWorld \
  --out ./OSMWorld \
  --schem \
  --zip
```

离线数据：

```bash
python cli.py --bbox 47.3720,8.5380,47.3800,8.5480 \
  --osm-json ./osm_zurich.json --size 96
```

告示牌翻译（只改建筑名 / 地铁站名，默认关闭）：

```bash
# 优先读 OSM 的 name:zh 标签，缺标签时自动选离线/本地/在线翻译器
python cli.py --bbox 47.3720,8.5380,47.3800,8.5480 --size 128 \
  --translate auto --translate-to zh

# 指定 Argos 离线模型（需先安装语言包）
python cli.py --bbox 47.3720,8.5380,47.3800,8.5480 --translate argos

# 指定 Ollama 本地模型
python cli.py --bbox 47.3720,8.5380,47.3800,8.5480 \
  --translate ollama --translate-model qwen2.5:7b

# 指定 OpenAI 兼容服务（vLLM / LM Studio / 腾讯混元 Hy-MT3 等）
python cli.py --bbox 47.3720,8.5380,47.3800,8.5480 \
  --translate openai --translate-model hunyuan-mt3 \
  --translate-endpoint http://127.0.0.1:8000/v1
```

翻译器顺序：`argos`（离线）→ `ollama`（本地）→ `translators`（在线聚合）。任何一条失败都保留 OSM 原文，连续失败 3 次停止本轮；翻译结果缓存在 `~/.mc_osm_generator/translation_cache.json`。Streamlit 与桌面端在参数面板勾选「翻译告示牌名称」即可，公开演示默认关闭。

Python API：

```python
import core

result = core.generate_world(
    bbox=(47.3720, 8.5380, 47.3800, 8.5480),  # south, west, north, east
    save_path="~/saves/OSMWorld",
    status_callback=print,
    map_size=128,
    use_osm=True,
    tree_on=True,
    bridge_on=True,
    metro_on=True,
    streaming=True,
    datapack_on=True,
    create_on=False,          # 需要 Create 模组时才开启
    workers=4,
    translate_on=True,        # 只翻译告示牌名称
    translate_provider="auto",
    translate_target="zh",
)

print(result["world_dir"])
print(result.get("translation"))   # provider / translated / tag_hits / failed

core.export_to_sponge_schem(result["world_dir"], "./OSMWorld.schem")
core.export_to_structure_nbt(result["world_dir"], "./OSMWorld.nbt")
core.export_to_obj(result["world_dir"], "./OSMWorld.obj")

# 一键下载包：存档 + preview.png + 可选 .schem + 安装说明
core.export_bundle(result["world_dir"], "./OSMWorld-bundle.zip",
                   preview_path=result.get("preview"),
                   schematic_path="./OSMWorld.schem")
```

---

## 开发与验证

```bash
python -m compileall -q core.py gui.py cli.py plugins
python cli.py --version
python cli.py --bbox 47.3720,8.5380,47.3800,8.5480 \
  --size 64 --osm-json osm_zurich.json --no-stream --no-verify --quiet
```

Windows 构建只有一个入口：GitHub Actions `build-windows`（Python 3.11 + `windows-latest`），一次构建 GUI / CLI 两个单文件、打包为 zip 并上传 Artifact。旧的 `build-exe.yml` 已移除；保留的 workflow 只在手动触发，或 `main` 上 `core.py` / `gui.py` / `cli.py` / `plugins/**` / `plugins.json` / `assets/**` / `demo/**` / `*.spec` / `requirements.txt` / workflow 自身变化时运行，纯文档提交不会再消耗 Windows 构建。发布流程见 [.github/workflows/build-windows.yml](.github/workflows/build-windows.yml)。

源码兼容性不只写在 badge 上：已用 **Python 3.10.12** 跑过 64 格离线冒烟（`osm_zurich.json`，`level.dat` + `region/r.0.0.mca` + `preview.png` 正常产出）。构建固定 3.11 是为了 Windows PyInstaller 产物稳定；源码用户按 `requirements.txt` 用 3.10+ 即可。

---

## 常见问题

**需要正版 Minecraft 吗？**  
生成器只写存档文件，不启动游戏。用对应版本的 Java Edition 打开即可。

**需要安装 WorldEdit、服务端插件或模组吗？**  
默认不需要。`.schem` 是可选导出，方便 WorldEdit / Litematica；DataPack 是原版功能；Create 工厂是可选功能，需要 Create 模组。

**会覆盖玩家基地吗？**  
默认 `incremental=True` 保留旧非空气方块、容器与方块实体；覆盖 `.mca` 前会备份最近 5 份。危险覆盖需要显式打开 `incremental_overwrite`。

**为什么 2048 格生成很慢？**  
先把单位对齐：`map_size` / `--size` / GUI 的“地图尺寸”都是**方块边长**，不是区块数。2048 格 = 2048×2048 方块 = 128×128 = **16,384 个 16×16 区块**，合并成 **16 个 512×512 Region**，约 419 万个地表柱；慢是正常的。

几个容易写反的点：

- **流式不是加速开关。** 2048 会因 `map_size > 512` 强制流式，传 `--no-stream` 也不会关闭；它的作用是用磁盘换内存，SSD 上更稳，HDD 上可能更慢。要加速应先把临时目录放到 SSD，而不是把“开流式”当成提速手段。
- **`workers` 不是越大越快。** 它应以物理核心数为上限，通常留 1 核给主进程：4 核用 3，8 核用 7，默认 1 是保守值；超过核心数只会增加 IPC 和内存。流式 + 高 `workers` 还会抬高峰值内存，与 2GB 目标冲突。
- **真正有效的加速**：缩小 bbox / `map_size`，用本地 `.pbf` / `.osm` 避开 Overpass，CLI 草稿阶段用 `--no-verify`，避免同时导出 `.obj` / `.schem`，并把流式临时目录（API 的 `stream_cache_dir`）放到 SSD。
- 记住数量级：2048 是 **16 个 Region**，不是 16,384 个 Region；16,384 是 chunk 数。

**插件安全吗？**  
插件在进程内运行，只有异常隔离，没有 OS 级沙箱。只安装可信来源的 `.py`；市场下载会做语法编译检查与可选 SHA-256 校验。

**Windows 提示未知发布者怎么办？**  
当前 EXE 未做代码签名。确认来自本仓库 Release，核对 SHA-256 后选择“更多信息 → 仍要运行”。

---

## English

**MC-OSM-Generator** compiles a real-world WGS84 bounding box into a playable Minecraft Java Edition world. OpenStreetMap supplies roads, buildings, water and railways; DEM supplies elevation. The pure-Python core writes NBT/`.mca` directly — no WorldEdit, no server plugin, no running game required.

| Entry | How to start | Best for |
| --- | --- | --- |
| Windows bundle | Download the Release zip, unzip, run `MC-OSM-Generator.exe` or `MC-OSM-CLI.exe` | End users without Python |
| Data Console | Open `demo/app.html` | Choosing a bbox, checking area/chunks, exporting Blocks JSON |
| Streamlit | `streamlit run app.py` | Quick visual demo with live logs |
| Desktop | `python gui.py` | Batch queue, plugin market, SFTP, backups |
| CLI | `python cli.py --bbox ...` | Automation, offline OSM, CI |
| Docker | `docker run ...` | Headless servers and scheduled jobs |

```bash
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
python gui.py
```

Outputs: `level.dat` + `region/*.mca`, `.zip`, `.schem`, `.nbt`, `.obj/.mtl`, DataPack, `preview.png`. Default target: Java Edition 1.20.4. Optional Create factory blocks require the Create mod.

See [CHANGELOG.md](CHANGELOG.md) for release history and [docs/ENGINEERING.md](docs/ENGINEERING.md) for implementation notes.

---

## 许可与数据署名

代码以 **MIT** 许可发布。

OSM 数据遵循 [Open Database License (ODbL)](https://www.openstreetmap.org/copyright)。生成、分发或公开截图时请保留：

> © OpenStreetMap contributors

高程数据来自 Open-Meteo；底图来自 OpenStreetMap / Esri / 高德，具体版权遵循各服务条款。

---

<div align="center">

**把现实世界搬进方块里。**

[Report Bug](https://github.com/cyrus8765/MC-OSM-Generator/issues) ·
[Request Feature](https://github.com/cyrus8765/MC-OSM-Generator/issues) ·
[Star the repo](https://github.com/cyrus8765/MC-OSM-Generator)

</div>
