# Changelog

本文件记录 MC-OSM-Generator 的主要版本变更。详细代码提交见 [GitHub Commits](https://github.com/cyrus8765/MC-OSM-Generator/commits/main)。

## v2.1.5 · TRANSLATE & BUNDLE

**2026-12-10**

本版沿用 v2.1.4 的 TRANSLATE & BUNDLE 主题，重点是下载链路加固。

- `cli.py --download-latest` 在 GitHub API 被限流（403）时自动回退到 Release 页面重定向解析版本号，不再直接失败。
- 支持 `GITHUB_TOKEN` 环境变量提升 API 限额；无 Token 时用资产命名约定构造下载地址。
- Windows 构建 workflow 增加 `workflow_dispatch.inputs.release`：手动运行并勾选后自动创建/更新 GitHub Release，上传版本化 zip 与 `SHA256SUMS.txt`。

## v2.1.4 · TRANSLATE & BUNDLE

**2026-12-10**

- 新增 `translation.py`：告示牌翻译层，只改建筑 `name` 与地铁站 `name`，默认关闭。
- 优先读 OSM `name:zh` / `name:zh-Hans` / `name:en` / `name:ja` 等标签，缺标签才调用翻译器。
- 支持 `argos`（离线）、`translators`（在线）、`ollama`（本地模型）、`openai`（OpenAI 兼容 / 腾讯混元 Hy-MT3）、`libretranslate`；`auto` 按离线 → 本地 → 在线降级。
- 翻译缓存 `~/.mc_osm_generator/translation_cache.json`；单条失败保留原文，连续失败 3 次停止本轮，不中断生成。
- CLI 新增 `--translate` / `--translate-to` / `--translate-from` / `--translate-engine` / `--translate-model` / `--translate-endpoint` / `--translate-api-key` / `--translate-cache` / `--translate-max-items`。
- Streamlit 与桌面端新增翻译控件；地铁解析补 `tags`，站名可优先使用 OSM 多语言标签。
- 新增 `core.export_bundle()` 与「一键下载完整包」：world 文件夹 + `preview.png` + 可选 `.schem` + `安装说明.txt`。
- 新增 `cli.py --download-latest [DIR]`：从 GitHub 最新 Release 下载 Windows 单包，并用 `SHA256SUMS.txt` 校验。
- Windows 构建产物改为版本化文件名 `MC-OSM-Generator-v2.1.4-windows.zip`；workflow paths 与 `compileall` 覆盖 `translation.py`。

## 发布整理 · 2026-12-10

- Release 资产说明修正：只有一个 `MC-OSM-Generator-v2.1.3-windows.zip`，内含 GUI / CLI 两个单文件，不再写“双 EXE 可直接分发”。
- 补 `v2.1.0` tag 与 Release（commit `6fa7aea`，源码归档）；`v2.1.1` / `v2.1.2` 未单独发布，历史中没有对应提交或版本号，不补假 tag。
- 移除重复的 `build-exe.yml`，唯一构建入口为 `build-windows.yml`：手动或 `main` 代码路径变更触发，一次构建 GUI / CLI 两个 EXE。
- 新增 `SHA256SUMS.txt` Release 资产，并在 README / Release 正文加入 `certutil -hashfile ... SHA256` 校验命令。
- Streamlit 演示：`map_size` 上限 256 → 128，选区默认限制 400 km²；支持 `MC_OSM_DEMO_MAX_SIZE`、`MC_OSM_DEMO_MAX_BBOX_KM2` 与 `DEMO_PASSWORD`。
- Python 3.10.12 源码冒烟通过：64 格离线生成产出 `level.dat`、`region/r.0.0.mca` 与 `preview.png`。

## 在线演示修复 · 2026-12-10

- 恢复 Streamlit 在线演示短域名 `https://qo28wqgxb43y.streamlit.app`，README、GitHub 仓库 Website 与 Release 说明同步。
- 重启 Streamlit Community Cloud 实例，恢复可交互页面；桌面与 `390×844` 移动视口实测均能进入地图与参数面板。应用日志无 Python Traceback，故障属于前端 WebSocket / 实例进程失联，不是生成内核报错。
- README 增加冷启动与 `Code: 1ST / Received no response from server` 排查：先刷新、改用系统 Safari / Chrome、最后 `Manage app → Reboot`。

## v2.1.3 · PLUGIN CONFIG

**2026-12-10**

- 插件参数化：`PluginManager` 读取 `plugins/config.json` 的 `schema` + `values`；插件市场出现 `⚙️ 设置`，按 `PLUGIN_CONFIG` 动态生成表单。
- 参数直达生成器：GUI 将 `plugin_settings` 传入 `core.generate_world()`，`PluginAPI.setting()` 在生命周期内读取。
- 智能路径：Windows / macOS / Linux 自动定位 Minecraft `saves`；底部一键打开存档目录。
- 快捷键：`F5` 开始生成、`Esc` 清空日志、`Ctrl+O` 打开存档目录。
- 彩色日志与过滤：`[+]` 绿色、`[!]` 黄色、`[X]` / `Traceback` 红色；支持全部/成功/警告/错误筛选。
- 全局异常拦截：Tk 回调、主线程、子线程异常统一写入 `crash_log.txt` 并弹出错误提示。
- 队列暂停 / 跳过：`⏸️ 暂停队列` 与 `⏹️ 跳过`，通过 `GenerationCancelled` 协作式中断。
- 官方插件参数：跑酷方块/间隔/高度/上限、星图高度/缩放/末地烛、大逃杀箱子数量/信标/战利品主题。
- Windows 单包发布：一个 zip 内含 `MC-OSM-Generator.exe` + `MC-OSM-CLI.exe`，内置插件与主题资源。

## v2.1.0 · STREAMING EXPORT

- Region NBT 临时缓存：`map_size >= 384` 时，每个 32×32 区块 Region 的 Chunk NBT 先写入 `tempfile.mkdtemp()`。
- 按 Region 合并 `.mca`：Region 完成后读回、合并、清理缓存并 `gc.collect()`。
- 内存阈值降载：`psutil` 读取 RSS，超过 `STREAM_MEMORY_LIMIT_MB` 时输出降载日志。
- 增量模式兼容：每个 Region 合并时读取旧 `.mca`，保留旧非空气方块。
- 超大地图回归：64 / 544 / 1024 / 2048 格、流式 `.schem` 与插件链路通过。

## v1.9 · PLUGIN MARKET

- `PluginManager` / `PluginAPI`：`importlib` 动态加载 `plugins/*.py`，支持热重载。
- 生命周期：`before_terrain` / `after_terrain` / `after_buildings` / `before_write` / `after_write`。
- 异常隔离：单个插件报错只写日志，不中断主生成流程。
- 插件市场：搜索、筛选、下载、启用开关、离线索引缓存。
- 官方插件：星空测绘师、街道跑酷、楼顶大逃杀；提供第三方模板。

## v1.8 · ATLAS

- 流式落盘：`ChunkSpool` + 单 Region 写盘，降低大图峰值内存。
- 多进程 `chunksize=16`：减少主进程与子进程通信开销。
- Docker 无头模式：`BBOX` 环境变量 + `/data` 卷。
- 车道级路网：`lanes` / `oneway` / `sidewalk`，双黄线、斑马线、人行道。
- 立面映射：`building:levels` + 面积推算；阳台、底商玻璃。
- 土地分类：农田小麦、森林密植、住宅灌木。
- `fit_existing` 接缝平滑：线性插值 + 坡度限制。
- Create 静态工厂：`man_made=works` 内部生成 `create:*` 方块。
- DataPack：`pack.mcmeta` + 结构定义 + `/locate structure mc_osm:city`。
- 纯 SFTP：只上传 `region/` 压缩包，不执行远端解压/重启。
- 时光机：覆盖 `.mca` 前备份，默认保留 5 份。

## v1.7 · 生产级增强

- PBF 离线导入：纯 Python 解析 `.pbf` / `.osm.pbf`。
- 安全增量：`incremental=True` 保留旧非空气方块，危险覆盖需显式开启。
- SFTP 一键部署：断点续传，不接管服务器。
- 存档时光机：`.backup/` 备份与 GUI 回滚。
- 夜间灯光：红石灯、海晶灯、灯笼、末地烛。
- 真实群系：按纬度 + DEM 海拔映射雪原/温带/热带。
- 全格式导出：`.schem` / `.nbt` / `.obj+.mtl`。
- Data Console 仿高德搜索：联想下拉、防抖、分类图标、平滑飞行。
