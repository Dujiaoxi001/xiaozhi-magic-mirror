"""新闻 RSS 聚合：科技 / 国际局势 / 民生政策。

仅用 aiohttp + 标准库 xml，不引入 feedparser 等新依赖。
缓存 15 分钟；单源失败不影响其它源。
"""
from __future__ import annotations

import asyncio
import datetime
import email.utils
import logging
import re
import xml.etree.ElementTree as ET
from typing import Any, Dict, List

import aiohttp

logger = logging.getLogger("webpanel.news")

SOURCES: List[Dict[str, str]] = [
    {"category": "科技", "name": "IT之家", "url": "https://www.ithome.com/rss/"},
    {"category": "科技", "name": "少数派", "url": "https://sspai.com/feed"},
    {"category": "国际", "name": "中新网", "url": "https://www.chinanews.com.cn/rss/scroll-news.xml"},
    {"category": "国际", "name": "人民网国际", "url": "http://www.people.com.cn/rss/world.xml"},
    {"category": "政策", "name": "新华网财经", "url": "http://www.xinhuanet.com/fortune/news_fortune.xml"},
    {"category": "政策", "name": "人民网社会", "url": "http://www.people.com.cn/rss/society.xml"},
]

_MAX_PER_SOURCE = 4
_CACHE: Dict[str, Any] = {"items": [], "updated": 0.0}
_CACHE_TTL = 15 * 60


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\u3000", " ")).strip()


def _parse_date(raw: str) -> float:
    if not raw:
        return 0.0
    try:
        return email.utils.parsedate_to_datetime(raw).timestamp()
    except Exception:
        pass
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.datetime.strptime(raw.strip(), fmt).timestamp()
        except Exception:
            pass
    return 0.0


_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
_ATOM = "{http://www.w3.org/2005/Atom}"


async def _fetch_one(session: aiohttp.ClientSession, src: Dict[str, str]) -> List[Dict[str, str]]:
    try:
        async with session.get(
            src["url"],
            timeout=aiohttp.ClientTimeout(total=8),
            headers={"User-Agent": _UA},
        ) as resp:
            raw = await resp.read()
        root = ET.fromstring(raw)
        items: List[Dict[str, Any]] = []
        entries = root.findall(".//item")
        if not entries:
            entries = root.findall(f".//{_ATOM}entry")
        for entry in entries[:_MAX_PER_SOURCE]:
            title = _clean(entry.findtext("title") or entry.findtext(f"{_ATOM}title"))
            link = (entry.findtext("link") or entry.findtext(f"{_ATOM}link") or "").strip()
            ts = _parse_date(
                entry.findtext("pubDate")
                or entry.findtext("date")
                or entry.findtext(f"{_ATOM}updated")
                or entry.findtext(f"{_ATOM}published")
                or ""
            )
            if title:
                items.append(
                    {
                        "title": title,
                        "source": src["name"],
                        "category": src["category"],
                        "link": link,
                        "ts": ts,
                    }
                )
        return items
    except Exception as e:
        logger.warning("news source %s failed: %s", src["name"], e)
        return []


async def fetch_news(force: bool = False) -> Dict[str, Any]:
    now = datetime.datetime.now().timestamp()
    if not force and _CACHE["items"] and now - _CACHE["updated"] < _CACHE_TTL:
        return _CACHE

    async with aiohttp.ClientSession() as session:
        groups = await asyncio.gather(*[_fetch_one(session, s) for s in SOURCES])

    items: List[Dict[str, Any]] = []
    seen = set()
    by_cat: Dict[str, List[Dict[str, Any]]] = {"科技": [], "国际": [], "政策": []}
    for group in groups:
        for it in group:
            if it["title"] in seen:
                continue
            seen.add(it["title"])
            bucket = by_cat.get(it["category"])
            if bucket is not None:
                bucket.append(it)

    # 按分类均衡取样：每类各取几条，避免单一新源占满整屏
    for cat in ("科技", "国际", "政策"):
        bucket = sorted(by_cat[cat], key=lambda x: x["ts"], reverse=True)
        items.extend(bucket[:3])

    _CACHE["items"] = items[:9]
    _CACHE["updated"] = now
    return _CACHE
