# core.py 插件目录

把任意 `.py` 放进这里，`generate_world()` 会在地形 / OSM 结构完成、写区块之前调用：

```python
def generate(extras, H, proj):
    # extras: {(world_x, world_z): [(y0, y1, block_id), ...]}
    # H:      H[world_z][world_x] 地表高度
    # proj:   Projector(lon, lat) -> (x, z)，纯地形时为 None
    extras[(0, 0)] = list(extras.get((0, 0), [])) + [(H[0][0] + 1, H[0][0] + 1, 5)]
    return extras
```

- 文件名不要以 `_` 开头；
- `generate` 可以为 `None`（原地修改 `extras`），也可以返回新的 `extras` 字典；
- 插件异常只写入日志和 `warnings`，不会中断主生成。
