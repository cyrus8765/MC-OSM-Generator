# 工程细节

这份文档记录 `MC-OSM-Generator` 的底层实现、性能取舍和已经踩过的坑。它不是使用教程；快速开始见 [README](../README.md)。

## 1. 纯 Python 写 NBT / MCA

`core.py` 不依赖 `anvil-parser`、`nbtlib` 或 WorldEdit，自己实现：

- NBT 标签的读写与嵌套结构；
- 1.16+ `block_states` 调色板与位压缩；
- 按 `64 // bits` 对齐的 long 打包，严格不跨 long 边界；
- 由 `BASE_Y >> 4` 到世界顶部的动态 section 索引，支持负 Y；
- `level.dat`、`region/*.mca`、区块坐标与时间戳；
- 生成后的逐列回读自检。

这意味着不需要安装 Minecraft 服务端插件，也不需要开着游戏；一条 Python 命令就能产出原版存档。

## 2. 四个“看起来能跑，其实数据已经错了”的 Bug

这一节不是 API 教程，而是底层格式与边界条件的复盘。它们都靠逐格回读 region 文件才抓到。

| # | 症状 | 根因 | 修复 |
| --- | --- | --- | --- |
| 1 | 方块种类超过 16 后，玻璃变石砖、屋顶缺角 | 调色板位宽在 `n=16` 时仍为 4 bit，第 17 个索引被截断；long 打包跨边界 | 位宽 `while (1 << bits) < n`；严格按 `64 // bits` 分组，尾部补零不跨组 |
| 2 | 建筑上半截消失，统计数字却全对 | section 遍历写死 16 层 / 0–255，负 Y 与高建筑被裁掉 | section 范围由 `BASE_Y >> 4` 到顶部动态推导；负坐标统一裁剪；自检断言顶面高度 |
| 3 | 路口人行道断裂，楼门口是虚空 | `put_column` 整列覆盖，墙体把地表路面/水面顶掉 | 地表层与地上结构拆分，按 Y 区间合并；`tie` 参数处理等高与不等高 |
| 4 | 某些区域一点生成就 CPU 100% 卡死 | 畸形 way 的极长边导致采样步数爆炸；扫描线顶点落在扫描线上产生奇数交点 | 步数钳制 `max(1, min(8000, d/0.2))`；`z+0.5` 采样；交点排序配平；退化多边形丢弃 |

> 这四个问题有一个共同点：**游戏不报错，存档也不损坏，只是内容悄悄错了**。所以生成后的逐格自检不是可选项，而是内核的一部分。

## 3. 真实高程与接缝

支持灰度高度图与 GeoTIFF DEM。高程先做双线性采样，再映射到 Y 轴；边缘用 taper 收敛，避免出现一刀切的“地形墙”。

`fit_existing` 开启时：

1. 读取旧存档在边界附近的高度；
2. 对新区域做线性插值，把高度差摊到过渡带；
3. 对邻格坡度做限制，避免垂直悬崖；
4. 旧区块内部和玩家基地不被改写。

增量模式 `incremental=True` 在写 `.mca` 时读取旧文件，只填补旧空气格，保留旧非空气方块、容器和方块实体。危险覆盖必须显式打开 `incremental_overwrite=True`。

## 4. 大图流式落盘

`map_size >= 384` 自动启用 `ChunkSpool` + Region 临时缓存：

1. 每个 32×32 区块的 Chunk NBT 先写入 `tempfile.mkdtemp()` 下的缓存；
2. 一个 Region 的区块全部完成后，读回、合并成 `r.x.z.mca`；
3. 立即 `entries.clear()`、删除缓存并 `gc.collect()`；
4. `extras` / `ground` 的 `ChunkSpool` 分片按 Region 执行 `purge_region()`。

`psutil` 读取当前进程 RSS，超过 `STREAM_MEMORY_LIMIT_MB`（默认 2048 MB）时输出：

```text
[!] 内存达到阈值，已执行流式降载
```

并触发一次 `gc.collect()`。这是降载策略，不是硬性内存上限；实际峰值仍取决于插件、导出格式与地图复杂度。

## 5. 多进程与 Windows

`ProcessPoolExecutor` 按 CPU 核心并行区块填充与 NBT 打包；每个区块打包为轻量 dict，父进程只汇总 `bytes` 并落盘。

- Linux / macOS 使用 `fork`，子进程继承运行态快照；
- Windows 使用 `spawn`，通过 `_chunk_worker_init` 注入同一份运行态，避免数据串味；
- 子进程异常或 300 秒超时会 `shutdown(cancel_futures=True)` 并回退串行，避免死锁；
- GUI 入口调用 `multiprocessing.freeze_support()`，PyInstaller 打包后不会无限弹窗。

## 6. 插件生命周期

`PluginManager` 用 `importlib` 动态加载 `plugins/*.py`，支持五个阶段：

| 阶段 | 时机 | 可写方块 |
| --- | --- | --- |
| `before_terrain` | 读高度图之前 | 否，`api.H` / `api.extras` 为 None |
| `after_terrain` | 高度图完成、建筑之前 | 否，还没有 `api.extras` |
| `after_buildings` | 建筑与道路完成 | 是，最常用 |
| `before_write` | 全部地形/装饰完成、写 `.mca` 之前 | 是 |
| `after_write` | 区域文件写完之后 | 否，主要用于读档/分析 |

插件参数通过 `PLUGIN_CONFIG` 声明，桌面端动态生成表单，保存到 `plugins/config.json`，生成时以 `plugin_settings` 注入 `PluginAPI.settings`。

单个插件的导入、`run(api)`、`on_load` / `on_unload` 都被 `try-except` 隔离；异常只写红色日志，不中断主生成流程。但这是**异常隔离，不是安全沙箱**：插件与主程序同进程运行，只应安装可信来源的 `.py`。

## 7. 性能建议

- 默认 `map_size=128`；384 以上自动流式，大于 512 多 Region。
- `streaming=True` 是**内存策略**，不是加速开关：它用临时磁盘换峰值内存，HDD 上可能更慢；2048 在 `map_size > 512` 时会被强制开启，`--no-stream` 不能关闭。
- `workers` 按物理核心数设置，默认 1；超过核心数只会增加 IPC 和内存，流式 + 高 `workers` 还会抬高峰值内存。
- 大地图优先本地 OSM / PBF，草稿阶段可关自检，避免同时导出 `.obj`；流式临时目录建议放 SSD（API 的 `stream_cache_dir`）。
- 2048 格 = 2048×2048 方块 = 128×128 = 16,384 个 16×16 区块 = 16 个 512×512 Region；耗时与内存按面积增长，不要用 128 格的体感估算。
- Data Console 的 Blocks JSON 上限是 300,000 个方块 / 80,000 个地形柱，超出会截断并提示。
