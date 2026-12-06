"""音乐播放会话（公开入口）.

组合：
- PlaybackEngine — 解码队列 / 启停暂停跳转
- MusicEventBridge — EventBus 绑定与状态/歌词发射

状态字段在 engine；本类只保留生产常用属性（is_playing / paused / current_song）。
"""

from __future__ import annotations

import asyncio
import random
import re as _re
import time
from pathlib import Path
from typing import Any

from src.audio_codecs.music_decoder import MusicDecoder
from src.logging import get_logger

from .bus import MusicEventBridge
from .cache import MusicCache
from .config import load_music_config
from .download import MusicDownloader
from .local_library import LocalLibrary
from .lyrics import fetch_kuwo_lyrics, fetch_netease_lyrics, format_lyric_display, lyric_at
from .online_search import search_all, search_songs
from .playback import PlaybackDeps, PlaybackEngine

logger = get_logger()

# 续播兜底用的宽松关键词：去掉括号注释、版本/翻唱后缀，尽量保留歌手或主题词
_LOOSE_SUFFIX = _re.compile(
    r"[\(（\[【][^\)）\]】]*[\)）\]】]|(翻唱|cover|粤语版|国语版|女声版|男声版|伴奏|纯音乐|片段|dj|remix|live|现场版).*$",
    _re.IGNORECASE,
)


def _loose_query(query: str) -> str:
    """把'周杰伦 稻香 (粤语版)'这类点播词收紧成主词，续播换歌时再试一次."""
    text = _LOOSE_SUFFIX.sub("", query or "").strip(" -_|")
    return text


