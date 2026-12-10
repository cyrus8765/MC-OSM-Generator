# -*- coding: utf-8 -*-
"""
translation.py —— 可选的地名 / 告示牌翻译层。

设计目标：
1. 默认关闭，不改变现有生成结果；
2. 只翻译会写进游戏告示牌的名称（建筑名、地铁站名），不碰材质 / 类型 / 道路逻辑；
3. 优先使用 OSM 自带的 name:zh / name:en 等多语言标签，缺标签才调用翻译器；
4. 翻译失败只记日志，不中断生成；
5. 支持离线（Argos）、在线（translators）、本地模型（Ollama / OpenAI 兼容）与
   LibreTranslate；不把任何重依赖写进核心 requirements。

这个模块只依赖标准库；第三方翻译器在真正调用时才 import。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

TARGET_LABELS = {
    "zh": "简体中文",
    "zh-hant": "繁體中文",
    "en": "English",
    "ja": "日本語",
    "ko": "한국어",
    "de": "Deutsch",
    "fr": "Français",
    "es": "Español",
    "ru": "Русский",
}

PROVIDER_LABELS = {
    "off": "关闭",
    "auto": "自动（离线优先）",
    "argos": "Argos Translate（离线）",
    "translators": "Translators（在线）",
    "ollama": "Ollama（本地模型）",
    "openai": "OpenAI 兼容 / Hy-MT3（本地或远端）",
    "libretranslate": "LibreTranslate（自建/本地）",
}

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_HANGUL_RE = re.compile(r"[\uac00-\ud7af]")
_CYRILLIC_RE = re.compile(r"[\u0400-\u04ff]")
_ARABIC_RE = re.compile(r"[\u0600-\u06ff]")
_LATIN_RE = re.compile(r"[A-Za-z\u00c0-\u024f]")

_DEFAULT_CACHE = os.path.join(
    os.path.expanduser("~"), ".mc_osm_generator", "translation_cache.json"
)


def normalize_target(target: str) -> str:
    """把常见的语言写法收敛成翻译器使用的短代码。"""
    text = str(target or "zh").strip().lower().replace("_", "-")
    aliases = {
        "zh-cn": "zh",
        "zh-hans": "zh",
        "zh-sg": "zh",
        "cn": "zh",
        "chinese": "zh",
        "中文": "zh",
        "汉语": "zh",
        "zh-tw": "zh-hant",
        "zh-hk": "zh-hant",
        "zh-hant": "zh-hant",
        "繁体": "zh-hant",
        "en-us": "en",
        "en-gb": "en",
        "english": "en",
        "英文": "en",
        "ja-jp": "ja",
        "japanese": "ja",
        "日文": "ja",
        "ko-kr": "ko",
        "korean": "ko",
        "韩文": "ko",
    }
    return aliases.get(text, text or "zh")


def _clean(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _guess_source(text: str) -> str:
    """给 Argos 这类必须显式指定源语言的翻译器做保守判断。"""
    if _KANA_RE.search(text):
        return "ja"
    if _HANGUL_RE.search(text):
        return "ko"
    if _CYRILLIC_RE.search(text):
        return "ru"
    if _ARABIC_RE.search(text):
        return "ar"
    if _CJK_RE.search(text):
        return "zh"
    return "en"


def needs_translation(text: str, target: str) -> bool:
    """判断一段名称是否值得送翻译；已经是目标语言就跳过。"""
    value = _clean(text)
    if len(value) < 2:
        return False
    target = normalize_target(target)
    if target == "zh":
        return not bool(_CJK_RE.search(value))
    if target == "zh-hant":
        return not bool(_CJK_RE.search(value))
    if target == "en":
        return bool(
            _CJK_RE.search(value)
            or _KANA_RE.search(value)
            or _HANGUL_RE.search(value)
            or _CYRILLIC_RE.search(value)
            or _ARABIC_RE.search(value)
        )
    if target == "ja":
        return not bool(_KANA_RE.search(value) or _CJK_RE.search(value))
    if target == "ko":
        return not bool(_HANGUL_RE.search(value))
    if target == "ru":
        return not bool(_CYRILLIC_RE.search(value))
    # 其它目标语言：只要不是纯 ASCII 就尝试，纯 ASCII 名称通常已经是拉丁字母。
    return bool(_LATIN_RE.search(value) or _CJK_RE.search(value))


def preferred_name(tags: Mapping[str, Any], target: str) -> Tuple[str, str]:
    """
    从 OSM 标签里取目标语言名称，返回 (名称, 命中的标签名)。
    没有多语言标签时返回空字符串，让调用方决定是否机器翻译。
    """
    tags = tags or {}
    target = normalize_target(target)
    candidates = []
    if target == "zh":
        candidates = ["name:zh", "name:zh-Hans", "name:zh-CN", "name:zh-Hant"]
    elif target == "zh-hant":
        candidates = ["name:zh-Hant", "name:zh-TW", "name:zh-HK", "name:zh"]
    elif target == "en":
        candidates = ["name:en"]
    elif target == "ja":
        candidates = ["name:ja"]
    elif target == "ko":
        candidates = ["name:ko"]
    else:
        candidates = ["name:%s" % target]
    for key in candidates:
        value = _clean(tags.get(key))
        if value and value.lower() not in ("yes", "no", "true", "false"):
            return value, key
    return "", ""


class Translator:
    """带缓存、失败隔离和自动降级的翻译器。"""

    def __init__(
        self,
        target: str = "zh",
        provider: str = "off",
        source: str = "auto",
        cache_path: Optional[str] = None,
        timeout: float = 8.0,
        max_items: int = 80,
        engine: str = "bing",
        model: str = "",
        endpoint: str = "",
        api_key: str = "",
        min_interval: float = 0.0,
    ) -> None:
        self.target = normalize_target(target)
        self.provider = (provider or "off").strip().lower()
        self.source = (source or "auto").strip().lower()
        self.cache_path = cache_path or _DEFAULT_CACHE
        self.timeout = max(1.0, float(timeout or 8.0))
        self.max_items = max(1, int(max_items or 80))
        self.engine = (engine or "bing").strip()
        self.model = (model or "").strip()
        self.endpoint = (endpoint or "").strip()
        self.api_key = (api_key or os.getenv("MC_OSM_TRANSLATE_API_KEY", "")).strip()
        self.min_interval = max(0.0, float(min_interval or 0.0))
        self._last_request = 0.0
        self._resolved_provider: Optional[str] = None
        self._consecutive_failures = 0
        self.cache: Dict[str, str] = self._load_cache()
        self.stats: Dict[str, Any] = {
            "provider": self.provider,
            "target": self.target,
            "requested": 0,
            "unique": 0,
            "translated": 0,
            "cached": 0,
            "skipped": 0,
            "failed": 0,
            "tag_hits": 0,
        }

    # ---------------------------------------------------------------- 缓存
    def _load_cache(self) -> Dict[str, str]:
        try:
            with open(self.cache_path, "r", encoding="utf-8") as fp:
                data = json.load(fp)
            if isinstance(data, dict):
                return {
                    str(k): str(v)
                    for k, v in data.items()
                    if isinstance(k, str) and isinstance(v, str) and v.strip()
                }
        except Exception:
            pass
        return {}

    def _save_cache(self) -> None:
        try:
            parent = os.path.dirname(os.path.abspath(self.cache_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = self.cache_path + ".tmp"
            items = list(self.cache.items())[-5000:]
            with open(tmp, "w", encoding="utf-8") as fp:
                json.dump(dict(items), fp, ensure_ascii=False, indent=0)
            os.replace(tmp, self.cache_path)
        except Exception:
            pass

    def _cache_key(self, text: str) -> str:
        return "%s|%s|%s|%s" % (
            self.resolved_provider, self.target, self.source, text)

    # ---------------------------------------------------------------- provider
    @property
    def resolved_provider(self) -> str:
        if self._resolved_provider is None:
            self._resolved_provider = self._resolve_provider()
        return self._resolved_provider

    def _resolve_provider(self) -> str:
        if self.provider in ("off", "none", ""):
            return "off"
        if self.provider != "auto":
            return self.provider
        # 自动模式：离线优先，其次本地模型，最后才走在线库。
        if self._argos_ready():
            return "argos"
        if self._ollama_alive():
            return "ollama"
        try:
            import translators  # noqa: F401
            return "translators"
        except Exception:
            return "off"

    def _argos_ready(self) -> bool:
        try:
            from argostranslate import translate as argos_translate
            langs = argos_translate.get_installed_languages()
            codes = {str(getattr(lang, "code", "")).lower() for lang in langs}
            return self.target in codes and len(codes) >= 2
        except Exception:
            return False

    def _ollama_alive(self) -> bool:
        endpoint = self.endpoint or os.getenv(
            "MC_OSM_OLLAMA_URL", "http://127.0.0.1:11434")
        try:
            req = urllib.request.Request(
                endpoint.rstrip("/") + "/api/tags",
                headers={"User-Agent": "MC-OSM-Generator/2.1.5"},
            )
            with urllib.request.urlopen(req, timeout=min(2.0, self.timeout)) as resp:
                return 200 <= int(getattr(resp, "status", 200)) < 300
        except Exception:
            return False

    def _post_json(self, url: str, payload: Mapping[str, Any],
                   headers: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        merged = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "MC-OSM-Generator/2.1.5",
        }
        if headers:
            merged.update(dict(headers))
        req = urllib.request.Request(url, data=body, headers=merged, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise RuntimeError("翻译服务返回的不是 JSON 对象")
        return data

    def _prompt(self, text: str) -> str:
        label = TARGET_LABELS.get(self.target, self.target)
        return (
            "You are a precise translation engine for OpenStreetMap place and "
            "building names. Translate the user text into %s. Output only the "
            "translation, no quotes, no explanation. Keep numbers, brands and "
            "acronyms unchanged when appropriate.\n\n%s" % (label, text)
        )

    def _translate_argos(self, text: str) -> str:
        from argostranslate import translate as argos_translate
        langs = argos_translate.get_installed_languages()
        target_lang = next(
            (lang for lang in langs if str(getattr(lang, "code", "")).lower() == self.target),
            None,
        )
        if target_lang is None:
            raise RuntimeError("Argos 未安装目标语言包：%s" % self.target)
        source_code = self.source if self.source not in ("", "auto") else _guess_source(text)
        source_lang = next(
            (lang for lang in langs if str(getattr(lang, "code", "")).lower() == source_code),
            None,
        )
        if source_lang is None:
            raise RuntimeError("Argos 未安装源语言包：%s" % source_code)
        pair = source_lang.get_translation(target_lang)
        if pair is None:
            raise RuntimeError("Argos 缺少语言对：%s -> %s" % (source_code, self.target))
        return _clean(pair.translate(text))

    def _translate_translators(self, text: str) -> str:
        import translators as ts
        source = self.source if self.source not in ("", "auto") else "auto"
        result = ts.translate_text(
            text,
            translator=self.engine or "bing",
            from_language=source,
            to_language=self.target,
        )
        return _clean(result)

    def _translate_ollama(self, text: str) -> str:
        endpoint = self.endpoint or os.getenv(
            "MC_OSM_OLLAMA_URL", "http://127.0.0.1:11434")
        model = self.model or os.getenv("MC_OSM_OLLAMA_MODEL", "qwen2.5:7b")
        data = self._post_json(
            endpoint.rstrip("/") + "/api/generate",
            {
                "model": model,
                "prompt": self._prompt(text),
                "stream": False,
                "options": {"temperature": 0},
            },
        )
        return _clean(data.get("response", ""))

    def _translate_openai(self, text: str) -> str:
        endpoint = self.endpoint or os.getenv(
            "MC_OSM_TRANSLATE_BASE_URL", "http://127.0.0.1:8000/v1")
        model = self.model or os.getenv("MC_OSM_TRANSLATE_MODEL", "")
        if not model:
            raise RuntimeError("OpenAI 兼容翻译需要指定模型（--translate-model）")
        headers = {}
        if self.api_key:
            headers["Authorization"] = "Bearer %s" % self.api_key
        data = self._post_json(
            endpoint.rstrip("/") + "/chat/completions",
            {
                "model": model,
                "messages": [
                    {"role": "system", "content": self._prompt("")},
                    {"role": "user", "content": text},
                ],
                "temperature": 0,
                "max_tokens": 128,
            },
            headers=headers,
        )
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError("OpenAI 兼容接口没有返回 choices")
        message = (choices[0] or {}).get("message") or {}
        return _clean(message.get("content", ""))

    def _translate_libretranslate(self, text: str) -> str:
        endpoint = self.endpoint or os.getenv(
            "MC_OSM_LIBRETRANSLATE_URL", "http://127.0.0.1:5000")
        data = self._post_json(
            endpoint.rstrip("/") + "/translate",
            {
                "q": text,
                "source": self.source if self.source not in ("", "auto") else "auto",
                "target": self.target,
                "format": "text",
            },
        )
        return _clean(data.get("translatedText", ""))

    def _translate_one(self, text: str) -> str:
        provider = self.resolved_provider
        if provider == "off":
            return ""
        if self.min_interval > 0:
            wait = self.min_interval - (time.time() - self._last_request)
            if wait > 0:
                time.sleep(wait)
            self._last_request = time.time()
        if provider == "argos":
            return self._translate_argos(text)
        if provider == "translators":
            return self._translate_translators(text)
        if provider == "ollama":
            return self._translate_ollama(text)
        if provider == "openai":
            return self._translate_openai(text)
        if provider == "libretranslate":
            return self._translate_libretranslate(text)
        raise RuntimeError("未知翻译 provider：%s" % provider)

    # ---------------------------------------------------------------- 批量入口
    def translate_many(self, texts: Sequence[str], emit: Any = None) -> Dict[str, str]:
        """
        翻译一组名称，返回 {原文: 译文}。
        任何单条失败都会保留原文；连续失败 3 次后停止本轮，避免卡住整次生成。
        """
        raw = [_clean(text) for text in (texts or [])]
        self.stats["requested"] += len(raw)
        unique: List[str] = []
        seen = set()
        for text in raw:
            if not text or text in seen:
                continue
            seen.add(text)
            if not needs_translation(text, self.target):
                self.stats["skipped"] += 1
                continue
            unique.append(text)

        self.stats["unique"] += len(unique)
        unique = unique[: self.max_items]
        if not unique:
            return {}

        provider = self.resolved_provider
        self.stats["provider"] = provider
        if provider == "off":
            if emit:
                emit("[!] 翻译已开启，但没有可用的翻译器；告示牌保留原文")
            self.stats["skipped"] += len(unique)
            return {}

        if emit:
            emit("[>] 翻译告示牌：%d 个名称 → %s（%s）" % (
                len(unique), TARGET_LABELS.get(self.target, self.target),
                PROVIDER_LABELS.get(provider, provider)))

        result: Dict[str, str] = {}
        for index, text in enumerate(unique, 1):
            key = self._cache_key(text)
            cached = self.cache.get(key, "")
            if cached:
                result[text] = cached
                self.stats["cached"] += 1
                continue
            try:
                translated = _clean(self._translate_one(text))
                if not translated:
                    raise RuntimeError("翻译结果为空")
                if translated == text:
                    self.stats["skipped"] += 1
                    continue
                result[text] = translated
                self.cache[key] = translated
                self.stats["translated"] += 1
                self._consecutive_failures = 0
            except Exception as exc:
                self.stats["failed"] += 1
                self._consecutive_failures += 1
                if emit and self._consecutive_failures <= 3:
                    emit("[!] 翻译失败：%s（%s）" % (text[:30], str(exc)[:100]))
                if self._consecutive_failures >= 3:
                    if emit:
                        emit("[!] 连续翻译失败，停止本轮翻译；其余告示牌保留原文")
                    break
            if emit and index % 10 == 0:
                emit("[>] 翻译进度 %d/%d" % (index, len(unique)))

        self._save_cache()
        if emit:
            emit("[+] 翻译完成：成功 %d，缓存 %d，跳过 %d，失败 %d" % (
                self.stats["translated"], self.stats["cached"],
                self.stats["skipped"], self.stats["failed"]))
        return result


def translate_buildings(
    items: Sequence[Mapping[str, Any]],
    translator: Translator,
    emit: Any = None,
) -> Tuple[List[Mapping[str, Any]], Dict[str, Any]]:
    """给建筑条目的 name 补上目标语言；优先用 OSM 多语言标签。"""
    items = list(items or [])
    target = translator.target
    candidates: List[str] = []
    originals: Dict[int, str] = {}
    tag_hits = 0

    for idx, item in enumerate(items):
        tags = item.get("tags") or {}
        name = _clean(item.get("name"))
        tag_name, tag_key = preferred_name(tags, target)
        if tag_name:
            if name and tag_name != name:
                item["name_original"] = name
            item["name"] = tag_name
            item["name_source"] = "osm:%s" % tag_key
            tag_hits += 1
            continue
        if name:
            originals[idx] = name
            candidates.append(name)

    mapping = translator.translate_many(candidates, emit=emit)
    translated = 0
    for idx, name in originals.items():
        new_name = mapping.get(name, "")
        if new_name and new_name != name:
            items[idx]["name_original"] = name
            items[idx]["name"] = new_name
            items[idx]["name_source"] = "machine"
            translated += 1

    stats = dict(translator.stats)
    stats["tag_hits"] = tag_hits
    stats["building_names"] = len(originals) + tag_hits
    stats["building_translated"] = translated
    return items, stats


def translate_subway(
    subway: Mapping[str, Any],
    translator: Translator,
    emit: Any = None,
) -> Dict[str, Any]:
    """给地铁站名补目标语言；只改 station 的 name，不动线路几何。"""
    stations = list((subway or {}).get("stations") or [])
    if not stations:
        return dict(translator.stats)
    target = translator.target
    candidates: List[str] = []
    originals: Dict[int, str] = {}
    tag_hits = 0

    for idx, station in enumerate(stations):
        tags = station.get("tags") or {}
        name = _clean(station.get("name"))
        tag_name, tag_key = preferred_name(tags, target)
        if tag_name:
            if name and tag_name != name:
                station["name_original"] = name
            station["name"] = tag_name
            station["name_source"] = "osm:%s" % tag_key
            tag_hits += 1
            continue
        if name and name != "地铁站":
            originals[idx] = name
            candidates.append(name)

    mapping = translator.translate_many(candidates, emit=emit)
    translated = 0
    for idx, name in originals.items():
        new_name = mapping.get(name, "")
        if new_name and new_name != name:
            stations[idx]["name_original"] = name
            stations[idx]["name"] = new_name
            stations[idx]["name_source"] = "machine"
            translated += 1

    stats = dict(translator.stats)
    stats["tag_hits"] = tag_hits
    stats["station_names"] = len(originals) + tag_hits
    stats["station_translated"] = translated
    return stats


def describe_provider(provider: str) -> str:
    return PROVIDER_LABELS.get((provider or "off").strip().lower(), provider)


__all__ = [
    "TARGET_LABELS",
    "PROVIDER_LABELS",
    "Translator",
    "normalize_target",
    "needs_translation",
    "preferred_name",
    "translate_buildings",
    "translate_subway",
    "describe_provider",
]
