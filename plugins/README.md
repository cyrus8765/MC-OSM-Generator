# 插件开发指南

`plugins/` 是 MC-OSM-Generator 的插件目录。`PluginManager` 用 `importlib` 动态加载 `.py` 文件；新增、覆盖或从插件市场下载后无需重启软件，刷新索引即可热加载。

- 插件运行在生成进程内，适合做地形装饰、玩法路线、建筑改造和数据分析。
- 单个插件报错会被 `try-except` 隔离，只写红色日志，不中断主生成流程。
- 这是**异常隔离，不是安全沙箱**。只安装可信来源的 `.py`。

---

## 1. 目录结构

```text
plugins/
├── star_mapper.py          # 官方：星空测绘师
├── parkour_generator.py    # 官方：街道跑酷
├── battle_royale.py        # 官方：楼顶大逃杀
├── plugin_template.py      # 第三方模板，不会被自动加载
├── config.json             # 参数 schema + 当前值（自动维护）
└── README.md               # 本文件
```

插件市场索引在项目根目录 `plugins.json`，云端的官方索引与源码在：

<https://github.com/cyrus8765/MC-OSM-Plugins>

---

## 2. 五分钟写一个插件

复制 `plugin_template.py` 为 `my_plugin.py`，最少需要这些模块级变量：

```python
PLUGIN_ID = "my_plugin"
PLUGIN_NAME = "我的插件"
PLUGIN_AUTHOR = "你的名字"
PLUGIN_VERSION = "1.0.0"
PLUGIN_DESCRIPTION = "一句话说明"
PLUGIN_API_VERSION = "1.0"
PLUGIN_STAGES = ("after_buildings",)


def run(api):
    if api.stage != "after_buildings":
        return
    x, z = 0, 0
    y = api.height(x, z)
    if y is None:
        return
    api.add_block(x, y + 1, z, "minecraft:sea_lantern")
    api.log("在 (%d, %d, %d) 放了一盏海晶灯" % (x, y + 1, z))
```

也支持类写法：

```python
class MyPlugin:
    def on_load(self, api):
        api.log("loaded")

    def on_unload(self, api):
        pass

    def run(self, api):
        pass


PLUGIN = MyPlugin()
```

`plugin_template.py` 不会被自动加载，适合作为开发起点；正式插件请另存为新文件。

---

## 3. 生命周期

插件通过 `PLUGIN_STAGES` 声明要监听的阶段，`run(api)` 会在每个阶段被调用。用 `api.stage` 判断当前阶段。

| 阶段 | 时机 | 可写方块 | 典型用途 |
| --- | --- | --- | --- |
| `before_terrain` | 读高度图之前 | 否，`api.H` / `api.extras` 为 `None` | 读取 bbox、准备外部数据 |
| `after_terrain` | 高度图完成、建筑之前 | 否，还没有 `api.extras` | 分析地形、预计算路线 |
| `after_buildings` | 建筑与道路完成 | 是，最常用 | 装饰、跑酷、箱子、信标 |
| `before_write` | 全部地形/装饰完成、写 `.mca` 之前 | 是 | 最后修补、批量替换 |
| `after_write` | 区域文件写完之后 | 不建议；区域已落盘，写方块不会进入存档 | 读档分析、生成报告 |

> 在 `before_terrain` / `after_terrain` 调用 `api.add_block()` 会抛 `RuntimeError`，因为此时还没有 `api.extras`。`after_write` 可以调用，但 `.mca` 已经写完，新方块不会进入存档；需要写方块请在 `after_buildings` 或 `before_write` 完成。

---

## 4. 参数化配置

插件可以声明 `PLUGIN_CONFIG`。桌面端会在插件市场卡片上显示 `⚙️ 设置`，按 schema 动态生成输入框、下拉框和开关；保存后写入 `plugins/config.json`，下次生成时通过 `plugin_settings` 注入 `PluginAPI.settings`。

```python
PLUGIN_CONFIG = [
    {
        "key": "block",
        "label": "方块类型",
        "type": "choice",
        "default": "minecraft:sea_lantern",
        "choices": [
            {"value": "minecraft:sea_lantern", "label": "海晶灯"},
            {"value": "minecraft:glowstone", "label": "萤石"},
        ],
        "help": "路线使用的主方块。",
    },
    {
        "key": "step",
        "label": "间隔距离",
        "type": "int",
        "default": 3,
        "min": 1,
        "max": 12,
        "step": 1,
        "help": "每隔多少格放一块。",
    },
    {
        "key": "enabled_glow",
        "label": "夜间发光",
        "type": "bool",
        "default": True,
    },
]


def run(api):
    block = api.setting("block", "minecraft:sea_lantern")
    step = int(api.setting("step", 3))
    glow = bool(api.setting("enabled_glow", True))
    api.log("参数：%s / %d / %s" % (block, step, glow))
```

支持的 `type`：

