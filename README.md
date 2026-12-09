<div align="center">

# MC-OSM-Generator

**把地球上的任意一块地方，编译成一个能直接进入的 Minecraft 世界。**

*Real-world OpenStreetMap + DEM → vanilla Minecraft Java world. No WorldEdit. No server plugins. One Python core.*

[![Version](https://img.shields.io/badge/version-v2.1.3-22e6ff?style=flat-square)](#)
[![Status](https://img.shields.io/badge/status-active-2ee6c5?style=flat-square)](#)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Minecraft](https://img.shields.io/badge/Minecraft-Java%201.20.4-62B47A?style=flat-square)](https://www.minecraft.net/)
[![Three.js](https://img.shields.io/badge/Three.js-3D%20studio-000000?style=flat-square&logo=three.js&logoColor=white)](https://threejs.org/)
[![Streamlit](https://img.shields.io/badge/Streamlit-web%20UI-FF4B4B?style=flat-square&logo=streamlit&logoColor=white)](https://streamlit.io/)
[![License](https://img.shields.io/badge/license-MIT-black?style=flat-square)](LICENSE)

[**Windows EXE**](https://github.com/cyrus8765/MC-OSM-Generator/releases/latest) ·
[**Live Demo**](https://mc-osm-generator-gtkow3q74wqo28wqgxb43y.streamlit.app) ·
[**Data Console**](demo/app.html) ·
[**GitHub**](https://github.com/cyrus8765/MC-OSM-Generator)

</div>

---

## 一句话

输入一个经纬度矩形框，输出一个**原版 Java 版 Minecraft 可以直接打开**的存档。

路网、河流、桥梁、建筑、地铁、树木、生物群系，全部按真实 OSM 数据与真实高程生成；不依赖 WorldEdit，不依赖服务端插件，不依赖任何游戏内模组。

> **English at a Glance** — MC-OSM-Generator turns any WGS84 bounding box into a playable Java Edition world. It fetches OSM vectors and DEM elevation, rasterizes them into a voxel grid, and writes NBT/`.mca` regions directly from pure Python. Six entry points: a Windows GUI/CLI executable bundle, a zero-build web inspector, a Streamlit app, a CustomTkinter desktop client with a batch queue, a CLI, and a FastAPI service.

---

## 为什么值得 Star

- **不是"随机生成一座城"**：每一条路、每一栋楼、每一段河岸都能在 OSM 里找到来源；生成结果可复核、可拼接、可重复。
- **不是"套壳 WorldEdit"**：NBT 标签、调色板位压缩、section 索引、区块编码全部手写，8,000+ 行纯 Python 内核。
- **不是"只能跑一次的实验"**：桌面端有 FIFO 批量队列、配置持久化、崩溃日志、窗口关闭保护、增量合并、GeoJSON 离线导入与多进程编码；Web 端有数据精算、比例尺换算、扁平 Blocks JSON 与一键 CLI 指令。

---

## 多端入口

| 入口 | 启动方式 | 界面 | 核心优势 | 适合 |
| --- | --- | --- | --- | --- |
| **Windows EXE**<br>`MC-OSM-Generator.exe` | 从 [v2.1.3 Release](https://github.com/cyrus8765/MC-OSM-Generator/releases/latest) 下载 zip，解压后双击；命令行用 `MC-OSM-CLI.exe` | CustomTkinter 原生窗口 | **免 Python 环境**；GUI + CLI 两个独立 EXE；内置 `plugins/config.json`、`plugins.json` 与 `customtkinter/assets`；断网也能加载官方插件 | Windows 10/11 最终用户 |
| **Data Console**<br>`demo/app.html` | 浏览器直接打开，零构建 | Leaflet 深色地图 + 底部浮层 | 框选即算面积 / 区块 / MC 边界；导出扁平 Blocks JSON；生成 CLI 指令；iPhone Safari 单手可用 | 选地块、核对数据、把任务交给后端 |
| **Streamlit**<br>`app.py` | `streamlit run app.py` | 赛博朋克深色网页 | 地图框选、一键生成、实时日志、zip / `.schem` / `preview.png` 下载 | 演示、局域网协作、快速出图 |
| **Desktop**<br>`gui.py` | `python gui.py` 或双击启动器 | CustomTkinter 原生窗口 | **批量生成队列**、`[任务 i/N]` 进度、配置自动保存、线程安全日志、`crash_log.txt`、生成中关窗拦截、**三格式异步导出** | Windows / macOS 日常生产 |
| **CLI**<br>`cli.py` | `python cli.py --bbox ...` | 无界面 | 可脚本化、可离线 OSM JSON、可指定 workers、适合服务器与 CI | 自动化、批量任务、二次开发 |
| **FastAPI**<br>`server.py` | `uvicorn server:app --port 8000` | 静态页 + WebSocket | 不依赖 Streamlit 运行时，进度实时推送，易部署 | 自定义前端、多人共用 |

所有入口共用同一个内核 `core.py`，参数语义与产物一致：存档目录、`.zip`、`.schem`、`.nbt`、`.obj/.mtl`、`preview.png`。

### v1.7 · ATLAS：四项生产级增强

- **PBF 离线导入**：`core.py` 自带纯 Python OSM PBF 解析，支持 `.pbf` / `.osm.pbf`，不再依赖 osmium / pyrosm；本地文件优先，网络只作为回退。
- **安全增量**：`incremental=True` 默认保留所有旧非空气方块，只填补旧空气格，玩家基地不会被新生成覆盖；危险覆盖需显式打开 `incremental_overwrite=True`。
- **SFTP 一键部署**：桌面端网络页签填服务器、端口、账号/密钥和远程 `world` 目录，生成后自动压缩 `region/`、断点续传并上传；不执行远端解压、重启或接管命令。底部状态栏显示 MB/s 与 ETA。
- **存档时光机**：覆盖 `.mca` 前自动备份到 `<world>/.backup/`，默认保留最近 5 份；右侧「时光机」页签可选中备份并一键回滚。
- **夜间灯光**：高层建筑窗内侧放红石灯/海晶灯，住宅门口挂灯笼、花园插火把，步行街两侧立末地烛路灯；全部为静态光源，不接红石 dust，避免错误更新。
- **真实群系**：按 bbox 纬度 + DEM 海拔映射雪原 / 热带 / 温带；高海拔雪块与浮冰、热带沙与红沙、温带橡树/白桦混合，树木同步切换云杉/丛林形态。
- **全格式导出**：桌面端高级设置可勾选 `.schem` / `.nbt` / `.obj+.mtl`，生成成功后在工作线程异步导出到存档同级目录，日志实时显示方块数、顶点数与面数，不污染 `world/` 内部。
- **仿高德搜索**：`demo/app.html` 增加暗色联想下拉、500ms 防抖、分类图标、距离/地址、`flyTo` 平滑飞行和 200m 选择框。

### v1.8 · 流式大图 / Create 工厂 / DataPack

- **流式落盘防 OOM**：`map_size >= 384` 自动启用 `ChunkSpool` + 单 Region 流式写盘；每个 32×32 区块 Region 的 NBT 先写入 `tempfile.mkdtemp()` 临时缓存，全部 Region 完成后逐个合并成 `r.x.z.mca`，随后立即 `purge_region()` 释放 extras/ground 分片；RSS 超过默认 2048 MB 会 `gc.collect()` 并打印降载日志。
- **多进程 chunksize=16**：`build_chunks()` 改用 `ProcessPoolExecutor.map(..., chunksize=16)`，减少主/子进程 pickle 与管道通信开销。
- **Docker 无头模式**：`Dockerfile` + `headless_server.py`，只需 `-e BBOX="south,west,north,east"`、`-e MAP_SIZE=2048` 和 `-v output:/data`，容器后台静默生成，不启动 GUI。
- **车道级路网**：解析 OSM `lanes` / `oneway` / `sidewalk`；双车道及以上铺两条黄色实线，真实路口生成斑马线，主干道两侧强制生成高 1 格的平滑石人行道。
- **立面精准映射**：`building:levels` 缺失时按多边形面积推算；高层每两层生成倒放楼梯阳台，临街底商生成落地玻璃。
- **土地分类覆盖**：`landuse=farmland` 种成熟小麦，`landuse=forest` 额外密植树，`landuse=residential` 空地生成草方块与矮灌木。
- **FIT_EXISTING 接缝**：旧边界向新区域做线性插值，再做邻格坡度限制，避免垂直地形墙；旧区块内部和玩家基地不被改写。
- **Create 静态工厂**：识别 `man_made=works`，厂房内部生成 `create:shaft` / `create:cogwheel` / `create:large_cogwheel` / `create:mechanical_press` / `create:depot` 静态产线。
- **标准 DataPack**：额外生成 `datapacks/mc_osm_city/`，包含 `pack.mcmeta`、结构 NBT、`worldgen/structure`、`template_pool`、`structure_set`；支持 `/locate structure mc_osm:city` 和 `/place structure mc_osm:city ~ ~ ~`。大图流式模式默认只写 worldgen 元数据、跳过全城结构 NBT，避免破坏 OOM 目标；需要完整结构请对小块单独导出。
- **纯 SFTP**：只压缩 `region/` 并通过 SFTP 上传 zip；不再执行远端 `unzip`、重启或任何接管命令。
- **时光机**：多 region 时按每个 `r.x.z.mca` 分别保留最近 5 份备份，GUI 一键回滚。

### v1.9 · PLUGIN MARKET：插件热加载与插件市场

- **PluginManager**：`core.py` 内置 `PluginManager` / `PluginAPI`，用 `importlib` 动态加载 `plugins/*.py`；文件新增、覆盖或下载后调用 `reload()` 即可热加载，无需重启。
- **生命周期钩子**：支持 `before_terrain` / `after_terrain` / `after_buildings` / `before_write` / `after_write` 五个阶段；插件用 `PLUGIN_STAGES` 声明监听阶段。
- **异常沙箱**：每个插件的导入、`run(api)`、`on_load` / `on_unload` 都被 `try-except` 隔离；单个插件报错只在日志打印红色 `[x]`，主生成流程继续。
- **插件市场**：`gui.py` 新增独立“插件市场”Tab，包含搜索框、全部/已安装/未安装筛选和 `CTkScrollableFrame` 卡片；未安装显示“下载”，已安装显示启用开关，开关实时写入 `config.json` 的 `enabled_plugins`。
- **离线回退**：索引拉取复用 `requests`，失败自动回退 `urllib`，再失败读取本地 `plugins.json` 缓存；没有索引时直接扫描 `plugins/` 显示本地插件。
- **安全下载**：下载在子线程执行，2 MB 上限、UTF-8 语法编译检查、SHA256 校验可选；下载成功后原子替换并热加载。
- **官方插件**：`star_mapper.py`（经纬度星空）、`parkour_generator.py`（街道粘液块跑酷）、`battle_royale.py`（楼顶信标 + 战利品箱）；`plugin_template.py` 提供第三方模板，不会被自动加载。
- **云端索引**：独立仓库 <https://github.com/cyrus8765/MC-OSM-Plugins> 提供 `plugins.json` 与官方插件 raw 下载地址；桌面版把索引一起打包，断网也能看到内置条目。

### v2.1.0 · STREAMING EXPORT：Region NBT 流式导出

- **Region NBT 临时缓存**：`map_size >= 384` 时，每个 32×32 区块 Region 的 Chunk NBT 先写入 `tempfile.mkdtemp()` 下的 `.nbtcache`，不再把整城区块同时留在内存。
- **按 Region 合并 `.mca`**：全部 Region 生成完后逐个读回、`write_region()` 合并；每完成一个 Region 立即 `entries.clear()`、删除缓存并 `gc.collect()`。
- **内存阈值降载**：`psutil` 读取当前进程 RSS，超过 `STREAM_MEMORY_LIMIT_MB`（默认 2048 MB）时输出 `[!] 内存达到阈值，已执行流式降载`，并触发 `gc.collect()`；`extras` / `ground` 的 `ChunkSpool` 分片同时按 Region 执行 `purge_region()`。
- **增量模式兼容**：`incremental=True` 下每个 Region 合并时仍读取旧 `.mca` 并保留旧非空气方块，玩家基地不会被流式写入覆盖。
- **超大地图回归**：64 / 544 / 1024 / 2048 格、纯地形与 OSM 插件链路、`workers=2`、流式 `.schem` 均已通过；2048 格纯地形生成 16,384 区块、16 个 Region，约 100 秒。

### v2.1.3 · PLUGIN CONFIG：参数化、队列控制与崩溃防护

- **插件参数化**：`PluginManager` 读取 `plugins/config.json` 的 `schema` + `values`；插件市场卡片出现 `⚙️ 设置`，按 `PLUGIN_CONFIG` 动态生成输入框、下拉框和开关，保存后立即写回 `config.json`。
- **参数直达生成器**：GUI 把 `plugin_settings` 传入 `core.generate_world()`，`PluginManager` 在生命周期回调前注入 `PluginAPI.settings`，插件用 `api.setting("key", default)` 读取；任务队列里的每条任务可携带独立参数。
- **智能路径**：存档路径旁新增 `自动定位`，Windows 填 `%APPDATA%\.minecraft\saves`，macOS 填 `~/Library/Application Support/minecraft/saves`，Linux 填 `~/.minecraft/saves`；底部 `📂 打开存档目录` 一键打开当前世界。
- **快捷键**：`F5` 开始生成队列，`Esc` 清空日志，`Ctrl+O` 打开当前存档目录。
- **彩色日志与过滤**：`[+]` 绿色、`[!]` 黄色、`[X]` / `Traceback` 红色；右上角日志过滤支持 `全部 / 成功 / 警告 / 错误`，过滤只影响显示，不丢原始记录。
- **全局异常拦截**：主线程 `sys.excepthook`、子线程 `threading.excepthook` 和 Tk 回调异常统一写入 `crash_log.txt`，并弹出红色错误框；不再静默卡死。
- **队列暂停 / 跳过**：运行中的任务卡片出现 `⏹️ 跳过`，通过 `core.GenerationCancelled` 在安全节点协作式中断，已写出的 Region 不会回滚；底部 `⏸️ 暂停队列` 在当前任务结束后挂起，再次点击恢复。
- **收尾统计**：队列结束显示成功 / 失败 / 跳过数量；跳过不会被误计为失败。

### 插件市场使用说明

1. 启动桌面版，切到左侧「插件市场」；顶部状态会显示当前读取的是 `云端索引` 还是 `本地缓存`。
2. 点击底部的 `🔄 刷新索引` 会重新请求远端 `plugins.json`；网络异常时不会弹错误框，而是自动读取本地 `plugins.json` 或 EXE 内置索引。
3. 未安装插件显示「下载」；已安装插件显示「启用」开关，开关会实时写入 `config.json` 的 `enabled_plugins`，下一次生成立即生效。
4. 已声明参数的插件会额外显示 `⚙️ 设置`；点击后按插件 schema 动态生成表单，保存写入 `plugins/config.json`，下一次生成通过 `plugin_settings` 注入插件。
5. 首次运行单文件 EXE 时，内置的 `plugins/`（含 `config.json`）会释放到 exe 同级目录，官方插件即使完全断网也会显示为已安装，可直接启用。
6. 需要手动安装第三方插件时，点击「插件目录」把 `.py` 放进去，再点「🔄 刷新索引」即可热加载，无需重启。

![插件市场界面示意图](docs/ui-plugin-market.png)

> 上图为插件市场基础布局示意（v2.1.0 截图）；v2.1.3 在已安装卡片上增加了 `⚙️ 设置` 按钮，实际布局以运行版为准。

### 界面

Streamlit 网页版：

![Streamlit UI](docs/ui-streamlit.png)

Data Console（iPhone 尺寸实机截图，Inspector + 比例尺 + 导出）：

![Data Console](docs/ui-inspector.png)

---

## 架构

```text
                    ┌──────────────────────────────┐
                    │  bbox / scale / switches      │
                    │  WGS84 south,west,north,east  │
                    └──────────────┬───────────────┘
                                   │
              ┌────────────────────┼────────────────────┐
              ▼                    ▼                    ▼
     ┌────────────────┐   ┌────────────────┐   ┌────────────────┐
     │ Overpass API   │   │ Open-Meteo DEM │   │ Local cache /  │
     │ 3 mirrors      │   │ GeoTIFF / PNG  │   │ offline JSON   │
     └───────┬────────┘   └───────┬────────┘   └───────┬────────┘
             └────────────────────┼────────────────────┘
                                  ▼
                    ┌──────────────────────────────┐
                    │  Geo normalization           │
                    │  WGS84 → Web Mercator        │
                    │  clip / dedupe / validate    │
                    └──────────────┬───────────────┘
                                   ▼
                    ┌──────────────────────────────┐
                    │  Rasterizer                  │
                    │  roads / water / buildings   │
                    │  landuse / railways / POI    │
                    └──────────────┬───────────────┘
                                   ▼
                    ┌──────────────────────────────┐
                    │  Voxel assembler             │
                    │  ground + structures + flora │
                    │  bridges + subway + props    │
                    └──────────────┬───────────────┘
                                   ▼
                    ┌──────────────────────────────┐
                    │  NBT / .mca writer           │
                    │  palette bit-packing         │
                    │  section indexing            │
                    └──────────────┬───────────────┘
                                   ▼
        saves/<World>/region/*.mca · export.schem · export.nbt · export.obj/.mtl · preview.png · .zip
```

### 代码地图

| 文件 | 职责 |
| --- | --- |
| `core.py` | 8,000+ 行内核：投影、栅格化、建筑 / 道路 / 水系 / 桥 / 地铁 / 植被、NBT / MCA 写入、增量差异合并、本地 OSM / GeoJSON、多进程编码、红石交通、POI、palette、插件钩子、自检、灰度预览、`.schem` / `.nbt` / `.obj` 导出、Region NBT 临时缓存与流式合并、DataPack、Create 工厂 |
| `gui.py` | CustomTkinter 桌面客户端：批量队列、线程 + `queue.Queue`、增量 / GeoJSON / PBF / 并发进程高级设置、动态预览、SFTP 直传、时光机回滚、配置持久化、崩溃兜底 |
| `app.py` | Streamlit 前端：地图框选、参数面板、进度、下载 |
| `demo/app.html` | 单文件 Data Console：Leaflet、Inspector、比例尺、Blocks JSON、CLI 指令 |
| `demo/mc-osm-demo.html` | 早期 Three.js 3D 实验场：体素预览、卫星对比 |
| `mc-osm-studio.html` | 单文件 3D Studio：Three.js 体素、Web Worker、localStorage 选区缓存 |
| `server.py` / `index.html` | FastAPI + WebSocket 的前后端分离入口 |
| `cli.py` | 标准库 argparse 的无界面入口 |
| `headless_server.py` / `Dockerfile` | 无头容器入口：`BBOX` 环境变量 + `/data` 卷，后台静默生成 |
| `ios_server.py` | iOS 局域网 / 移动端适配服务 |

---

## 核心能力

| 模块 | 能力 |
| --- | --- |
| **数据源** | Overpass 多镜像；本地 JSON 离线；按 bbox 隔离的缓存；指数退避与超时 |
| **地形** | 灰度高度图 / GeoTIFF DEM / 程序生成兜底；真实海拔映射到 Y；边缘 taper；`FIT_EXISTING` 与旧地形融合 |
| **道路** | `highway` 分级；主干道 3 格宽、人行道 1 格宽；路口接顺；斑马线、路灯、红绿灯、行道树 |
| **桥梁** | 道路遇水不再断口；石砖引桥、拱形桥面、智能桥墩、护栏、通航孔 |
| **建筑** | 住宅坡屋顶、写字楼平顶 + 女儿墙、教堂尖顶、工业厂房；楼板、楼梯、门、窗檐、家具、宝箱、店招 |
| **水系** | `waterway` / `natural=water` 栅格化；河道水位、湖泊灌水、瀑布垂直水柱 |
| **地铁** | `railway=subway` 在 Y=-30 挖 3×3 隧道、铺轨、9×9 站台、站名告示牌 |
| **生态** | `landuse` / `natural` 改写地表与 `biomes`；L-system 橡树 / 云杉 / 白桦；道路两侧列植 |
| **POI** | 公交站、ATM、厕所、长椅、便利店；无轮廓时生成 5×5 小卖部 |
| **导出** | `.mca` 存档、`.zip`、`.schem`、`.nbt`、`.obj/.mtl`、`preview.png`、扁平 Blocks JSON |
| **自检** | 逐列回读 region 文件，与内存期望逐格比对，输出问题清单 |

---

## 技术亮点

### 1. 纯 Python 写 NBT / MCA，不借 WorldEdit

`core.py` 自己实现：

- NBT 标签的读写与嵌套结构；
- 1.16+ `block_states` 调色板与位压缩；
- 按 `64 // bits` 对齐的 long 打包，绝不跨 long 边界；
- 由 `BASE_Y >> 4` 到世界顶部的动态 section 索引，支持负 Y；
- `level.dat`、`region/*.mca`、区块坐标与时间戳；
- 生成后的逐格回读自检。

这意味着你不需要安装任何 Minecraft 服务端插件，也不需要开着游戏；一条 Python 命令就能产出原版存档。

### 2. 真实高程不是"贴图"，而是地形骨架

支持灰度高度图与 GeoTIFF DEM。高程先做双线性采样，再映射到 Y 轴；边缘用 taper 收敛，避免出现一刀切的"地形墙"；`FIT_EXISTING` 会把新地形嵌入已有存档的高度体系，方便扩建而不是覆盖。

Web 端导出使用 Open-Meteo 的 10×10 高程采样，双线性插值到每个方块柱；网络失败时不会把地形拍平，而是自动切换到确定性 Perlin 丘陵，保证 JSON 仍有高低落差。

### 3. 程序化城市：从 OSM 标签到建筑形制

建筑不是随机盒子。生成器读取 `building` / `amenity` / `shop` / `historic` 标签，按类别选择：

- 住宅 → 坡屋顶 + 烟囱 + 室内楼板；
- 写字楼 → 平顶 + 女儿墙 + 天台信标；
- 教堂 → 四角锥尖顶；
- 工业厂房 → 铁皮顶 + 大跨度。

内部再生成楼板、直跑楼梯、门、窗与窗檐、家具、带战利品表的箱子；建筑 `name` 会写成门口立式木牌。

### 4. 桥与地铁是真结构，不是装饰

道路与水系相交时，`apply_roads` 会生成带引桥台阶、拱形半砖、cobblestone 桥墩、石砖墙护栏的完整桥梁，并保留通航孔。地铁在 Y=-30 挖 3×3 隧道，铺铁轨，站点扩成 9×9 石英站台，站名写入告示牌。

`bridge_on` / `metro_on` 是 `generate_world` 的真实参数，不是全局常量：GUI 复选框、Python API、批处理任务都会透传到内核，并在快照中隔离，避免并发调用互相污染。

### 5. 桌面端的工业级队列

`gui.py` 不是"点一下卡三秒"的玩具：

- 左侧【＋ 加入队列】把当前表单加入 FIFO；
- 右侧 `CTkScrollableFrame` 显示任务列表，状态用 `· / ▶ / ✓ / !` 标记；
- 主线程只负责 UI，子线程按顺序执行，日志经 `queue.Queue` 回到主线程；
- 每条日志带 `[任务 i/N]` 前缀，控制台自动滚动到底部；
- 日志最多保留 5,000 行，超出自动裁剪；
- 单个任务失败不终止队列，堆栈写入 `crash_log.txt`，继续下一条；
- 生成中关闭窗口会拦截 `WM_DELETE_WINDOW`，避免写坏 `.mca`；
- 配置自动保存到 `config.json`，下次启动自动恢复；
- 预览图用 `CTkImage` 渲染，切换任务前释放旧图，避免内存越跑越高；生成中每约 10% 区块落一张 256×256 灰度高度图，右侧预览会持续"长出来"。

### 5.1 桌面端六项硬功能

- **增量差异合并**：开启后先 `read_region()` 读磁盘旧 `.mca`，再按方块坐标合并：新生成的非空气方块覆盖旧的非空气方块，旧空气格由新方块填充；旧 `block_entities` 坐标与床 / 箱子 / 熔炉 / 桶 / 潜影盒等容器方块一律保护。合并失败抛 `SaveWriteError`，写入始终走临时文件 + `os.replace`。
- **本地数据源**：高级页支持 `.geojson` / `.json`，也支持 `.osm` / `.xml`。本地源优先级最高，完全跳过 Overpass；`Polygon` 按建筑、`LineString` / `way` 按道路进入同一套栅格化管线。
- **多进程编码**：`ProcessPoolExecutor` 按 CPU 核心并行区块填充与 NBT 打包；每个区块打包为轻量 dict，父进程只汇总 `bytes` 并落盘。Linux/macOS 用 `fork`，Windows 用 `spawn` + `_chunk_worker_init` 注入运行态；子进程异常或 300 秒超时会 `shutdown(cancel_futures=True)` 并回退串行，避免死锁。
- **灰度切片预览**：内核每约 10% 区块用 PIL 画 256×256 灰度高度图（越高越白），先写 `.tmp.png` 再 `os.replace`；GUI 轮询 `mtime` 刷新，不会读到半张图。
- **队列持久化**：任务队列增删、启动、完成、失败都会原子写入 `task_queue.json`；`done` 任务自动移除；启动时恢复 pending / error 任务；支持导入 / 导出任务列表。
- **系统状态栏与防呆**：底部 20px 状态栏显示 CPU、内存、ETA；生成中拦截 `WM_DELETE_WINDOW`；路径不存在 / 世界已存在 / 目标为文件都有明确确认与拒绝逻辑；标题栏可检查 GitHub Release 更新。

### 5.2 全格式导出：`.schem` / `.nbt` / `.obj`

桌面端高级设置的「导出格式」区域提供三个独立复选框：

- **创世神投影 `.schem`**：Sponge Schematic Version 2，VarInt `BlockData`，可直接给 WorldEdit / Litematica；
- **原版结构 `.nbt`**：1.13+ structure 格式，包含 `size`、`palette`、`blocks`，箱子 / 告示牌等方块实体自动合并；
- **3D 模型 `.obj + .mtl`**：纯手写文本，每个非空气方块 8 顶点 / 6 面，带相邻面剔除与按方块类型分配材质颜色。

导出在生成任务的后台线程中执行，不阻塞 Tk 主循环；输出写到 `world_dir` 的上一级（通常是 `.minecraft/saves/`），文件名为 `[世界名].schem`、`[世界名].nbt`、`[世界名].obj`，不写入存档内部。`.schem` 与 `.nbt` 日志会打印方块总数，`.obj` 会打印顶点数和面数。

### 6. Web 端的"数据精算"而不是"花哨渲染"

`demo/app.html` 是一个零构建单文件控制台：

- Leaflet 框选，实时计算真实面积（球面近似 + 纬向余弦）、网格尺寸、区块数、方块柱数；
- 比例尺 `1 格 = X 米` 可调，实时换算 MC 世界边界 `X 0 → mcW`、`Z 0 → mcH`；
- 导出极简扁平 JSON：`[{"x":10,"y":64,"z":12,"block":"stone"}]`，不含材质、颜色或 Three.js 字段；
- 一键生成可直接复制给后端执行的 CLI 命令；
- 深空灰 + 低饱和青，底部浮层默认 30%、最高 70%，Dock 60px + iPhone 安全区；
- 不加载 3D 引擎，iOS Safari 首屏更轻，先把坐标和工程量算准。

---

## 防坑指南：四个"看起来能跑，其实数据已经错了"的 Bug

这一节不是 API 教程，而是底层格式与边界条件的复盘。它们都靠逐格回读 region 文件才抓到。

| # | 症状 | 根因 | 修复 |
| --- | --- | --- | --- |
| 1 | 方块种类超过 16 后，玻璃变石砖、屋顶缺角 | 调色板位宽在 `n=16` 时仍为 4 bit，第 17 个索引被截断；long 打包跨边界 | 位宽 `while (1 << bits) < n`；严格按 `64 // bits` 分组，尾部补零不跨组 |
| 2 | 建筑上半截消失，统计数字却全对 | section 遍历写死 16 层 / 0–255，负 Y 与高建筑被裁掉 | section 范围由 `BASE_Y >> 4` 到顶部动态推导；负坐标统一裁剪；自检断言顶面高度 |
| 3 | 路口人行道断裂，楼门口是虚空 | `put_column` 整列覆盖，墙体把地表路面/水面顶掉 | 地表层与地上结构拆分，按 Y 区间合并；`tie` 参数处理等高与不等高 |
| 4 | 某些区域一点生成就 CPU 100% 卡死 | 畸形 way 的极长边导致采样步数爆炸；扫描线顶点落在扫描线上产生奇数交点 | 步数钳制 `max(1, min(8000, d/0.2))`；`z+0.5` 采样；交点排序配平；退化多边形丢弃 |

> 这四个问题有一个共同点：**游戏不报错，存档也不损坏，只是内容悄悄错了**。所以生成后的逐格自检不是可选项，而是内核的一部分。

---

## 快速开始

### Windows 免安装 EXE（推荐最终用户）

从 [v2.1.3 Release](https://github.com/cyrus8765/MC-OSM-Generator/releases/tag/v2.1.3) 下载：
`MC-OSM-Generator-v2.1.3-windows.zip` → 解压 → 双击 `MC-OSM-Generator.exe`。

- `MC-OSM-Generator.exe`：图形界面，内置主题资源、官方插件与插件索引。
- `MC-OSM-CLI.exe`：无界面命令行，参数与 `python cli.py` 一致。
- 两个 EXE 都是单文件，不需要安装 Python；首次启动会在 EXE 同级目录释放 `plugins/` 和 `plugins.json`，断网也能看到官方插件。

### 1. 安装（源码运行）

```bash
git clone https://github.com/cyrus8765/MC-OSM-Generator.git
cd MC-OSM-Generator

python -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate

pip install -r requirements.txt
```

`rasterio` 只在读取 GeoTIFF 时需要；`customtkinter` 只在桌面端需要。装不上不会阻塞主流程：程序会捕获导入异常并回退到灰度图 / 程序地形。

### 2. 桌面版（推荐日常使用）

```bash
python gui.py
```

或者双击：

- Windows：`启动桌面版.bat`
- macOS / Linux：`bash 启动桌面版.sh`

流程：选存档路径 → 填世界名与尺寸 → 调开关 →【＋ 加入队列】→【🚀 开始生成队列】。

### 3. Streamlit 网页版

```bash
streamlit run app.py
```

打开 `http://localhost:8501`，在地图上框选 bbox，点生成；结束后下载 zip / `.schem` / 预览图。

### 4. Data Console（零构建）

直接用浏览器打开：

```text
demo/app.html
```

框选后看 Inspector；在 Export 页导出 Blocks JSON 或生成 CLI 指令。

### 5. CLI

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
python cli.py --bbox ... --osm-json ./osm_zurich.json --size 96
```

### 6. Docker 无头生成

```bash
docker build -t mc-osm-generator .
docker run --rm -v "$PWD/output:/data" \
  -e BBOX="39.90,116.39,39.92,116.42" \
  -e WORLD_NAME="BeijingCity" \
  -e MAP_SIZE=2048 \
  -e WORKERS=4 \
  mc-osm-generator
```

容器只需 `BBOX`；输出在 `/data/<WORLD_NAME>`，日志直接走 stdout，适合 Pterodactyl / 面板服 / NAS 定时任务。`DATAPACK=0`、`CREATE_FACTORY=0`、`USE_OSM=0`、`LOCAL_OSM=/data/city.osm.pbf` 等环境变量都可覆盖。

### 7. Python API

```python
import core

result = core.generate_world(
    bbox=(47.3720, 8.5380, 47.3800, 8.5480),  # south, west, north, east
    save_path="~/saves/OSMWorld",
    status_callback=print,
    map_size=128,
    use_osm=True,
    tree_on=True,
    bridge_on=True,       # 真实参数，不是全局常量
    metro_on=True,        # 关闭后跳过 subway 解析
    schematic=False,      # 改用下方 export_to_* 按需导出
    streaming=True,       # 2048 大图必开；默认按尺寸自动
    datapack_on=True,     # 额外生成 /locate 数据包
    create_on=True,       # man_made=works 内部生成 Create 静态工厂
    workers=4,
)

print(result["world_dir"])

# 生成后导出其他格式；world_dir 可直接作为 blocks_data 传入
core.export_to_sponge_schem(result["world_dir"], "./OSMWorld.schem")
core.export_to_structure_nbt(result["world_dir"], "./OSMWorld.nbt")
core.export_to_obj(result["world_dir"], "./OSMWorld.obj")

# DataPack 已由 generate_world(datapack_on=True) 自动写入：
# result["datapack_root"]/data/mc_osm/structures/city.nbt
# 游戏内：/locate structure mc_osm:city
```

生成的存档直接放进 `.minecraft/saves/` 就能进入；`export.schem` 可用 WorldEdit / Litematica 读取，`.nbt` 可导入结构方块，`.obj` 可进 Blender。

---

## 性能与边界

- 默认建议 `map_size=128`；384 以上自动切流式落盘，512 以上强制多 region（`r.x.z.mca`），2048 也能在 8GB 内存机器上跑。
- 大地图优先用 `streaming=True` + `workers`；`.obj` 导出会把面数放大，2048 全城导出请预留磁盘和时间。
- `FIT_EXISTING` 接缝会做线性插值与坡度限制；旧区块内部和玩家基地不会被改写。
- 区块编码支持多进程；fork 平台下继承全局快照，Windows 使用 `spawn` + `_chunk_worker_init` 注入同一份运行态，避免数据串味；并行失败会自动回退串行。
- 增量模式跳过逐格自检：旧存档里的玩家方块本来就不在本次生成预期里，强行自检只会把基地误报成"问题"。
- Web 导出设置硬上限：**300,000 个方块 / 80,000 个地形柱**，超出会截断并在日志中提示；这是为了避免 iOS Safari 内存被一次性打爆。
- Blocks JSON 只包含地表与建筑体素，不生成存档、不渲染 3D；它是给 `core.py` / 后端消费的标准数据源。
- `use_osm=False` 时只生成地形，适合无网环境做管线压测。

---

## Roadmap

- [ ] 微软 Building Footprints 作为 OSM 缺失区域的备用建筑源
- [ ] USGS 3DEP / Mapbox Terrain-RGB / SRTM 离线高程包
- [ ] 存档修复模式：按区块重生成并覆盖，救回被 TNT 炸坏的地图
- [ ] 材质包感知的建筑配色
- [x] PyInstaller 一键打包（`--add-data` 带上静态页与图标）
- [x] GitHub Actions Windows 自动构建（GUI + CLI，Artifacts 交付）
- [ ] Data Console 增加 GeoJSON 原始数据导出与网络诊断面板

---

## English

### What it is

MC-OSM-Generator is a pure-Python, zero-plugin pipeline that compiles a real-world WGS84 bounding box into a vanilla Minecraft Java Edition world. It fetches OpenStreetMap vectors and DEM elevation, rasterizes roads, water, buildings, land use and railways, assembles a voxel world, and writes NBT/`.mca` regions directly.

### Entry points

| Entry | Command | Best for |
| --- | --- | --- |
| Windows EXE | Download `MC-OSM-Generator-v2.1.3-windows.zip` from [Releases](https://github.com/cyrus8765/MC-OSM-Generator/releases/latest), unzip, run `MC-OSM-Generator.exe` (or `MC-OSM-CLI.exe`) | End users who do not want a Python environment |
| Data Console | open `demo/app.html` | Selecting a bbox, inspecting area/chunks/MC bounds, exporting flat Blocks JSON or a CLI command |
| Streamlit | `streamlit run app.py` | A quick visual demo with map selection, live logs and downloads |
| Desktop | `python gui.py` | Daily production with a FIFO batch queue, config persistence and crash logs |
| CLI | `python cli.py --bbox ...` | Automation, offline OSM JSON, server-side jobs |
| FastAPI | `uvicorn server:app --port 8000` | Custom frontends and WebSocket progress |

### Design principles

- **Deterministic:** same bbox + same switches + same seed → same world.
- **Inspectable:** every generated column can be read back and compared with the in-memory expectation.
- **Composable:** bbox, scale and `map_size` are explicit; large cities can be generated in tiles and stitched.
- **Honest data:** the web inspector shows real area, chunk count, MC bounds and a flat block list — no fake 3D decoration.

### Hard lessons

The four bugs documented above — palette bit-width overflow, hard-coded section traversal, column overwrite, and malformed-polygon infinite loops — are the reason the project ships with a per-column verifier instead of trusting "it looks fine in game".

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
