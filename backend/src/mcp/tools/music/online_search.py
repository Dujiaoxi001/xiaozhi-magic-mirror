"""在线搜歌（酷我 / 酷狗 → 直链 API 模板地址）."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from urllib.parse import quote

import requests

from src.logging import get_logger

from .config import DEFAULT_SEARCH_URL

logger = get_logger()

# 网易云通道：pycloudmusic 异步库；未安装时该通道静默停用，不影响其他源
try:
    from pycloudmusic.ahttp import _post as _wy_post

    _WY_AVAILABLE = True
except Exception:  # pragma: no cover - 依赖缺失兜底
    _wy_post = None
    _WY_AVAILABLE = False

# 搜索本身通常 0.2~0.3s；超时要短，避免拖住语音会话
_SEARCH_TIMEOUT: tuple[float, float] = (2.0, 4.0)


@dataclass
class SearchHit:
    song_id: str
    display_name: str
    duration: float
    # 交给 downloader.resolve 的模板 URL，不是最终 CDN
    api_url: str
    artist: str = ""
    album: str = ""
    # 封面图直链，缺字段时为空，前端回退唱片圆盘
    cover: str = ""
    # 来源平台标识：kw 酷我 / kg 酷狗；raw_id 为平台原始标识（hash/mid）
    source: str = "kw"
    raw_id: str = ""
    # 酷狗专用：AlbumID / Audioid，供本地 KuGouMusicApi /song/url 取直链
    album_id: str = ""
    audio_id: str = ""


def _parse_hit(item: dict, config: dict) -> SearchHit | None:
    music_rid = str(item.get("MUSICRID", ""))
    song_id = music_rid.replace("MUSIC_", "") if music_rid else ""
    if not song_id:
        return None

    title = str(item.get("SONGNAME", "")).strip()
    artist = str(item.get("ARTIST", "")).strip()
    album = str(item.get("ALBUM", "")).strip()

    display_name = title
    if artist:
        display_name = f"{title} - {artist}"
        if album:
            display_name += f" ({album})"

    duration = 0.0
    duration_str = item.get("DURATION", "")
    if duration_str:
        try:
            duration = float(duration_str)
        except (ValueError, TypeError):
            pass

    quality = config.get("DEFAULT_BR") or "320k"
    url_api = (config.get("URL_API") or "").rstrip("/")
    api_url = f"{url_api}/url/kw/{song_id}/{quality}"

    cover = str(item.get("hts_MVPIC", "")).strip()

    return SearchHit(
        song_id=song_id,
        display_name=display_name,
        duration=duration,
        api_url=api_url,
        artist=artist,
        album=album,
        cover=cover,
        source="kw",
        raw_id=song_id,
    )


async def search_songs(song_name: str, config: dict) -> list[SearchHit]:
    """搜歌，返回候选列表（按搜索顺序）；无结果返回空列表。

    原唱热门多为付费，需要由下载器遍历候选、跳过付费曲目，挑第一首可试听的。
    """
    try:
        keyword_encoded = quote(song_name)
        limit = int(config.get("SEARCH_LIMIT") or 20)
        base = (config.get("SEARCH_URL") or "").strip() or DEFAULT_SEARCH_URL
        if "://" not in base:
            logger.warning(f"搜索 API 无效 ({base!r})，改用默认酷我地址")
            base = DEFAULT_SEARCH_URL

        search_url = (
            f"{base}"
            f"?client=kt&all={keyword_encoded}&pn=0&rn={limit}"
            f"&uid=794762570&ver=kwplayer_ar_9.2.2.1&vipver=1"
            f"&show_copyright_off=1&newver=1&ft=music&cluster=0"
            f"&strategy=2012&encoding=utf8&rformat=json&vermerge=1"
            f"&mobi=1&issubtitle=1"
        )

        logger.info(f"搜索歌曲: {song_name} | {base}")

        response = None
        for attempt in range(2):
            try:
                response = await asyncio.to_thread(
                    requests.get,
                    search_url,
                    headers=config.get("HEADERS") or {},
                    timeout=_SEARCH_TIMEOUT,
                )
                response.raise_for_status()
                break
            except requests.exceptions.Timeout:
                if attempt < 1:
                    logger.warning("搜索超时，重试一次")
                    continue
                logger.error(f"搜索歌曲超时，已重试 1 次: {song_name}")
                return []

        if response is None:
            return []

        data = response.json()
        results = data.get("abslist", [])
        if not results:
            logger.warning(f"未找到歌曲: {song_name}")
            return []

        hits: list[SearchHit] = []
        for item in results:
            hit = _parse_hit(item, config)
            if hit and hit not in hits:
                hits.append(hit)

        logger.info(f"在线搜索到 {len(hits)} 个候选: {song_name}")
        return hits

    except Exception as e:
        logger.error(f"搜索歌曲失败: {e}", exc_info=True)
        return []


async def search_song(song_name: str, config: dict) -> SearchHit | None:
    """搜一首歌；失败返回 None（兼容旧调用，取候选第一条）."""
    hits = await search_songs(song_name, config)
    return hits[0] if hits else None


# ---------------------------------------------------------------------------
# 酷狗通道
# ---------------------------------------------------------------------------

def _kg_norm(text: str) -> str:
    """标题/歌手归一化，用于跨源去重."""
    return "".join((text or "").lower().split()).replace("(", "").replace(")", "")


def _parse_kg_hit(item: dict, config: dict, url_api: str) -> SearchHit | None:
    hashv = str(item.get("FileHash") or item.get("HQFileHash") or "").strip()
    if not hashv:
        return None

    title = str(item.get("OriSongName") or item.get("SongName") or "").strip()
    artist = str(item.get("SingerName") or "").strip()
    album = str(item.get("AlbumName") or "").strip()
    album_id = str(item.get("AlbumID") or "").strip()
    audio_id = str(item.get("Audioid") or item.get("ID") or "").strip()
    sid = audio_id or str(item.get("SongID") or hashv)

    display_name = title
    if artist:
        display_name = f"{title} - {artist}"

    duration = 0.0
    for f in ("HQDuration", "Duration"):
        v = item.get(f)
        if v:
            try:
                duration = float(v)
                break
            except (ValueError, TypeError):
                pass

    api_url = f"{url_api.rstrip('/')}/song/url?hash={hashv}"
    cover = str(item.get("AlbumImage") or item.get("Image") or "").strip()

    return SearchHit(
        song_id=sid,
        display_name=display_name,
        duration=duration,
        api_url=api_url,
        artist=artist,
        album=album,
        cover=cover,
        source="kg",
        raw_id=hashv,
        album_id=album_id,
        audio_id=audio_id,
    )


async def search_kugou(song_name: str, config: dict) -> list[SearchHit]:
    """酷狗搜索；无结果或失败返回空列表."""
    try:
        keyword_encoded = quote(song_name)
        limit = int(config.get("SEARCH_LIMIT") or 12)
        base = (config.get("KG_SEARCH_URL") or "").strip()
        if "://" not in base:
            logger.warning(f"酷狗搜索 API 无效 ({base!r})，跳过酷狗")
            return []

        search_url = f"{base}?keyword={keyword_encoded}&page=1&pagesize={limit}"
        headers = dict(config.get("HEADERS") or {})
        headers["Referer"] = "https://www.kugou.com/"

        logger.info(f"酷狗搜索: {song_name} | {base}")
        response = await asyncio.to_thread(
            requests.get, search_url, headers=headers, timeout=_SEARCH_TIMEOUT
        )
        response.raise_for_status()
        data = response.json()
        results = data.get("data", {}).get("lists", [])
        if not results:
            logger.warning(f"酷狗未找到歌曲: {song_name}")
            return []

        url_api = (config.get("URL_API_KG") or config.get("URL_API") or "").rstrip("/")
        hits: list[SearchHit] = []
        for item in results:
            hit = _parse_kg_hit(item, config, url_api)
            if hit and hit not in hits:
                hits.append(hit)

        logger.info(f"酷狗搜索到 {len(hits)} 个候选: {song_name}")
        return hits

    except Exception as e:
        logger.error(f"酷狗搜索失败: {e}", exc_info=True)
        return []


# ---------------------------------------------------------------------------
# 网易云通道
# ---------------------------------------------------------------------------

def _parse_wy_hit(item: dict, config: dict) -> SearchHit | None:
    sid = str(item.get("id") or "").strip()
    if not sid:
        return None

    title = str(item.get("name") or "").strip()
    alia = " ".join(item.get("alia") or [])
    artists = "/".join(a.get("name", "") for a in item.get("ar") or [])
    album = str((item.get("al") or {}).get("name") or "").strip()
    cover = str((item.get("al") or {}).get("picUrl") or "").strip()

    display_name = title
    if artists:
        display_name = f"{title} - {artists}"
    if alia:
        display_name += f" ({alia})"

    duration = 0.0
    dt = item.get("dt")
    if dt:
        try:
            duration = float(dt) / 1000.0
        except (ValueError, TypeError):
            pass

    return SearchHit(
        song_id=sid,
        display_name=display_name,
        duration=duration,
        api_url=f"wy://{sid}",
        artist=artists,
        album=album,
        cover=cover,
        source="wy",
        raw_id=sid,
    )


async def search_netease(song_name: str, config: dict) -> list[SearchHit]:
    """网易云搜索；无结果/失败/库缺失返回空列表。"""
    if not _WY_AVAILABLE:
        logger.warning("pycloudmusic 未安装，跳过网易云通道")
        return []
    try:
        limit = int(config.get("SEARCH_LIMIT") or 12)
        logger.info(f"网易云搜索: {song_name}")
        data = await _wy_post("/api/cloudsearch/pc", {
            "s": song_name, "type": "1", "limit": limit, "offset": 0, "total": True,
        })
        songs = (data.get("result") or {}).get("songs") or []
        if not songs:
            logger.warning(f"网易云未找到歌曲: {song_name}")
            return []

        hits: list[SearchHit] = []
        for item in songs:
            hit = _parse_wy_hit(item, config)
            if hit and hit not in hits:
                hits.append(hit)
        logger.info(f"网易云搜索到 {len(hits)} 个候选: {song_name}")
        return hits
    except Exception as e:
        logger.error(f"网易云搜索失败: {e}", exc_info=True)
        return []


# 非原唱/演奏改编版本的标记词；命中则降权排后（不硬删，留作兜底）
_NON_ORIG_KEYWORDS = (
    "伴奏", "纯音乐", "钢琴", "吉他", "古筝", "二胡", "民乐", "萨克斯",
    "笛子", "口琴", "提琴", "instrumental", "轻音乐", "催眠", "放松",
    "助眠", "疗愈", "治愈", "remix", "dj", "电音", "翻唱", "童声",
    "合唱", "现场", "live", "演唱会", "demo", "试唱",
    "beat", "type beat", "rap beat", "纯伴奏", "哼唱",
)


def _query_tokens(query: str) -> list[str]:
    return [t for t in (query or "").lower().replace("&", " ").split() if len(t) >= 2]


def _hit_score(hit: SearchHit, query: str) -> float:
    """候选与点播词的匹配度打分；原唱/完整曲优先，演奏改编/片段降权."""
    text = f"{hit.display_name} {hit.artist} {hit.album}".lower()
    score = 0.0
    for kw in _NON_ORIG_KEYWORDS:
        if kw in text:
            score -= 5.0
    if 0 < hit.duration < 60:
        score -= 3.0
    elif hit.duration >= 120:
        score += 1.0
    for token in _query_tokens(query):
        if token in text:
            score += 1.5
    return score


async def search_all(song_name: str, config: dict) -> list[SearchHit]:
    """聚合启用通道的搜索结果，跨源按标题+歌手去重；网易云优先、酷狗次之、酷我保底."""
    channels = config.get("CHANNELS") or {"wy": True, "kg": True, "kw": True}
    per_source = 8

    def _dedup(hits: list[SearchHit]) -> list[SearchHit]:
        out: list[SearchHit] = []
        seen: set[str] = set()
        for h in hits:
            key = _kg_norm(h.display_name)
            if key and key not in seen:
                seen.add(key)
                out.append(h)
        return out

    wy_hits = await search_netease(song_name, config) if channels.get("wy", True) else []
    kg_hits = await search_kugou(song_name, config) if channels.get("kg", True) else []
    kw_hits = await search_songs(song_name, config) if channels.get("kw", True) else []
    wy_hits = _dedup(wy_hits)[:per_source]
    kg_hits = _dedup(kg_hits)[:per_source]
    kw_hits = _dedup(kw_hits)[:per_source]

    # 网易云候选在前；酷狗次之；酷我保底。再按匹配度排序：原唱完整曲前置，演奏改编/片段降权
    merged: list[SearchHit] = list(wy_hits) + list(kg_hits) + list(kw_hits)
    merged.sort(key=lambda h: _hit_score(h, song_name), reverse=True)
    return merged

