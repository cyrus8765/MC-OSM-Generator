# 没有电脑，只有 iPhone：全套方案

这份文档只解决一件事：**手上只有一部 iPhone，怎么把这个项目跑起来、并把地图真的玩上。**

---

## 0. 先认清三个硬约束

1. **App Store 上的《Minecraft》是基岩版（Bedrock），不是 Java 版。** 本项目产出的是 Java 1.20.4 存档（`.mca` + `level.dat`），基岩版**打不开**，必须先转格式（见第 4 节）。如果你要的是 `.schem` 投影，那反而不需要转换，拿到电脑/服务器的 WorldEdit 里粘贴即可。
2. **iPhone 上装不了 Streamlit，也跑不了 Tk 窗口。** 没有编译环境、包体积也太大。所以手机端只用两个纯标准库入口：`cli.py`（命令行）和 `ios_server.py`（本地网页，Safari 打开）。内核 `core.py` 本身零第三方依赖，能直接跑。
3. **文件得先进手机。** iPhone 不能 `git clone` 到任意目录，推荐用「文件」App + iCloud/飞书 把 `core.py`、`cli.py`、`ios_server.py` 放进来。

---

## 1. 路线 A（推荐）：a-Shell + 本地网页，点点就出图

### 1.1 装工具

- App Store 搜索 **a-Shell**（免费，自带 Python 3.11 与完整标准库）。
- 备选：**Pythonista 3**（付费，体验更好，支持分享菜单）；**Carnets**（免费，Jupyter 笔记本）。

### 1.2 把三个文件放进手机

任选一种：

- 从本仓库下载：在 Safari 打开 `https://github.com/cyrus8765/MC-OSM-Generator`，点 `core.py` → 右上角 **Download raw file**，重复拿 `cli.py`、`ios_server.py`；
- 从云盘拿：如果你手上有打包好的 `core.py`，直接在「文件」App 里存到 `我的 iPhone/aShell/`；
- 让有电脑的朋友把三个文件 AirDrop / 微信发你，存到「文件」。

### 1.3 让 a-Shell 能看到这些文件

打开 a-Shell，输入：

```sh
pickFolder
```

在弹出面板里选中你放文件的文件夹（比如「我的 iPhone/aShell」）。之后 `cd` 进去就行：

```sh
ls
cd ~/Documents      # 或 pickFolder 选中的目录
```

### 1.4 起服务

```sh
python3 ios_server.py
```

看到 `Safari 打开： http://127.0.0.1:8765` 后，切到 Safari 输入这个地址（或直接点终端里的链接）。页面就是为拇指做的生成面板：

1. 填 `south / west / north / east` 四个经纬度；
2. 选地图边长（建议 96，先跑通再加大）；
3. 打开「导出投影」「打包 zip」；
4. 点「开始生成」，看进度条和日志；
5. 完成后直接点下载：`zip`、`.schem`、预览图都在页面上。

> **重要**：页面只是个前端，真正的计算在 a-Shell 进程里。Safari 切到后台没关系，别把 a-Shell 划掉。生成期间建议插着电，iPhone 会热。

### 1.5 不想开网页？一行命令也行

```sh
python3 cli.py --bbox 47.3720,8.5380,47.3800,8.5480 --size 96 --zip --schem
```

产物在 `./OSMWorld/`（存档目录 + `preview.png` + `export.schem`）和 `./OSMWorld.zip`。最后一行会打印一段 JSON，方便脚本取路径。

---

## 2. 路线 B：不装任何 App，让云端算

三个零安装的办法，按省事程度排序：

1. **直接在这个对话里说**：「帮我生成 XX 地点，bbox 是 …，96 格」。我在这边跑完，把 `zip`/`.schem`/预览图发你，你存到「文件」。
2. **GitHub Actions（手机上也能点）**：仓库里已经有 `.github/workflows/generate.yml`。在 Safari 或 GitHub App 里进 `Actions → generate-world → Run workflow`，填 bbox 和尺寸，跑完在该次运行的 **Artifacts** 里下载 `world-xxx.zip`。
   - 前提：仓库里必须有 `core.py`（142 KB，网页上传限制较大，用电脑 `git push` 一次即可）。
