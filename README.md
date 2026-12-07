# MC-OSM-Generator

> 把任意一片真实世界，压进一个 Minecraft 存档里。
> 输入一个经纬度矩形框，输出可以双击进游戏的世界——路网、河流、建筑、桥、树、生物群系，全按真实数据长出来。

![status](https://img.shields.io/badge/status-active-brightgreen)
![python](https://img.shields.io/badge/python-3.10%2B-blue)
![minecraft](https://img.shields.io/badge/minecraft-1.20.4-62B47A)
![license](https://img.shields.io/badge/license-MIT-black)

---

## 界面预览

Streamlit 网页版（赛博朋克深色主题：渐变横幅、发光指标卡、带流动动画的百分比进度条）：

![Streamlit 界面](docs/ui-streamlit.png)

桌面版（CustomTkinter 原生窗口，左参数 / 右日志 / 底部进度条）：

![桌面客户端](docs/ui-desktop.png)

> 两张图都放在 `docs/` 下。若图梨，说明 fork 里还没提交对应文件：把本地的 `docs/ui-streamlit.png`、`docs/ui-desktop.png` 丢进仓库根目录的 `docs/` 再 commit 即可；临时在线预览见 <https://litter.catbox.moe/ozs8lz.png>。

---

## 这是什么

MC-OSM-Generator 是一个**纯 Python、零外部依赖渲染器**的现实地理转 Minecraft 管线。它不依赖 WorldEdit、不依赖服务端插件，直接手写 NBT 与 `.mca` 区域文件，把 OpenStreetMap 的矢量数据和真实高程，编译成一个原版 Java 版能直接打开的世界。

它做的不是"随机生成一座城"，而是：

- **高程先行**：支持灰度高度图与 GeoTIFF（DEM 真实海拔）两种输入，海拔线性映射到 Y 轴，边缘做 taper 收敛或环形山包边，避免出现一刀切的地形墙。
- **路网复刻**：OSM `highway` 按等级分层，主干道 3 格宽（gray_concrete）、人行道 1 格宽（smooth_stone），路口自动接顺。
- **水系与桥**：`waterway` / `natural=water` 栅格化成河道与湖面；道路遇到水面不再是断口，而是生成带**石砖引桥、拱形桥面、智能桥墩、防卡点护栏**的完整桥梁。
- **建筑生成**：按 `building` / `amenity` / `shop` / `historic` 标签分类选材，住宅坡屋顶、写字楼平顶带女儿墙与天台信标、教堂四角锥尖顶、工业厂房铁皮顶；内部有楼板、海晶灯、直跑楼梯、门、窗与窗檐、家具、以及带战利品表的箱子。
- **生态**：`landuse` / `natural` 栅格化成森林、农田、沙地分区，直接改写地表材质与区块 `biomes`；再按高度与海岸距离切分沙滩、草地、裸岩、雪线。树木用带侧枝的分形算法（橡树、云杉、白桦三种形态），道路两侧还列植行道树。
- **地下与微地貌**：`railway=subway` 在 Y=-30 挖 3×3 隧道并铺铁轨，站点扩成 9×9 石英站台、挂站名告示牌；`waterway=waterfall` 不再铺平水面，而是生成垂直落下的水柱。
- **可读的城市**：建筑 `name` 会写成门口立式木牌（"星巴克"、"苏黎世大街"），住宅里随机 1~2 个带战利品表的箱子。
- **可交付**：除了写进 `saves`，还能导出 Sponge `.schem` 投影（WorldEdit / Litematica 直接吃）、512×512 俯视预览图（`preview.png`，Web 端首屏就能看到地形全貌）、整包 zip。
- **自检**：生成后逐列回读 region 文件，与内存中的期望方块逐格比对，输出问题清单——这也是下面那四个 Bug 被抓住的方式。

---

## 功能一览

| 模块 | 能力 |
| --- | --- |
| 数据源 | Overpass 多镜像 + 指数退避 + 系统代理 + 本地 JSON 离线模式 |
| 地形 | 灰度高程 / GeoTIFF DEM / 程序生成兜底，FIT_EXISTING 与旧地形融合 |
| 边界 | taper 收敛、环形山、环岛海，`level.dat` 写入世界边界 |
| 道路 | 主干道 3 格 / 人行道 1 格，斑马线、路灯、红绿灯、行道树 |
| 桥梁 | 引桥台阶、拱形半砖、cobblestone 桥墩（留通航孔）、石砖墙护栏 |
| 建筑 | 坡屋顶 / 尖顶 / 平顶三种形制，楼板、楼梯、门、窗檐、家具、宝箱、告示牌 |
| POI | 公交站、ATM、厕所、长椅、便利店（无轮廓时强行生成 5×5 小卖部） |
| 地铁 | `railway=subway` 隧道 + 铁轨 + 站台，Y=-30 深层，站名入告示牌 |
| 群系 | `landuse=forest/farmland`、`natural=sand` 改写地表与 `biomes`，按区块占比判定 |
| 微地貌 | 瀑布垂直水流、河道水位、湖泊灌水 |
| 性能 | 多进程区块编码（fork 继承全局，无数据串味）、并行失败自动回退串行 |
| 导出 | `.mca` 存档、`.zip` 整包、`.schem` 投影、`preview.png` 俯视图 |

---

## 安装

```bash
git clone https://github.com/cyrus8765/MC-OSM-Generator.git
cd MC-OSM-Generator

python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate

pip install -r requirements.txt
```

`rasterio` 只在读取 GeoTIFF 高程时才需要，`customtkinter` 只在跑桌面版时用到。装不上也不影响主流程：程序会捕获导入异常并自动回退到灰度图或程序生成地形。

---

## 运行

三种入口，按需选一个：

| 入口 | 启动方式 | 界面 | 特点 | 适合 |
| --- | --- | --- | --- | --- |
| **桌面版**（原生窗口） | 双击 `启动桌面版.bat`（Windows）/ `bash 启动桌面版.sh`（Mac、Linux），或 `python gui.py` | CustomTkinter 深色窗体 | 生成跑在后台线程、日志走 `queue.Queue`，UI 不卡；不依赖浏览器 | 日常生成、给不熟命令行的人 |
| **网页版**（Streamlit） | `streamlit run app.py` | 赛博朋克深色网页 | 地图上直接矩框选 bbox，可视化最强；发光进度条 + 实时日志 | 挑地块、演示、局域网访问 |
| **前后端分离**（FastAPI） | `uvicorn server:app --host 0.0.0.0 --port 8000` | 深色静态页 + WebSocket | 不依赖 Streamlit 运行时，可直接部署到服务器 | 自定义前端、多人共用 |

> 三个入口共用同一个内核 `core.py`，参数与产物完全一致（存档 / zip / `.schem` / `preview.png`）。

### 桌面版（gui.py）

CustomTkinter 写的原生窗口：左侧 bbox 经纬度 + 存档目录 + 开关项，右侧实时日志，底部进度条与百分比。生成跑在 `threading.Thread` 里，日志经 `queue.Queue` 回到 UI，主线程每 120ms 轮询一次，所以日志再密也不会卡窗口。

### 网页版（app.py）

界面走赛博朋克深色主题：一次性注入 CSS（渐变横幅、发光指标卡、带流动渐变和 0.45s 缓动的进度条），不改任何业务逻辑。

浏览器会打开 `http://localhost:8501`，在左侧地图上用矩形工具框住目标区域，填好存档名，点生成即可。日志会实时滚动，结束后可直接下载 zip、`.schem` 投影，并看到建筑面积 / 道路面积 / 宝箱数量和俯视预览图。

### 命令行 / 二次开发

```python
import core

core.generate_world(
    bbox=(47.3720, 8.5380, 47.3800, 8.5480),   # south, west, north, east
    save_path="~/saves/OSMWorld",
    status_callback=print,
    map_size=128,
    schematic=True,     # 额外导出 export.schem
    workers=4,          # 多进程编码
)
```

生成的存档直接丢进 `.minecraft/saves/` 就能进游戏；`export.schem` 用 `//schem load export` 粘到任意服务器。

---

## 硬核 Bug 复盘

这一节记录开发过程中四个"看起来能跑、其实数据已经错了"的底层问题。它们都不是 API 用错，而是**格式规范与遍历边界**上的错误，靠肉眼几乎发现不了，最后是靠自检器逐格回读 region 文件才抓到。

### 1. 调色板位宽溢出（palette bit-width overflow）

**症状**：小建筑正常，一旦某个区块的方块种类超过 16 种，区块里开始出现"不该存在的方块"——本该是玻璃的地方变成石砖，屋顶随机缺角。游戏不报错，存档也不损坏，只是内容错了。

**根因**：1.16+ 的 `block_states` 用位压缩存储调色板索引。最初按 `bits = max(4, ceil(log2(n)))` 算位宽，在 `n = 16` 时得到 4 位、`n = 17` 时**仍然**是 4 位——因为 4 位能表示 0 到 15，第 17 个方块（索引 16）写进去就被截断成 0，直接变成空气或第一个方块。同时，早期实现让一个索引**跨 long 边界**打包，与 Minecraft 的 `64 // bits` 每 long 对齐规则不一致，读取侧解析整体错位。

**修复**：位宽改为从 4 起循环 `while (1 << bits) < n: bits += 1`，保证 17 种方块拿到 5 位；打包严格按 `per = 64 // bits` 分组，一组写进一个 long，尾部补零不跨组。修复后同一片区域的自检问题数从 40+ 直接归零。

### 2. 遍历写死 16 导致丢方块

**症状**：地图某些高度的建筑"上半截消失"，屋顶没有、二层以上是空的，但日志里建筑数量和封顶数量都对得上。

**根因**：区块构建时用了 `for yy in range(16)` 遍历 section 内的 Y，又只处理了固定的 16 个 section，等于把世界高度硬编码成 0 到 255。一旦建筑高度超过硬编码上界（或者 `BASE_Y = -64` 的负坐标 section 参与计算），超出部分的方块**从来没被写进 `block_states`**，而统计逻辑统计的是内存里的段，所以数字全对、存档全错。

**修复**：section 范围改为由 `BASE_Y >> 4` 到 `top >> 4` 动态推导，section 内 Y 用 `y - base` 计算局部下标，负坐标统一走 `ylo = max(base, BASE_Y)` 裁剪。同时自检器加了"顶面高度必须等于期望顶部"的断言，任何丢层都会立刻报 `顶面 X != 期望 Y`。

### 3. 整列覆盖抹掉路面

**症状**：路口的人行道在建筑贴边的地方突然断掉，出现黑色缺口；有的楼门口直接是虚空。

**根因**：早期 `put_column` 的语义是"这一列归我"，建筑外墙写入时**整列替换**了该格已有的所有方块段。建筑与道路在平面上重叠时，路面（地表层，Y = h）就被墙体（Y = h+1 起）整列顶掉；水边更明显，水面直接消失。

**修复**：把"地表层"（水、路）与"地上结构"（墙、树）拆成两个字典，最后按 Y 区间合并；`put_column` 增加 `tie` 参数——等高时新内容覆盖旧的（用于道路压水面），不等高时保留更高的一栋（用于欧洲老城共墙）。这样同一格既能是路面，又能在上面长出一堵墙，互不吞噬。

### 4. 畸形多边形卡死

**症状**：某些区域一点生成，进程 CPU 100% 卡死，没有异常、没有日志，只能强杀。

**根因**：两处。一是 OSM 数据里存在自相交、重复点、零长度边的畸形 `way`，边采样按 `steps = distance / 0.2` 计算，遇到极长边时步数爆炸到几十万；二是扫描线填充多边形时，顶点正好落在扫描线上会产生奇数个交点，`for k in range(0, len(xs) - 1, 2)` 配平失败后循环边界抖动。两者叠加就是死循环。

**修复**：边采样步数钳制到 `max(1, min(8000, d / 0.2))`，零长度边直接跳过；扫描线用 `z + 0.5` 取样避免顶点重合，交点排序后成对配平并丢掉落单交点；多边形点数与面积加阈值，退化图形（面积小于 1 格）直接丢弃。修复后 3000+ 元素的苏黎世数据全量生成稳定在 3 秒级。

---

## 架构

```text
core.py       内核装配入口（把 core_parts/ 各段编译进同一命名空间）
core_parts/   内核源码分段：基础 / NBT / 地形 / 水系桥梁 / 城区 / 生态POI / 导出
gui.py        CustomTkinter 原生桌面客户端（线程 + 队列，不卡 UI）
server.py     FastAPI 后端，WebSocket 实时推进度
index.html    深色地图前端（Leaflet + Geoman 框选）
app.py        Streamlit 前端（赛博朋克深色主题，含地图框选与参数面板）
启动桌面版.bat / 启动桌面版.sh   双击即跑的桌面版启动器（自动装依赖）
```

数据流：`bbox → Overpass/本地 JSON → Web Mercator 投影 → 栅格化（建筑/道路/水系）→ 地形高程合成 → 分层写入 → region 编码 → 自检`。

---

## 路线图

- [ ] 微软 Building Footprints 作为 OSM 缺失区域的备用建筑源
- [ ] USGS 3DEP / Mapbox Terrain-RGB / SRTM 离线包多源高程
- [ ] 存档修复模式：按区块重生成并覆盖，救回被 TNT 炸坏的地图
- [ ] 材质包感知的建筑配色方案
- [ ] PyInstaller 打包脚本（`--add-data` 带上静态页与 icon，产出免安装 exe）

---

## 许可

MIT。OSM 数据遵循 [ODbL](https://www.openstreetmap.org/copyright)，使用时请保留署名。