class MusicPlayer:
    def __init__(self):
        self._config: dict | None = None
        self._cache = MusicCache()
        self._downloader = MusicDownloader(self._cache)
        self._library = LocalLibrary(self._cache)

        self.current_url = ""
        self.lyrics: list[tuple[float, str]] = []

        # 记录上一首来源，续播/切歌时延续同一音源，避免在线播完回落本地
        self._last_source: str = "local"  # "online" / "local"
        self._last_online_query: str = ""
        # 近期已播在线曲目标识（raw_id/song_id），续播时排除，避免同一首/翻唱来回循环
        self._recent_online_ids: list[str] = []
        self._ONLINE_RECENT_LIMIT = 20
        # 待播在线候选队列：播当前时提前补足并预解析队首直链，续播省去重复搜索/解析
        self._upcoming: list[Any] = []
        self._UPCOMING_TARGET = 4

        self._engine = PlaybackEngine(
            PlaybackDeps(
                cache=self._cache,
                downloader=self._downloader,
                library=self._library,
                hooks=self,
            )
        )
        self._bus = MusicEventBridge(self._engine, self)

        # 铃声单曲模式：播完不续播，并触发一次结束回调
        self._single_shot = False
        self.on_single_finished = None

        logger.debug("MusicPlayer 实例已创建")

    # ----- PlaybackEngine hooks -----

    def prepare_for_io(self) -> None:
        self.reload_config()
        self._cache.prepare()

    def is_speaking(self) -> bool:
        ctx = self._bus.plugin_ctx
        return bool(ctx and ctx.is_speaking())

    def format_time(self, seconds: float) -> str:
        return self._format_time(seconds)

    async def tick_lyrics(self) -> None:
        await self._tick_lyrics()

    async def emit_state_change(
        self,
        state: str,
        song_name: str | None = None,
        position: float | None = None,
    ) -> None:
        await self._bus.emit_state_change(state, song_name, position)

    async def emit_spectrum(self, bars: list) -> None:
        await self._bus.emit_spectrum(bars)

    async def on_playback_finished(self) -> None:
        """一首自然播完：自动随机续播下一首（用户主动 stop 不会走到这里）。"""
        # 铃声单曲模式：只回调一次，不自动续播
        if self._single_shot:
            self._single_shot = False
            cb = self.on_single_finished
            self.on_single_finished = None
            logger.info("铃声单曲播放完成，不续播")
            if cb is not None:
                try:
                    r = cb()
                    if asyncio.iscoroutine(r):
                        await r
                except Exception as e:
                    logger.error(f"铃声结束回调失败: {e}", exc_info=True)
            return
        try:
            await asyncio.sleep(0.5)
            # 防重入：等待期间若已被新播放接管，则不重复续播
            if self._engine.is_playing:
                return
            logger.info("单曲播完，自动续播下一首")
            await self._continue_next()
        except Exception as e:
            logger.error(f"自动续播失败: {e}", exc_info=True)

    # ----- 生产常用状态（扁平访问）-----

    @property
    def cache_dir(self) -> Path:
        return self._cache.root

    @property
    def temp_cache_dir(self) -> Path:
        return self._cache.temp_dir

    @property
    def is_playing(self) -> bool:
        return self._engine.is_playing

    @property
    def paused(self) -> bool:
        return self._engine.paused

    @property
    def current_song(self) -> str:
        return self._engine.current_song

    @property
    def config(self) -> dict:
        if self._config is None:
            self.reload_config()
        return self._config

    def reload_config(self) -> dict:
        self._config = load_music_config()
        self._downloader.set_config(self._config)
        logger.debug(
            "MusicPlayer 配置已加载: "
            f"搜索={self._config['SEARCH_URL']}, "
            f"直链={self._config['URL_API']}, "
            f"平台={self._config['DEFAULT_SOURCE']}"
        )
        return self._config

    # ----- 生命周期 / 播放委托 -----

    def set_event_bus(self, event_bus, plugin_ctx=None) -> None:
        self._bus.set_event_bus(event_bus, plugin_ctx)

    def detach(self) -> None:
        self._bus.detach()

    async def stop(self) -> dict:
        # 手动停止时退出铃声单曲模式，避免影响之后的正常播放
        self._single_shot = False
        self.on_single_finished = None
        return await self._engine.stop()

    async def pause(self, source: str = "manual") -> dict:
        return await self._engine.pause(source=source)

    async def resume(self) -> dict:
        return await self._engine.resume()

    async def seek(
        self,
        position: float | None = None,
        percent: float | None = None,
    ) -> dict:
        return await self._engine.seek(position=position, percent=percent)

    async def get_position(self):
        return await self._engine.get_position()

    async def get_progress(self):
        return await self._engine.get_progress()

    # ----- 搜歌 / 本地库 -----

    async def get_local_playlist(self, force_refresh: bool = False) -> dict:
        self.prepare_for_io()
        return self._library.get_playlist(force_refresh)

    async def search_local_music(self, query: str) -> dict:
        self.prepare_for_io()
        return self._library.search(query)

    async def play_local_song_by_id(self, file_id: str) -> dict:
        eng = self._engine
        try:
            self.prepare_for_io()
            resolved = self._library.resolve(file_id)
            if resolved is None:
                return {"status": "error", "message": f"本地文件不存在: {file_id}"}

            file_path, metadata = resolved
            eng.current_song = metadata.display_name()
            eng.song_id = file_id
            eng.total_duration = metadata.duration or 0
            eng.artist = metadata.artist or ""
            eng.album = metadata.album or ""
            eng.cover = ""
            self.current_url = str(file_path)
            self.lyrics = []

            # 标签已带时长就不再起 ffprobe 探测（省一次子进程，加快切歌）；
            # 仅当标签缺时长时才用 ffprobe 兜底。
            if eng.total_duration <= 0:
                duration = await MusicDecoder.get_duration(file_path)
                if duration > 0:
                    eng.total_duration = duration
                    logger.info(f"ffprobe 兜底获取时长: {duration:.2f}秒")
                else:
                    logger.warning("无法获取音频时长")

            success = await eng.start_playback(file_path)
            if success:
                self._last_source = "local"
                return {
                    "status": "success",
                    "message": f"正在播放: {eng.current_song}",
                    "song": eng.current_song,
                    "duration": self._format_time(eng.total_duration),
                    "total_seconds": eng.total_duration,
                }
            return {"status": "error", "message": "播放失败"}
        except Exception as e:
            logger.error(f"播放本地音乐失败: {e}", exc_info=True)
            return {"status": "error", "message": f"播放失败: {str(e)}"}

    async def play_local_song_once(self, file_id: str, on_finished=None) -> dict:
        """播放本地单曲，播完不续播，并回调 on_finished（用于闹钟铃声）。"""
        self._single_shot = True
        self.on_single_finished = on_finished
        result = await self.play_local_song_by_id(file_id)
        if result.get("status") != "success":
            self._single_shot = False
            self.on_single_finished = None
        return result

    async def play_next(self) -> dict:
        return await self._continue_next()

    async def play_prev(self) -> dict:
        return await self._continue_next()

    def _pick_random(self, exclude_id: str | None = None):
        """从本地曲库随机挑一首，尽量避开当前正在播的。"""
        playlist = self._library.scan()
        if not playlist:
            return None
        candidates = [m for m in playlist if m.file_id != exclude_id]
        if not candidates:
            candidates = playlist
        return random.choice(candidates)

    async def play_random_local(self) -> dict:
        """无明确歌名时：本地曲库随机播一首。"""
        target = self._pick_random(self._engine.song_id)
        if target is None:
            return {"status": "info", "message": "本地曲库没有歌曲"}
        return await self.play_local_song_by_id(target.file_id)

    @staticmethod
    def _online_hit_key(hit: Any) -> str:
        return str(getattr(hit, "raw_id", "") or getattr(hit, "song_id", ""))

    def _mark_online_played(self, hit: Any) -> None:
        """记录已播在线曲目，供续播去重；只保留最近 N 首."""
        key = self._online_hit_key(hit)
        if not key:
            return
        if key in self._recent_online_ids:
            self._recent_online_ids.remove(key)
        self._recent_online_ids.append(key)
        if len(self._recent_online_ids) > self._ONLINE_RECENT_LIMIT:
            self._recent_online_ids.pop(0)

    def _upcoming_keys(self) -> set[str]:
        return {self._online_hit_key(h) for h in self._upcoming}

    def _queue_remaining(self, hits: list[Any], exclude: Any | None = None) -> None:
        """把本轮搜索未选中的候选补进待播队列（去重、去已播）。"""
        excl = self._online_hit_key(exclude) if exclude is not None else ""
        keys = self._upcoming_keys()
        played = set(self._recent_online_ids)
        for h in hits:
            k = self._online_hit_key(h)
            if not k or k == excl or k in keys or k in played:
                continue
            self._upcoming.append(h)
            keys.add(k)

    async def _prime_first_upcoming(self) -> None:
        """提前解析队首候选直链（有时效，只备第一首）；失败静默，续播时现解析."""
        if not self._upcoming:
            return
        head = self._upcoming[0]
        if getattr(head, "_pre_url", None):
            return
        try:
            url, _, _ = await self._downloader.resolve_hits([head])
        except Exception as e:
            logger.warning(f"预解析待播直链失败: {e}")
            return
        if url:
            head._pre_url = url

    async def _refill_upcoming(self, query: str) -> None:
        """后台补足待播队列到目标数量，并预解析队首直链；任何失败都不影响在播曲目."""
        if not query:
            return
        try:
            played = set(self._recent_online_ids)
            played.add(self._engine.song_id)
            keys = self._upcoming_keys() | played
            hits = await search_all(query, self.config)
            for h in hits:
                if len(self._upcoming) >= self._UPCOMING_TARGET:
                    break
                k = self._online_hit_key(h)
                if k and k not in keys:
                    self._upcoming.append(h)
                    keys.add(k)
            await self._prime_first_upcoming()
        except Exception as e:
            logger.warning(f"补足待播队列失败: {e}")

    async def _start_online(self, hit: Any, media_url: str, query: str | None = None) -> dict:
        """统一的在线起播流程：写入引擎状态 → 起流 → 记录已播/来源/续播关键词."""
        eng = self._engine
        eng.current_song = hit.display_name
        eng.song_id = hit.song_id
        eng.total_duration = hit.duration
        eng.artist = getattr(hit, "artist", "") or ""
        eng.album = getattr(hit, "album", "") or ""
        eng.cover = getattr(hit, "cover", "") or ""
        self.current_url = media_url
        await self._fetch_lyrics(
            hit.song_id, source=getattr(hit, "source", "kw")
        )

        success = await eng.play_url(hit.api_url, pre_resolved_url=media_url)
        if success:
            self._mark_online_played(hit)
            self._last_source = "online"
            if query is not None:
                self._last_online_query = query
            return {
                "status": "success",
                "message": f"正在播放(在线): {eng.current_song}",
                "song": eng.current_song,
                "duration": self._format_time(eng.total_duration),
                "total_seconds": eng.total_duration,
            }

        detail = self._downloader.last_error or "未知原因"
        return {"status": "error", "message": f"在线播放失败: {detail}"}

    async def _play_from_upcoming(self) -> dict:
        """优先从待播队列取一首起播；带预解析直链直接用，失效再现解析/跳下一首."""
        if not self._upcoming:
            return {"status": "error", "message": "待播队列为空"}
        played = set(self._recent_online_ids)
        while self._upcoming:
            hit = self._upcoming.pop(0)
            if self._online_hit_key(hit) in played:
                continue
            pre = getattr(hit, "_pre_url", None)
            if pre:
                media_url, chosen = pre, hit
            else:
                media_url, chosen, _reason = await self._downloader.resolve_hits([hit])
            if not media_url or chosen is None:
                continue
            result = await self._start_online(chosen, media_url)
            if result.get("status") == "success":
                # 起播成功后后台补足队列并预解析下一首
                asyncio.create_task(self._refill_upcoming(self._last_online_query))
                return result
        return {"status": "error", "message": "待播候选均不可用"}

    async def _continue_next(self) -> dict:
        """续播/切歌：延续上一首音源。

        上一首是在线 → 用同一关键词/类型再搜一首未播过的在线；在线确实无可用再回本地随机。
        上一首是本地 → 维持本地随机（现状）。
        """
        if self._last_source == "online" and self._last_online_query:
            # 先吃待播队列（已提前解析直链，省去搜索+解析等待）
            online = await self._play_from_upcoming()
            if online.get("status") == "success":
                return online
            online = await self._play_online(self._last_online_query)
            if online.get("status") == "success":
                return online
            # 宽松关键词再试一次（去掉版本/翻唱后缀），避免候选耗尽就掉回本地
            loose = _loose_query(self._last_online_query)
            if loose and loose != self._last_online_query:
                online2 = await self._play_online(loose)
                if online2.get("status") == "success":
                    return online2
            logger.info(f"在线续播失败，回退本地随机: {online.get('message')}")
        return await self.play_random_local()


    async def play_online_by_hit(self, hit: dict) -> dict:
        """按在线候选（搜索结果中的某一条）精确播放（手机端选播）。"""
        self.prepare_for_io()
        from .online_search import SearchHit

        song_id = str(hit.get("song_id") or hit.get("id") or "")
        display_name = hit.get("display_name") or hit.get("title") or song_id
        duration = float(hit.get("duration") or 0)
        api_url = hit.get("api_url") or ""
        artist = str(hit.get("artist") or "")
        album = str(hit.get("album") or "")
        cover = str(hit.get("cover") or "")
        source = str(hit.get("channel") or hit.get("source") or "kw")
        raw_id = str(hit.get("raw_id") or song_id)
        album_id = str(hit.get("album_id") or "")
        audio_id = str(hit.get("audio_id") or "")
        if not song_id:
            return {"status": "error", "message": "缺少候选歌曲 id"}
        h = SearchHit(
            song_id=song_id, display_name=display_name, duration=duration,
            api_url=api_url, artist=artist, album=album, cover=cover,
            source=source, raw_id=raw_id, album_id=album_id, audio_id=audio_id,
        )
        media_url, chosen, reason = await self._downloader.resolve_hits([h])
        if not media_url or chosen is None:
            return {"status": "error", "message": f"在线解析失败: {reason or '无可用音源'}"}
        # 续播延续同一歌手；没有歌手时用标题主词，避免按单曲名反复命中同一版本
        query = chosen.artist or _loose_query(chosen.display_name)
        result = await self._start_online(chosen, media_url, query=query)
        if result.get("status") == "success":
            asyncio.create_task(self._refill_upcoming(query))
        return result

    async def _play_online(self, song_name: str) -> dict:
        """纯在线：搜歌 → 遍历候选解析直链（跳过付费）→ 起播。不做本地兜底."""
        self.prepare_for_io()
        hits = await search_all(song_name, self.config)
        # 续播时避开当前这首 + 近期已播在线曲目，避免同一首/翻唱来回循环
        played = set(self._recent_online_ids)
        played.add(self._engine.song_id)
        hits = [h for h in hits if self._online_hit_key(h) not in played]
        if not hits:
            return {"status": "error", "message": f"在线未找到未播放过的歌曲: {song_name}"}

        media_url, hit, reason = await self._downloader.resolve_hits(hits)
        if not media_url or hit is None:
            return {"status": "error", "message": f"在线解析失败: {reason or '无可用音源'}"}

        # 未选中的候选补进待播队列，续播时直接取用
        self._queue_remaining(hits, exclude=hit)
        result = await self._start_online(hit, media_url, query=song_name)
        if result.get("status") == "success":
            asyncio.create_task(self._refill_upcoming(song_name))
        return result

    async def search_and_play(self, song_name: str) -> dict:
        try:
            return await self._play_online(song_name)
        except Exception as e:
            logger.error(f"搜索播放失败: {e}", exc_info=True)
            return {"status": "error", "message": f"操作失败: {str(e)}"}

    async def play_online_then_local(self, song_name: str) -> dict:
        """点播：本地精确命中直接播（不联网）；没命中才走在线，在线失败再本地兜底.

        在线链路已有 6s 总预算与第三方接口熔断，不会再卡住语音会话。
        """
        # 1) 本地曲库命中：毫秒级起播，完全不碰网络
        local = await self.search_local_music(song_name)
        results = local.get("results", []) if local.get("status") == "success" else []
        if results:
            file_id = results[0].get("file_id")
            res = await self.play_local_song_by_id(file_id)
            if res.get("status") == "success":
                res["message"] = f"本地播放：{res.get('message')}"
                return res

        # 2) 本地没有：在线搜索（带时间预算）
        online = await self._play_online(song_name)
        if online.get("status") == "success":
            return online

        online_reason = online.get("message", "在线不可用")
        logger.info(f"在线不可用，回退本地随机: {online_reason}")

        # 3) 在线失败：本地随机兜底，至少立刻有声音
        rand = await self.play_random_local()
        if rand.get("status") == "success":
            rand["message"] = f"在线不可用（{online_reason}），{rand['message']}"
            return rand

        return {"status": "error", "message": f"在线与本地均无可用歌曲：{online_reason}"}

    async def get_lyrics(self) -> dict:
        if not self.lyrics:
            return {"status": "info", "message": "当前歌曲没有歌词", "lyrics": []}
        lines = [f"[{self._format_time(t)}] {text}" for t, text in self.lyrics]
        return {
            "status": "success",
            "message": f"获取到 {len(self.lyrics)} 行歌词",
            "lyrics": lines,
        }

    async def get_status(self) -> dict:
        eng = self._engine
        position = await eng.get_position()
        progress = await eng.get_progress()
        if not eng.is_playing:
            playing_state = "未播放"
        elif eng.paused and eng.pause_source == "manual":
            playing_state = "已暂停"
        elif eng.is_playing:
            playing_state = "播放中"
        else:
            playing_state = "未知"

        return {
            "status": "success",
            "message": (
                f"当前歌曲: {eng.current_song}\n"
                f"播放状态: {playing_state}\n"
                f"暂停来源: {eng.pause_source or '无'} (tts=说话时临时暂停)\n"
                f"总时长秒: {int(eng.total_duration)}\n"
                f"当前位置秒: {int(position)}\n"
                f"播放时长: {self._format_time(eng.total_duration)}\n"
                f"当前位置: {self._format_time(position)}\n"
                f"播放进度: {progress}%\n"
                f"歌词可用: {'是' if len(self.lyrics) > 0 else '否'}\n"
                f"提示: 跳转百分之N请调用 seek(percent=N)，不要用歌词推算"
            ),
        }

    # ----- 歌词 -----

    async def _tick_lyrics(self) -> None:
        if not self.lyrics:
            return
        eng = self._engine
        now = time.time()
        if now - eng.last_lyric_tick < 0.2:
            return
        eng.last_lyric_tick = now

        position = now - eng.start_play_time if eng.start_play_time > 0 else 0.0
        hit = lyric_at(self.lyrics, position)
        if hit is None:
            return
        idx, text = hit
        if idx == eng.current_lyric_index:
            return
        eng.current_lyric_index = idx
        display = format_lyric_display(text, position, eng.total_duration)
        await self._bus.emit_lyrics_update(display, self.lyrics[idx][0])
        logger.debug(f"显示歌词: {text}")

    async def _fetch_lyrics(self, song_id: str, source: str = "kw"):
        eng = self._engine
        if source == "wy":
            self.lyrics = await fetch_netease_lyrics(song_id)
        else:
            self.lyrics = await fetch_kuwo_lyrics(
                song_id,
                lyrics_url=self.config["LYRICS_URL"],
                headers=self.config["HEADERS"],
            )
        if eng.total_duration == 0 and self.lyrics:
            last_time, _ = self.lyrics[-1]
            eng.total_duration = last_time + 5.0
            logger.info(f"从歌词提取歌曲时长: {eng.total_duration}秒")

    def _format_time(self, seconds: float) -> str:
        minutes = int(seconds) // 60
        secs = int(seconds) % 60
        return f"{minutes:02d}:{secs:02d}"

    def __del__(self):
        try:
            cache = getattr(self, "_cache", None)
            if cache is not None and getattr(cache, "_ready", False):
                cache.clean_temp()
        except Exception as e:
            logger.debug(f"__del__ 清理临时缓存失败: {e}")
