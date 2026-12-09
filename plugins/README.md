# MC-OSM-Generator 插件目录

这里放 `.py` 插件。PluginManager 会在软件启动、点击“刷新索引”以及下载新插件后
自动扫描本目录；新增或覆盖文件后无需重启软件。

## 生命周期

插件通过 `PLUGIN_STAGES` 声明自己要监听的阶段，`run(api)` 会被调用：

| 阶段 | 时机 | 可写方块 |
| --- | --- | --- |
| `before_terrain` | 读高度图之前 | 否，`api.H` / `api.extras` 为 None |
| `after_terrain` | 高度图完成、建筑之前 | 否，还没有 `api.extras` |
| `after_buildings` | 建筑与道路完成 | 是，最常用 |
| `before_write` | 全部地形/装饰完成、写 `.mca` 之前 | 是 |
| `after_write` | 区域文件写完之后 | 否，主要用于读档/分析 |

## 最小插件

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
    api.add_block(0, api.height(0, 0) + 1, 0, "minecraft:sea_lantern")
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

## 插件参数（v2.1.3）

插件可以声明 `PLUGIN_CONFIG`，桌面版会在插件市场卡片上显示 `⚙️ 设置`，并按 schema
动态生成表单。参数保存到本目录的 `config.json`（`schema_version: 1`），下次生成时
通过 `plugin_settings` 注入 `PluginAPI.settings`。

```python
PLUGIN_CONFIG = [
    {
        "key": "block", "label": "方块类型", "type": "choice",
        "default": "minecraft:sea_lantern",
        "choices": [
            {"value": "minecraft:sea_lantern", "label": "海晶灯"},
            {"value": "minecraft:glowstone", "label": "萤石"},
        ],
        "help": "跑酷路线使用的主方块。",
    },
    {
        "key": "step", "label": "间隔距离", "type": "int",
        "default": 3, "min": 1, "max": 12, "step": 1,
        "help": "每隔多少格放一块。",
    },
    {
        "key": "enabled_glow", "label": "夜间发光", "type": "bool",
        "default": True,
    },
]

def run(api):
    block = api.setting("block", "minecraft:sea_lantern")
    step = int(api.setting("step", 3))
    if api.setting("enabled_glow", True):
        api.log("参数：%s / %d" % (block, step))
```

支持的 `type`：`choice`、`int`、`float`、`bool`、`str`、`text`。`choice` 用
`choices: [{value, label}]`；数值类型支持 `min` / `max` / `step`；所有类型都可写
`help` 和 `placeholder`。`PluginManager.update_settings()` 会做类型转换和范围校验，
非法值不会写入配置文件。

## API 上下文（节选）

- `api.bbox` / `api.size` / `api.width` / `api.seed`
- `api.H[z][x]`：高度图；`api.height(x, z)` 安全读取
- `api.extras`：方块列字典或流式 `ChunkSpool`
- `api.proj(lon, lat)`：经纬度投影
- `api.roads`：`[{kind, name, width, line:[(x,z), ...]}]`
- `api.road_cells`：道路格集合
- `api.buildings`：`[{index, name, type, levels, height, base, roof_y, center, ring, ...}]`
- `api.block_entities`：方块实体表，放箱子后由主程序写入
- `api.world_dir` / `api.stage` / `api.meta`

## API 方法

```python
api.block_id("minecraft:sea_lantern")
api.block_name(bid)
api.height(x, z)
api.in_bounds(x, z)
api.add_block(x, y, z, block, replace=False)
api.add_column(x, z, y0, y1, block, replace=False)
api.add_chest(x, y, z, items=None, loot_table="minecraft:chests/simple_dungeon")
api.add_beacon(x, y, z)
api.log("消息", level="info")  # level: info / warn / error
api.setting("key", default)   # 读取插件参数（v2.1.3）
```

`api.add_block` 同时支持普通 dict 和流式 `ChunkSpool`，插件不需要判断当前是哪一种
后端。插件抛出的异常会被 `try-except` 捕获，只在日志里打印红色 `[x]`，不会中断
主生成流程。

## 旧版兼容

旧插件的模块级 `generate(extras, H, proj)` 仍然支持，会在
`after_buildings` / `before_write` 阶段被调用。新插件请优先使用 `run(api)`。

## 官方示例

- `star_mapper.py`：经纬度星空
- `parkour_generator.py`：街道粘液块跑酷
- `battle_royale.py`：楼顶信标与战利品箱
- `plugin_template.py`：第三方模板（不会被自动加载）

插件市场索引在项目根目录 `plugins.json`，云端仓库：
<https://github.com/cyrus8765/MC-OSM-Plugins>