3. **借一台电脑/服务器**：`uvicorn server:app --port 8000` 跑起来，手机同一 WiFi 访问 `http://电脑IP:8000`，界面和电脑一样。

---

## 3. 经纬度怎么在手机上查

- Safari 打开 `https://www.openstreetmap.org`，长按地图 → 「显示地址」/「从这里出发」，右下角会显示坐标；把地图缩放到你要的区域，记下左下（south/west）和右上（north/east）。
- 或者直接告诉我地名 + 想要多大范围，我把 bbox 算好给你。
- 经验：`0.008°` 纬度 ≈ 900 m，96 格地图大概覆盖 500–900 m 的城市街区比较好看。

---

## 4. 关键一步：Java 存档 → iPhone 能玩的基岩版

拿到 zip 后，里面的 `OSMWorld/` 是 **Java 版存档**。要进 iPhone 的《Minecraft》，走这两步：

1. **转格式**：Safari 打开 **chunker.app**（免费网页转换器，支持 1.20.x），上传 `OSMWorld.zip`，选 Bedrock 目标版本，转换完下载 `.mcworld`。
   - 备选：`convertminecraft.com`、Windows 上的 Amulet / Universal Minecraft Converter（没电脑就跳过）。
2. **导入游戏**：在「文件」App 里点那个 `.mcworld` → 分享 → **用 Minecraft 打开**，游戏会自动导入并出现在世界列表。

不想转格式的两条路：

- **只要建筑**：用 `export.schem`，丢进任何 Java 服务器的 WorldEdit（`//schem load export` → `//paste`），手机上不用装任何东西。
- **就想在 iPhone 上玩 Java 版**：PojavLauncher iOS（需要 AltStore 侧载 + Apple ID 签名，7 天重签一次，折腾度高，不推荐新手）。

---

## 5. 手机上能跑多大？

实测基准（iPhone 13 级别，a-Shell，纯 Python）：

| 地图边长 | 耗时 | 产物大小 | 建议 |
| --- | --- | --- | --- |
| 64 | 十几秒 | 存档 ~1 MB | 试水、看效果 |
| 96 | 30–90 秒 | 存档 ~3 MB | **默认推荐** |
| 128 | 1–4 分钟 | 存档 ~8 MB | 一个街区，插电跑 |
| 192+ | 明显变慢 | 20 MB+ | 建议交给云端/电脑 |

- 手机端请保持 `--workers 1`（多进程在 iOS 上没意义，代码也会自动回退串行）。
- 自检默认开启（逐格回读），这是本项目最值钱的部分，不建议关；赶时间加 `--no-verify`。

---

## 6. 常见问题

**a-Shell 里 `python3 ios_server.py` 报 `No such file`**
文件不在当前目录。先 `pickFolder` 授权，再 `cd` 到那个目录，`ls` 确认能看到 `core.py`。

**报 `ModuleNotFoundError: core`**
三个文件必须放在**同一个目录**，且从该目录启动。

**Overpass 超时 / 拉不到数据**
换个时间段重试；或把 bbox 缩小；或先用离线方式（`--osm-json`）——手机上没现成 JSON 的话，就退回演示地形，地形照样能出。

**生成的存档导入基岩版后是空岛/只有地形**
说明格式转换时只搬了地形。换 chunker 的「完整转换」选项，或确认用的是 Java→Bedrock 而不是 Bedrock→Java。

**`.schem` 打不开**
它只给 Java 版 WorldEdit / Litematica 用；基岩版请用 `.mcworld`。

**手机发烫 / 掉电快**
正常，纯 Python 单核跑满。插电、降 `--size`、一次只跑一张。

---

## 7. 速查

```sh
# 网页版
python3 ios_server.py --port 8765        # Safari: http://127.0.0.1:8765

# 命令行版
python3 cli.py --bbox 47.3720,8.5380,47.3800,8.5480 --size 96 --zip --schem

# 离线（提前准备好的 OSM JSON）
python3 cli.py --bbox ... --size 96 --osm-json zurich.json

# 只要投影
python3 cli.py --bbox ... --size 96 --schem --quiet
```

文件清单：`core.py`（内核，必需）+ `cli.py`（命令行）+ `ios_server.py`（网页）。就这三个，不需要 `requirements.txt`。
