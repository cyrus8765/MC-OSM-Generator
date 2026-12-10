# -*- coding: utf-8 -*-
"""v2.1.4 功能回归：OSM 标签优先、翻译缓存、地铁名称、一键打包。"""

import os
import tempfile
import unittest
import zipfile

import core
import translation


class TranslationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mc_osm_translation_test_")
        self.cache = os.path.join(self.tmp, "cache.json")

    def _fake(self):
        tr = translation.Translator(target="zh", provider="fake",
                                    cache_path=self.cache)
        tr._resolved_provider = "fake"
        tr._translate_one = lambda text: "译:" + text
        return tr

    def test_preferred_name(self):
        tags = {"name": "Zürich HB", "name:zh": "苏黎世火车总站"}
        value, key = translation.preferred_name(tags, "zh")
        self.assertEqual(value, "苏黎世火车总站")
        self.assertEqual(key, "name:zh")

    def test_needs_translation(self):
        self.assertTrue(translation.needs_translation("Zürich HB", "zh"))
        self.assertFalse(translation.needs_translation("苏黎世", "zh"))
        self.assertFalse(translation.needs_translation("Zürich HB", "en"))
        self.assertTrue(translation.needs_translation("苏黎世", "en"))

    def test_cache_and_buildings(self):
        tr = self._fake()
        items = [
            {"name": "Zürich HB", "tags": {}},
            {"name": "Hauptbahnhof", "tags": {"name:zh": "中央车站"}},
        ]
        items, stats = translation.translate_buildings(items, tr)
        self.assertEqual(items[0]["name"], "译:Zürich HB")
        self.assertEqual(items[1]["name"], "中央车站")
        self.assertEqual(stats["tag_hits"], 1)
        self.assertEqual(stats["building_translated"], 1)

        tr2 = translation.Translator(target="zh", provider="fake",
                                     cache_path=self.cache)
        tr2._resolved_provider = "fake"
        tr2._translate_one = lambda text: (_ for _ in ()).throw(
            AssertionError("cache miss"))
        mapping = tr2.translate_many(["Zürich HB"])
        self.assertEqual(mapping["Zürich HB"], "译:Zürich HB")
        self.assertGreaterEqual(tr2.stats["cached"], 1)

    def test_subway_tags(self):
        tr = self._fake()
        subway = {"stations": [
            {"name": "Hauptbahnhof", "tags": {"name:zh": "中央车站"}},
            {"name": "Bahnhofstrasse", "tags": {}},
        ]}
        stats = translation.translate_subway(subway, tr)
        self.assertEqual(subway["stations"][0]["name"], "中央车站")
        self.assertEqual(subway["stations"][1]["name"], "译:Bahnhofstrasse")
        self.assertEqual(stats["tag_hits"], 1)
        self.assertEqual(stats["station_translated"], 1)


class BundleTests(unittest.TestCase):
    def test_export_bundle_contains_world_preview_and_readme(self):
        tmp = tempfile.mkdtemp(prefix="mc_osm_bundle_test_")
        world = os.path.join(tmp, "World")
        os.makedirs(os.path.join(world, "region"))
        with open(os.path.join(world, "level.dat"), "wb") as fp:
            fp.write(b"level")
        with open(os.path.join(world, "region", "r.0.0.mca"), "wb") as fp:
            fp.write(b"region")
        preview = os.path.join(world, "preview.png")
        with open(preview, "wb") as fp:
            fp.write(b"png")
        schem = os.path.join(tmp, "World.schem")
        with open(schem, "wb") as fp:
            fp.write(b"schem")

        out = os.path.join(tmp, "bundle.zip")
        info = core.export_bundle(world, out, preview_path=preview,
                                  schematic_path=schem)
        self.assertEqual(info["bundle_path"], out)
        with zipfile.ZipFile(out) as zf:
            names = set(zf.namelist())
        self.assertIn("World/level.dat", names)
        self.assertIn("World/region/r.0.0.mca", names)
        self.assertIn("preview.png", names)
        self.assertIn("World.schem", names)
        self.assertIn("安装说明.txt", names)


if __name__ == "__main__":
    unittest.main()