| 类型 | 控件 | 额外字段 |
| --- | --- | --- |
| `choice` | 下拉框 | `choices: [{value, label}]` |
| `int` | 数字输入 | `min` / `max` / `step` |
| `float` | 数字输入 | `min` / `max` / `step` |
| `bool` | 开关 | 无 |
| `str` | 单行输入 | `placeholder` |
| `text` | 多行输入 | `placeholder` |

所有类型都支持 `help`。`PluginManager.update_settings()` 会做类型转换和范围校验；非法值不会写入配置文件。

---

## 5. API 上下文

| 字段 | 说明 |
| --- | --- |
| `api.bbox` | `(south, west, north, east)` |
| `api.size` / `api.width` | 请求尺寸 / 实际方块边长 |
| `api.seed` | 本次生成种子 |
| `api.H` | 高度图；用 `api.height(x, z)` 安全读取 |
| `api.extras` | 方块列字典或流式 `ChunkSpool` |
| `api.proj(lon, lat)` | 经纬度投影 |
| `api.roads` | `[{kind, name, width, line: [(x, z), ...]}]` |
| `api.road_cells` | 道路格集合 |
| `api.buildings` | `[{index, name, type, levels, height, base, roof_y, center, ring, ...}]` |
| `api.block_entities` | 方块实体表；放箱子后由主程序写入 |
| `api.world_dir` / `api.stage` / `api.meta` | 世界目录、当前阶段、附加信息 |
| `api.settings` / `api.setting()` | 当前插件参数 |

常用方法：

```python
api.block_id("minecraft:sea_lantern")   # 方块名 -> 当前 BLOCKS id
api.block_name(bid)                     # id -> 方块名
api.height(x, z)                        # 安全读取高度图
api.in_bounds(x, z)                     # 是否在地图范围内
api.add_block(x, y, z, block, replace=False)
api.add_column(x, z, y0, y1, block, replace=False)
api.add_chest(x, y, z, items=None,
              loot_table="minecraft:chests/simple_dungeon")
api.add_beacon(x, y, z)
api.log("消息", level="info")            # info / warn / error
api.setting("key", default)             # 读取参数
```

`api.add_block` 同时支持普通 dict 和流式 `ChunkSpool`，插件不需要判断当前后端。`replace=True` 会切掉同列重叠段；默认 `False` 只在目标位置追加，不覆盖已有同种方块。

---

## 6. 异常、日志与兼容

- 插件的导入、`run(api)`、`on_load` / `on_unload` 都被 `try-except` 包裹。
- 单个插件报错只写 `[x] [插件] ...` 红色日志，主生成流程继续。
- 插件写日志请用 `api.log()`，不要直接 `print()`；GUI 才能正确着色和归档。
- 旧版模块级 `generate(extras, H, proj)` 仍然支持，会在 `after_buildings` / `before_write` 阶段调用；新插件请优先用 `run(api)`。

---

## 7. 发布到插件市场

1. 把插件 `.py` 推到 `MC-OSM-Plugins` 仓库的 `plugins/` 目录。
2. 在仓库根目录 `plugins.json` 增加条目：

```json
{
  "id": "my_plugin",
  "name": "我的插件",
  "author": "你的名字",
  "version": "1.0.0",
  "category": "装饰",
  "description": "一句话说明",
  "file": "plugins/my_plugin.py",
  "download_url": "https://raw.githubusercontent.com/cyrus8765/MC-OSM-Plugins/main/plugins/my_plugin.py",
  "homepage": "https://github.com/cyrus8765/MC-OSM-Plugins",
  "api_version": "1.0",
  "stages": ["after_buildings"],
  "tags": ["decoration"],
  "sha256": "<可选，建议填写>",
  "min_app_version": "2.1.3"
}
```

3. 在桌面端点击 `🔄 刷新索引`，即可看到并下载。
4. 下载会做 2 MB 上限、UTF-8 语法编译检查和可选 SHA-256 校验；通过后原子替换并热加载。

---

## 8. 官方示例

| 插件 | 作用 | 参数 |
| --- | --- | --- |
| `star_mapper.py` | 读取经纬度，在 Y=300 生成海晶灯星座 | `y_level` / `scale` / `mix_end_rod` |
| `parkour_generator.py` | 沿街道上空生成粘液块跑酷路线 | `block` / `step` / `height` / `max_blocks` / `checkpoint_every` |
| `battle_royale.py` | 最高楼顶信标 + 随机楼顶战利品箱 | `max_chests` / `beacon_on` / `loot_theme` |
| `plugin_template.py` | 第三方模板（不会被自动加载） | 示例 schema |

---

## 9. 调试建议

- 先用小图测试：`--size 64 --no-stream --no-verify`，几秒就能跑完。
- 用 `api.log(..., level="error")` 标记问题，GUI 会显示红色。
- 插件文件必须保存为 UTF-8；Windows 下避免使用系统默认 GBK 编码。
- 流式大图与普通字典共用 `add_block`，不要直接操作 `api.extras` 的内部结构。
- 需要生成后分析时用 `after_write`；不要在 `after_write` 写方块，此时区域文件已经落盘。
