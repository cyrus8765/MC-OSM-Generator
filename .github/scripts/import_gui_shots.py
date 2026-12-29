"""One-off: patch README.md and docs/index.html to show desktop GUI screenshots."""
from pathlib import Path

root = Path(__file__).resolve().parents[2]
blocks = root / ".github" / "scripts"

readme = root / "README.md"
s = readme.read_text(encoding="utf-8")
old = "## 界面\n\nStreamlit 网页版："
new = "## 界面\n\n" + (blocks / "readme_block.md").read_text(encoding="utf-8") + "Streamlit 网页版："
assert old in s, "readme anchor missing"
readme.write_text(s.replace(old, new, 1), encoding="utf-8")

page = root / "docs" / "index.html"
h = page.read_text(encoding="utf-8")
old_p = "<p>插件市场、批量任务与本地生成都在同一个窗口里；网页端负责地图框选与实时日志。</p>"
new_p = "<p>Windows 桌面端（与 EXE 同一套 gui.py）、卫星对比和 Streamlit 网页端；网页端负责地图框选与实时日志。</p>"
assert old_p in h, "index paragraph anchor missing"
h = h.replace(old_p, new_p, 1)
old_fig = (
    '        <figure class="big">\n'
    '          <img src="./ui-plugin-market.png" alt="MC-OSM 插件市场界面" loading="lazy" />\n'
    '          <figcaption>Plugin Market · 索引、安装与启停；桌面端与 Streamlit 共用同一套插件清单</figcaption>\n'
    '        </figure>\n'
)
new_fig = (blocks / "gallery_block.html").read_text(encoding="utf-8")
assert old_fig in h, "index figure anchor missing"
page.write_text(h.replace(old_fig, new_fig, 1), encoding="utf-8")
print("patched README.md and docs/index.html")