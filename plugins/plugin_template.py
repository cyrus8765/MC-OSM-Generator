# -*- coding: utf-8 -*-
"""
plugin_template.py —— MC-OSM-Generator 第三方插件模板

复制本文件到 plugins/ 并改名（例如 my_city.py），然后实现 run(api) 即可。
本文件本身不会被 PluginManager 加载（文件名在跳过列表中），可以放心留在目录里。

最小结构
--------
PLUGIN_ID / PLUGIN_NAME / PLUGIN_AUTHOR / PLUGIN_VERSION / PLUGIN_DESCRIPTION
PLUGIN_API_VERSION = "1.0"
PLUGIN_STAGES = ("after_buildings",)   # 只监听需要的阶段
PLUGIN = MyPlugin()                    # 可选；也可以直接写模块级 run(api)

生命周期阶段
------------
before_terrain   地形尚未读取；此时 H/extras 都是 None，不能写方块。
after_terrain    高度图已经生成；可以读取 api.H，但还没有 extras。
after_buildings 建筑与道路完成后；可以写方块、箱子、信标，最常用。
before_write     所有内容完成后、写 .mca 之前；适合做最终修饰。
after_write      区域文件写完之后；可以读 api.world_dir 做外部分析。

PluginAPI 常用字段
-------------------
api.stage         当前阶段字符串
api.bbox          (south, west, north, east)
api.size          请求的地图边长
api.width         实际补齐到 16 倍数的写入边长
api.H             高度图二维列表 H[z][x]；地形前为 None
api.extras        方块列字典 / ChunkSpool；地形前为 None
api.proj          经纬度投影函数 proj(lon, lat) -> (x, z)
api.roads         道路摘要列表：[{kind, name, width, line:[(x,z), ...]}]
api.road_cells    道路格集合 {(x, z)}
api.buildings     建筑摘要列表：
                  [{index, name, type, levels, height, base, roof_y,
                    center:(x,z), min_x, max_x, min_z, max_z, ring:[...]}]
api.block_entities 方块实体字典，插件放箱子后可写入
api.world_dir     存档目录（after_write 可用）
api.seed          世界种子
api.log(msg, level="info"|"warn"|"error")

API 方法
--------
api.block_id("minecraft:sea_lantern") -> int | None
api.block_name(bid) -> str
api.height(x, z) -> int | None
api.in_bounds(x, z) -> bool
api.add_block(x, y, z, block, replace=False)
api.add_column(x, z, y0, y1, block, replace=False)
api.add_chest(x, y, z, items=None, loot_table=None)
api.add_beacon(x, y, z)
"""

PLUGIN_ID = "my_city_plugin"
PLUGIN_NAME = "我的城市插件"
PLUGIN_AUTHOR = "你的名字"
PLUGIN_VERSION = "1.0.0"
PLUGIN_DESCRIPTION = "一句话说明这个插件会做什么。"
PLUGIN_API_VERSION = "1.0"
PLUGIN_STAGES = ("after_buildings",)


class BasePlugin:
    """所有插件都可以继承这个基类；不继承也完全可用。"""

    def on_load(self, api):
        """插件被加载时调用；不要在这里写方块。"""
        api.log("%s 已加载" % PLUGIN_NAME)

    def on_unload(self, api):
        """插件被卸载 / 热重载时调用；用于关闭文件、网络连接等。"""
        pass

    def run(self, api):
        raise NotImplementedError("插件必须实现 run(api)")


class MyPlugin(BasePlugin):
    """示例：在每栋楼的屋顶中心放一盏海晶灯。"""

    def run(self, api):
        if api.stage != "after_buildings":
            return
        lamp = api.block_id("minecraft:sea_lantern")
        if lamp is None:
            api.log("当前方块表没有 sea_lantern", "error")
            return
        placed = 0
        for building in api.buildings:
            x, z = building.get("center") or (0, 0)
            roof = min(318, int(building.get("roof_y", 0)) + 1)
            if not api.in_bounds(x, z):
                continue
            api.add_block(x, roof, z, lamp)
            placed += 1
        api.log("为 %d 栋楼放了屋顶灯" % placed)


PLUGIN = MyPlugin()
