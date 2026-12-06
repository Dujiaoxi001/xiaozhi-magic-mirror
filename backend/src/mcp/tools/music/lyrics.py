"""歌词拉取、解析，以及按播放进度取当前句."""

from __future__ import annotations

import asyncio
import re
from typing import Any

import requests

from src.logging import get_logger

logger = get_logger()

_LRC_TIME_RE = re.compile(r"\[(\d{1,2}):(\d{2})(?:\.(\d{1,3}))?\]")

# (时间秒, 文本)
LyricLine = tuple[float, str]

# 过滤掉作词/作曲这类信息行
_METADATA_PREFIXES = (
    "作词",
    "作曲",
    "编曲",
    "制作",
    "演唱",
    "原唱",
    "翻唱",
)


def lyric_at(
    lyrics: list[LyricLine], current_time: float, *, lead: float = 0.5
) -> tuple[int, str] | None:
    """按当前播放时间找该显示哪句歌词.

    返回 (下标, 文本)；没有歌词返回 None。
    """
    if not lyrics:
        return None

    next_lyric_index = None
    for i, (time_sec, _) in enumerate(lyrics):
        if time_sec > current_time - lead:
            next_lyric_index = i
            break

    if next_lyric_index is not None and next_lyric_index > 0:
        idx = next_lyric_index - 1
    elif next_lyric_index is None:
        idx = len(lyrics) - 1
    else:
        idx = 0

    return idx, lyrics[idx][1]


def format_lyric_display(
    text: str, position: float, duration: float
) -> str:
    """返回 UI 上用的纯歌词行；时间戳不在镜面展示。"""
    return (text or "").strip()


def _fmt(seconds: float) -> str:
    minutes = int(seconds) // 60
    secs = int(seconds) % 60
    return f"{minutes:02d}:{secs:02d}"


def parse_kuwo_lrc_list(lrc_list: list[dict]) -> tuple[list[LyricLine], int]:
    """解析酷我返回的 lrclist.

    返回 (歌词列表, 被过滤的信息行数量).
    """
    lyrics: list[LyricLine] = []
    filtered = 0
    for item in lrc_list:
        time_str = item.get("time", "")
        text = (item.get("lineLyric") or "").strip()
        if not text or not time_str:
            continue
        try:
            time_sec = float(time_str)
        except (ValueError, TypeError):
            continue
        if text.startswith(_METADATA_PREFIXES):
            filtered += 1
            continue
        lyrics.append((time_sec, text))
    return lyrics, filtered


async def fetch_kuwo_lyrics(
    song_id: str,
    *,
    lyrics_url: str,
    headers: dict[str, Any] | None = None,
) -> list[LyricLine]:
    """从酷我接口拉歌词并解析."""
    try:
        logger.info(f"获取歌词: ID={song_id}")
        response = await asyncio.to_thread(
            requests.get,
            lyrics_url,
            params={"musicId": song_id},
            headers=headers or {},
            timeout=10,
        )
        response.raise_for_status()
        data = response.json()

        if data.get("status") != 200:
            logger.info("该歌曲暂无歌词")
            return []

        lrc_list = data.get("data", {}).get("lrclist", [])
        if not lrc_list:
            logger.warning("未获取到歌词数据")
            return []

        lyrics, filtered = parse_kuwo_lrc_list(lrc_list)
        logger.info(
            f"成功获取歌词，共 {len(lyrics)} 行（过滤 {filtered} 行元数据）"
        )
        return lyrics
    except Exception as e:
        logger.error(f"获取歌词失败: {e}", exc_info=True)
        return []


def parse_lrc_text(lrc_text: str) -> tuple[list[LyricLine], int]:
    """解析标准 LRC 文本（[mm:ss.xx] 文本），返回 (歌词列表, 被过滤信息行数)."""
    lyrics: list[LyricLine] = []
    filtered = 0
    for line in (lrc_text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        m = _LRC_TIME_RE.search(line)
        if not m:
            continue
        minutes = int(m.group(1))
        seconds = int(m.group(2))
        frac = m.group(3)
        time_sec = minutes * 60 + seconds
        if frac:
            time_sec += int(frac.ljust(3, "0")) / 1000.0
        text = line[m.end():].strip()
        if not text:
            continue
        if text.startswith(_METADATA_PREFIXES):
            filtered += 1
            continue
        lyrics.append((time_sec, text))
    lyrics.sort(key=lambda x: x[0])
    return lyrics, filtered


async def fetch_netease_lyrics(song_id: str) -> list[LyricLine]:
    """从网易云接口拉歌词并解析 LRC 文本。"""
    try:
        from pycloudmusic.ahttp import _post
    except Exception:
        logger.warning("pycloudmusic 未安装，跳过网易云歌词")
        return []
    try:
        logger.info(f"获取网易云歌词: ID={song_id}")
        data = await _post("/api/song/lyric", {
            "id": song_id, "lv": -1, "kv": -1, "tv": -1,
        })
        lrc = (data.get("lrc") or {}).get("lyric") or ""
        if not lrc:
            logger.info("该歌曲暂无网易云歌词")
            return []
        lyrics, filtered = parse_lrc_text(lrc)
        logger.info(
            f"成功获取网易云歌词，共 {len(lyrics)} 行（过滤 {filtered} 行元数据）"
        )
        return lyrics
    except Exception as e:
        logger.error(f"获取网易云歌词失败: {e}", exc_info=True)
        return []
