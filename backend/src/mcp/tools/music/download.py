"""音乐下载：解析直链；后台 FFmpeg copy 预取到本地缓存."""

from __future__ import annotations

import asyncio
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping
from urllib.parse import urlencode, urlparse

import requests

from src.logging import get_logger
from src.utils.resource_finder import get_ffmpeg_path

from .cache import MusicCache

logger = get_logger()

# 直链搞不定时，走酷我官方试听
_KUWO_PLAYURL = "https://wapi.kuwo.cn/api/v1/www/music/playUrl"
_QUALITY_FALLBACKS = ("320k", "128k")

# 在线解析时间预算：语音点播不能被慢接口拖住会话
_JSON_TIMEOUT: tuple[float, float] = (2.0, 3.5)  # (连接, 读取) 秒
_COOKIE_TIMEOUT = 3.0
_RESOLVE_BUDGET_S = 6.0   # 一次点播遍历所有候选的总预算
_SINGLE_RESOLVE_S = 4.0   # 单个候选解析上限
_MAX_CANDIDATES = 8       # 最多探测前 N 个候选
_PROBE_TTL_S = 300.0      # 可播性预检结果缓存时长（秒）
_LX_COOLDOWN_S = 300.0    # 第三方直链 API 熔断冷却 5 分钟
_LX_FAIL_THRESHOLD = 2    # 连续失败几次触发熔断
# 默认的 onrender 免费实例长期返回 429 / 503 / 超时 / 空响应，默认停用
_DEFAULT_DEAD_URL_API = "https://lxmusicapi.onrender.com"

_SUBPROCESS_KW = (
    {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
)

# 网易云通道：pycloudmusic 异步库；未安装时 wy 通道静默停用
try:
    from pycloudmusic.ahttp import _post_url as _wy_post_url

    _WY_AVAILABLE = True
except Exception:  # pragma: no cover - 依赖缺失兜底
    _wy_post_url = None
    _WY_AVAILABLE = False

_WY_PLAY_URL = "https://interface3.music.163.com/api/song/enhance/player/url"


class MusicDownloader:
    """解析播放地址；可选后台 copy 整首到缓存（按网速，不跟播放进度走）."""

    def __init__(self, cache: MusicCache, config: dict[str, Any] | None = None) -> None:
        self._cache = cache
        self._config = config or {}
        # 上次失败原因，给上层提示用
        self.last_error: str | None = None
        self._prefetch_task: asyncio.Task | None = None
        self._prefetch_song_id: str | None = None
        # 酷我需要先访问主页拿 cookie，CDN 直链才不报 403；用会话保持 cookie
        self._session = requests.Session()
        self._session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            }
        )
        self._kuwo_cookie_ready = False
        # 第三方直链 API 熔断：429 / 503 / 超时 / 空响应时自动退场
        self._lx_failures = 0
        self._lx_blocked_until = 0.0
        # 可播性预检缓存：key -> (过期时间, 可播, 原因)
        self._probe_cache: dict[str, tuple[float, bool, str]] = {}

    def set_config(self, config: dict[str, Any]) -> None:
        self._config = config

    def _lx_available(self, source: str = "kw") -> bool:
        # 默认地址已长期不可用：不尝试，避免每次点播白等几秒。
        # 用户在 MUSIC.URL_API（酷我）/ MUSIC.URL_API_KG（酷狗）配了自己的直链服务时才启用（仍受熔断保护）。
        if source == "kg":
            api = str(
                self._config.get("URL_API_KG") or self._config.get("URL_API") or ""
            ).strip().rstrip("/")
        else:
            api = str(self._config.get("URL_API") or "").strip().rstrip("/")
        if not api or api == _DEFAULT_DEAD_URL_API:
            return False
        return time.monotonic() >= self._lx_blocked_until

    def _note_lx_failure(self) -> None:
        """记录一次第三方 API 失败；连续失败达阈值就冷却一段时间."""
        if not self._lx_available():
            return
        self._lx_failures += 1
        if self._lx_failures >= _LX_FAIL_THRESHOLD:
            self._lx_blocked_until = time.monotonic() + _LX_COOLDOWN_S
            self._lx_failures = 0
            logger.warning(
                "第三方直链 API 连续失败，自动熔断 5 分钟（后续只走酷我官方接口）"
            )

    def _note_lx_success(self) -> None:
        self._lx_failures = 0
        self._lx_blocked_until = 0.0

    def _credential(self, src: str) -> dict[str, Any]:
        """取某通道保存的登录凭证（只读取，不打印明文）."""
        creds = self._config.get("CREDENTIALS") or {}
        ch = creds.get(src) or {}
        return ch if isinstance(ch, dict) else {}

    def _cred_cookie(self, src: str) -> str:
        return str(self._credential(src).get("cookie") or "").strip()

    def _ensure_kuwo_cookie(self) -> requests.Session:
        """同步：先访问酷我主页填充会话 cookie（CDN 防盗链校验要用）.

        无论成功失败都只尝试一次，避免网络差时每个候选都白等一次超时。
        """
        if not self._kuwo_cookie_ready:
            self._kuwo_cookie_ready = True
            try:
                resp = self._session.get(
                    "https://www.kuwo.cn/",
                    timeout=_COOKIE_TIMEOUT,
                    allow_redirects=True,
                )
                resp.raise_for_status()
                logger.debug(f"酷我 cookie 已获取: {list(self._session.cookies.keys())}")
            except Exception as e:
                logger.warning(f"获取酷我 cookie 失败（不影响后续重试）: {e}")
        return self._session

    def _kuwo_cookie_header(self) -> str:
        """把会话里的 cookie 拼成 Cookie 请求头字符串."""
        try:
            items = [
                f"{c.name}={c.value}"
                for c in self._session.cookies
                if c.value is not None
            ]
            return "; ".join(items)
        except Exception:
            return ""

    async def get_or_download(
        self,
        song_id: str,
        api_url: str,
        *,
        filename: str | None = None,
    ) -> Path | None:
        """有缓存直接用，没有再下载."""
        self._cache.prepare()
        name = filename or f"{song_id}.mp3"
        hit = self._cache.find_song_file(song_id)
        if hit is not None:
            logger.info(f"使用缓存: {hit}")
            return hit

        cache_path = self._cache.root / name
        if cache_path.exists():
            logger.info(f"使用缓存: {cache_path}")
            return cache_path

        return await self.download(api_url, name, song_id=song_id)

    @staticmethod
    def _extract_url_from_payload(data: Any) -> str | None:
        # 各家 JSON 字段不太一样，尽量抠出 url
        if not isinstance(data, dict):
            return None

        real_url = data.get("url")
        if isinstance(real_url, str) and real_url.startswith("http"):
            return real_url

        inner = data.get("data")
        if isinstance(inner, dict):
            nested = inner.get("url")
            if isinstance(nested, str) and nested.startswith("http"):
                return nested
        elif isinstance(inner, str) and inner.startswith("http"):
            return inner

        return None

    @staticmethod
    def _describe_api_failure(data: Any) -> str:
        if not isinstance(data, dict):
            return "直链 API 返回无法解析的数据"

        code = data.get("code")
        msg = str(data.get("msg") or data.get("message") or "").strip()

        # lx-music-api 常见 code
        if code == 1 or "禁止批量下载" in msg or "block ip" in msg.lower():
            return (
                "直链 API 已封禁当前 IP（禁止批量下载）。"
                "可切换网络/IP，或在设置中更换 MUSIC.URL_API"
            )
        if code == 5 or "too many" in msg.lower():
            return "直链 API 请求过于频繁，请稍后再试"
        if code == 2:
            return "直链 API 获取播放地址失败（曲库无源或解析失败）"
        if code == 4:
            return "直链 API 内部错误"
        if code == 6:
            return "直链 API 参数错误"

        if msg:
            return f"直链 API 失败: {msg}"
        return f"直链 API 未能返回播放 URL: {data}"

    def _lx_headers(self) -> dict[str, str]:
        # 对齐 Huibq/keep-alive render_api.js：只认 Key + UA
        return {
            "X-Request-Key": self._config.get("URL_API_KEY", "share-v3"),
            "User-Agent": "lx-music-request",
            "Content-Type": "application/json",
        }

    def _browser_headers(self, src: str = "kw") -> dict[str, str]:
        # 平台官方 playUrl 用；src=kw 酷我 / kg 酷狗，带上对应通道保存的登录 Cookie
        headers = dict(self._config.get("HEADERS") or {})
        headers.setdefault(
            "User-Agent",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        )
        if src == "kg":
            headers.setdefault("Referer", "https://www.kugou.com/")
        else:
            headers.setdefault("Referer", "https://www.kuwo.cn/")
        headers.setdefault("Accept", "application/json, text/plain, */*")
        cookie = self._cred_cookie(src)
        if cookie:
            headers["Cookie"] = cookie
        return headers

    def media_headers(self, media_url: str) -> dict[str, str]:
        """给 CDN / FFmpeg 流式播放用的请求头（不是 JSON API 那套）."""
        host = (urlparse(media_url).hostname or "").lower()
        ua = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
        )
        headers = {
            "User-Agent": ua,
            "Accept": "*/*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Connection": "keep-alive",
        }
        if "kugou" in host or "kgservice" in host:
            headers["Referer"] = "https://www.kugou.com/"
            cookie = self._cred_cookie("kg")
            if cookie:
                headers["Cookie"] = cookie
        elif "kuwo" in host or "sycdn" in host or "bd-lv" in host:
            headers["Referer"] = "https://www.kuwo.cn/"
            headers["Origin"] = "https://www.kuwo.cn"
            cookie = self._kuwo_cookie_header()
            if cookie:
                headers["Cookie"] = cookie
        return headers

    # 旧名
    def _download_headers(self, download_url: str) -> dict[str, str]:
        return self.media_headers(download_url)

    async def _fetch_json(
        self,
        url: str,
        headers: dict[str, str],
        *,
        timeout: tuple[float, float] | float = _JSON_TIMEOUT,
        use_session: bool = False,
    ) -> Any | None:
        try:
            if use_session:
                session = self._ensure_kuwo_cookie()
                response = await asyncio.to_thread(
                    session.get, url, headers=headers, timeout=timeout
                )
            else:
                response = await asyncio.to_thread(
                    requests.get, url, headers=headers, timeout=timeout
                )
            response.raise_for_status()
            return response.json()
        except Exception as e:
            # 不打完整堆栈：慢接口失败时日志会被 traceback 刷满
            logger.warning(
                f"请求失败 {urlparse(url).netloc}: {type(e).__name__}: {e}"
            )
            return None

    def _candidate_lx_urls(self, api_url: str) -> list[str]:
        # 先按配置音质试，再试 128k
        urls = [api_url]
        m = re.search(r"/url/[^/]+/[^/]+/([^/?#]+)", api_url)
        if not m:
            return urls
        current_quality = m.group(1)
        for q in _QUALITY_FALLBACKS:
            if q == current_quality:
                continue
            alt = re.sub(
                r"(/url/[^/]+/[^/]+/)[^/?#]+",
                rf"\g<1>{q}",
                api_url,
                count=1,
            )
            if alt not in urls:
                urls.append(alt)
        return urls

    async def _resolve_via_lx_api(
        self, api_url: str, *, source: str = "kw"
    ) -> tuple[str | None, str | None]:
        if not self._lx_available(source):
            return None, "第三方直链 API 已熔断，暂不使用"
        last_reason: str | None = None
        headers = self._lx_headers()

        for candidate in self._candidate_lx_urls(api_url):
            # 前一个音质已触发熔断就不再试第二个，省一次无谓等待
            if not self._lx_available(source):
                break
            logger.debug(f"尝试直链 API: {candidate}")
            data = await self._fetch_json(candidate, headers)
            if data is None:
                self._note_lx_failure()
                last_reason = "直链 API 网络请求失败（超时/限流）"
                continue

            real_url = self._extract_url_from_payload(data)
            if real_url:
                self._note_lx_success()
                logger.info(f"直链 API 解析成功: {real_url[:80]}...")
                return real_url, None

            # 返回 200 但没给 URL（空响应或业务错误）同样算失败
            self._note_lx_failure()
            last_reason = self._describe_api_failure(data)
            logger.warning(f"直链 API 未返回 URL: {data}")

            # IP 被封了换音质也没用
            if "封禁" in (last_reason or "") or "禁止批量下载" in str(data):
                break

        return None, last_reason

    async def _resolve_via_kuwo_official(
        self, song_id: str
    ) -> tuple[str | None, str | None]:
        # 免费歌能听；付费歌官方会直接说不行
        if not song_id or song_id == "unknown":
            return None, "缺少歌曲 ID，无法回退官方接口"

        headers = self._browser_headers()
        last_reason: str | None = None

        for br in ("320kmp3", "128kmp3"):
            url = f"{_KUWO_PLAYURL}?mid={song_id}&type=music&httpsStatus=1&br={br}"
            logger.debug(f"尝试酷我官方 playUrl: mid={song_id} br={br}")
            data = await self._fetch_json(url, headers, use_session=True)
            if data is None:
                last_reason = "酷我官方接口网络请求失败"
                continue

            real_url = self._extract_url_from_payload(data)
            if real_url:
                logger.info(f"酷我官方接口解析成功: {real_url[:80]}...")
                return real_url, None

            msg = ""
            if isinstance(data, dict):
                msg = str(data.get("msg") or data.get("message") or "").strip()
            if "付费" in msg:
                last_reason = f"该歌曲为付费内容，官方接口无法试听（{msg}）"
                break
            last_reason = msg or f"酷我官方接口未返回 URL: {data}"
            logger.warning(last_reason)

        return None, last_reason

    @staticmethod
    def _extract_kg_url(data: Any) -> str | None:
        """本地 KuGouMusicApi /song/url 成功返回顶层 url 数组（或字符串）."""
        if not isinstance(data, dict):
            return None
        urls = data.get("url")
        if isinstance(urls, list) and urls:
            u = urls[0]
            if isinstance(u, str) and u.startswith("http"):
                return u
        if isinstance(urls, str) and urls.startswith("http"):
            return urls
        inner = data.get("data")
        if isinstance(inner, dict):
            iu = inner.get("url")
            if isinstance(iu, list) and iu and isinstance(iu[0], str):
                return iu[0]
            if isinstance(iu, str) and iu.startswith("http"):
                return iu
        return None

    @staticmethod
    def _describe_kg_failure(data: Any) -> str:
        if not isinstance(data, dict):
            return "酷狗解析返回无法识别的数据"
        code = data.get("error_code") or data.get("errcode")
        msg = str(data.get("error") or data.get("error_msg") or data.get("msg") or "").strip()
        if code == 35104:
            return "该曲目在酷狗无可用音源（可能为付费/VIP 曲目）"
        if code == 20028:
            return "酷狗风控校验未通过（需补充登录态）"
        if msg:
            return f"酷狗解析失败: {msg}"
        return f"酷狗解析未返回播放地址: {code}"

    async def _resolve_via_kg_local(self, hit: Any) -> tuple[str | None, str | None]:
        """走本地自建 KuGouMusicApi 实例取酷狗直链；hit 需带 raw_id/album_id/audio_id."""
        base = str(self._config.get("URL_API_KG") or "").strip().rstrip("/")
        if not base:
            return None, "未配置酷狗本地解析服务地址"
        hashv = getattr(hit, "raw_id", "") or ""
        album_id = getattr(hit, "album_id", "") or ""
        audio_id = getattr(hit, "audio_id", "") or ""
        if not hashv:
            return None, "缺少酷狗歌曲 hash"

        headers = self._browser_headers("kg")
        last_reason: str | None = None
        for quality in ("128", "320"):
            params = {
                "hash": hashv,
                "album_id": album_id,
                "album_audio_id": audio_id,
                "quality": quality,
            }
            url = base + "/song/url?" + urlencode(params)
            logger.debug(f"尝试酷狗本地解析: {urlparse(url).netloc} q={quality}")
            data = await self._fetch_json(url, headers)
            if data is None:
                last_reason = "酷狗本地解析服务网络失败（超时/未启动）"
                continue
            real_url = self._extract_kg_url(data)
            if real_url:
                self._note_lx_success()
                logger.info(f"酷狗本地解析成功: {real_url[:80]}...")
                return real_url, None
            last_reason = self._describe_kg_failure(data)
            # 付费/无音源、风控校验换音质无益，直接结束
            if str(data.get("error_code") or data.get("errcode")) in ("35104", "20028"):
                break
        return None, last_reason

    async def _resolve_via_netease(self, hit: Any) -> tuple[str | None, str | None]:
        """走网易云官方接口取直链；hit 需带 raw_id/song_id（网易云歌曲 id）。"""
        if not _WY_AVAILABLE:
            return None, "网易云解析库未安装"
        sid = getattr(hit, "raw_id", "") or getattr(hit, "song_id", "")
        if not sid:
            return None, "缺少网易云歌曲 id"

        try:
            data = await asyncio.wait_for(
                _wy_post_url(_WY_PLAY_URL, {"ids": f"[{sid}]", "br": 320000}),
                timeout=_SINGLE_RESOLVE_S,
            )
        except asyncio.TimeoutError:
            return None, "网易云解析响应超时"
        except Exception as e:
            return None, f"网易云解析异常: {e}"

        if not isinstance(data, dict) or data.get("code") != 200:
            return None, "网易云接口返回错误"
        item = (data.get("data") or [{}])[0]
        real_url = item.get("url")
        if real_url:
            logger.info(f"网易云解析成功: {real_url[:80]}...")
            return real_url, None
        return None, "该曲目无免费音源（可能为 VIP/付费）"

    # 预检判定：搜索列表前置过滤收费/无音源曲。
    # 实测搜索字段与 privilege/lite 特权标记均不可靠，唯一可信信号是解析是否返免费直链；
    # 风控/超时/网络异常归为“不确定”，保留候选，避免误杀免费翻唱。
    _PROBE_UNVERIFIED_KEYWORDS = ("风控", "超时", "网络失败", "未启动", "缺少", "未配置")

    async def probe_hit(self, hit: Any) -> tuple[bool, str]:
        """预检单首在线候选是否可播。

        返回 (可播, 原因)：明确付费/无音源 -> (False, reason)；
        风控/超时/网络异常 -> (True, "unverified") 保留；结果按曲目缓存。
        """
        source = getattr(hit, "source", "kw") or "kw"
        key = f"{source}:{getattr(hit, 'raw_id', '') or getattr(hit, 'song_id', '')}"
        now = time.monotonic()
        cached = self._probe_cache.get(key)
        if cached and cached[0] > now:
            return cached[1], cached[2]

        if source == "kg":
            ok, reason = await self._probe_kg(hit)
        elif source == "wy":
            ok, reason = await self._probe_wy(hit)
        else:
            ok, reason = await self._probe_kw(hit)

        self._probe_cache[key] = (now + _PROBE_TTL_S, ok, reason)
        return ok, reason

    async def _probe_kg(self, hit: Any) -> tuple[bool, str]:
        url, reason = await self._resolve_via_kg_local(hit)
        if url:
            return True, ""
        reason = reason or ""
        if any(k in reason for k in self._PROBE_UNVERIFIED_KEYWORDS):
            return True, "unverified"
        return False, reason

    async def _probe_kw(self, hit: Any) -> tuple[bool, str]:
        sid = getattr(hit, "song_id", "")
        url, reason = await self._resolve_via_kuwo_official(sid)
        if url:
            return True, ""
        reason = reason or ""
        if "付费" in reason:
            return False, reason
        return True, "unverified"

    async def _probe_wy(self, hit: Any) -> tuple[bool, str]:
        url, reason = await self._resolve_via_netease(hit)
        if url:
            return True, ""
        reason = reason or ""
        if any(k in reason for k in self._PROBE_UNVERIFIED_KEYWORDS):
            return True, "unverified"
        return False, reason

    async def resolve_play_url(
        self, api_url: str, *, song_id: str | None = None
    ) -> str | None:
        """解析播放地址（总预算内完成，超时立即返回，避免卡住语音会话）."""
        try:
            return await asyncio.wait_for(
                self._resolve_play_url_inner(api_url, song_id=song_id),
                timeout=_RESOLVE_BUDGET_S,
            )
        except asyncio.TimeoutError:
            self.last_error = "解析播放地址超时，已跳过在线音源"
            logger.warning(f"未能解析播放 URL: {self.last_error}")
            return None
        except Exception as e:
            self.last_error = f"解析播放 URL 异常: {e}"
            logger.error(self.last_error, exc_info=True)
            return None

    async def _resolve_play_url_inner(
        self, api_url: str, song_id: str | None
    ) -> str | None:
        # 酷我官方优先（实测 0.2~0.3s 且稳定）；第三方直链 API 仅作兜底
        self.last_error = None
        reasons: list[str] = []

        # 网易云占位地址 wy://<id>：直接走网易云解析，不走酷我/第三方模板
        if api_url.startswith("wy://"):
            wy_id = api_url[5:].strip()
            if wy_id:
                tmp = SimpleNamespace(raw_id=wy_id, song_id=wy_id)
                real_url, reason = await self._resolve_via_netease(tmp)
                if real_url:
                    return real_url
                if reason:
                    reasons.append(reason)
            self.last_error = "；".join(reasons[:3]) if reasons else "网易云曲目无可用音源"
            logger.error(f"未能解析播放 URL: {self.last_error}")
            return None

        sid = song_id
        if not sid or sid == "unknown":
            m = re.search(r"/url/[^/]+/([^/]+)/", api_url)
            if m:
                sid = m.group(1)

        if sid:
            real_url, reason = await self._resolve_via_kuwo_official(sid)
            if real_url:
                return real_url
            if reason:
                reasons.append(reason)

        src_in_url = "kg" if "/url/kg/" in api_url else "kw"
        if self._lx_available(src_in_url):
            real_url, reason = await self._resolve_via_lx_api(api_url, source=src_in_url)
            if real_url:
                return real_url
            if reason:
                reasons.append(reason)

        self.last_error = "；".join(reasons[:3]) if reasons else "未能解析播放地址"
        logger.error(f"未能解析播放 URL: {self.last_error}")
        return None

    async def resolve_hits(
        self, hits: list[Any]
    ) -> tuple[str | None, Any | None, str | None]:
        """遍历在线候选，挑第一首能解析出可播直链的（跳过付费/无音源）.

        返回 (real_url, chosen_hit, reason)；全部失败时 reason 汇总原因。
        候选来自 online_search.search_songs；每个 hit 需有
        song_id / display_name / api_url 属性。
        """
        self.last_error = None
        reasons: list[str] = []
        deadline = time.monotonic() + _RESOLVE_BUDGET_S
        tried = 0

        for hit in hits:
            if tried >= _MAX_CANDIDATES:
                logger.info(f"在线候选已探测 {tried} 首，停止继续尝试")
                break
            if time.monotonic() >= deadline:
                logger.warning("在线解析超过时间预算，提前结束")
                break

            sid = getattr(hit, "song_id", "")
            if not sid or sid == "unknown":
                continue
            label = getattr(hit, "display_name", sid)
            source = getattr(hit, "source", "kw") or "kw"
            tried += 1

            # 0) 网易云候选：走官方接口取直链（优先源）
            if source == "wy" and time.monotonic() < deadline:
                remaining = deadline - time.monotonic()
                try:
                    real_url, reason = await asyncio.wait_for(
                        self._resolve_via_netease(hit),
                        timeout=min(remaining, _SINGLE_RESOLVE_S),
                    )
                except asyncio.TimeoutError:
                    real_url, reason = None, "网易云解析响应超时"
                if real_url:
                    logger.info(f"在线候选可用(网易云): {label} ({sid})")
                    return real_url, hit, None
                if reason:
                    reasons.append(f"{label}: {reason}")
                continue

            # 1) 酷我官方试听优先（仅酷我候选；酷狗无对应官方免签名接口）
            if source == "kw":
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    real_url, reason = await asyncio.wait_for(
                        self._resolve_via_kuwo_official(sid),
                        timeout=min(remaining, _SINGLE_RESOLVE_S),
                    )
                except asyncio.TimeoutError:
                    real_url, reason = None, "官方接口响应超时"
                if real_url:
                    logger.info(f"在线候选可用: {label} ({sid})")
                    return real_url, hit, None
                if reason:
                    reasons.append(f"{label}: {reason}")

            # 2) 酷狗候选：走本地自建 KuGouMusicApi 实例取直链
            if source == "kg" and time.monotonic() < deadline:
                remaining = deadline - time.monotonic()
                try:
                    real_url, reason = await asyncio.wait_for(
                        self._resolve_via_kg_local(hit),
                        timeout=min(remaining, _SINGLE_RESOLVE_S),
                    )
                except asyncio.TimeoutError:
                    self._note_lx_failure()
                    real_url, reason = None, "酷狗本地解析响应超时"
                if real_url:
                    logger.info(f"在线候选可用(酷狗本地API): {label} ({sid})")
                    return real_url, hit, None
                if reason:
                    reasons.append(f"{label}: {reason}")
                continue

            # 3) 酷我第三方直链 API 兜底（熔断期间直接跳过）
            if source == "kw" and self._lx_available(source) and time.monotonic() < deadline:
                remaining = deadline - time.monotonic()
                try:
                    real_url, reason = await asyncio.wait_for(
                        self._resolve_via_lx_api(
                            getattr(hit, "api_url", ""), source=source
                        ),
                        timeout=min(remaining, _SINGLE_RESOLVE_S),
                    )
                except asyncio.TimeoutError:
                    self._note_lx_failure()
                    real_url, reason = None, "直链 API 响应超时"
                if real_url:
                    logger.info(f"在线候选可用(第三方API): {label} ({sid})")
                    return real_url, hit, None
                if reason:
                    reasons.append(f"{label}: {reason}")

        if not reasons:
            reasons.append("在线候选均无法解析播放地址")
        # 失败提示保持简短，避免 TTS 念一长串候选名
        brief = reasons[0]
        if len(reasons) > 1:
            brief += f"（另有 {len(reasons) - 1} 首无音源）"
        self.last_error = brief
        logger.error(f"在线解析全部失败: {self.last_error}")
        return None, None, self.last_error

    def _sync_download(
        self, download_url: str, headers: dict, temp_path: Path, cache_path: Path
    ) -> Path:
        # CDN 偶发 RemoteDisconnected，多试两次
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                if temp_path.exists():
                    temp_path.unlink()
                with requests.get(
                    download_url,
                    headers=headers,
                    stream=True,
                    timeout=45,
                    allow_redirects=True,
                ) as response:
                    response.raise_for_status()
                    with open(temp_path, "wb") as f:
                        for chunk in response.iter_content(chunk_size=64 * 1024):
                            if chunk:
                                f.write(chunk)
                if temp_path.stat().st_size <= 0:
                    raise IOError("下载文件为空")
                shutil.move(str(temp_path), str(cache_path))
                return cache_path
            except (requests.RequestException, OSError) as e:
                last_err = e
                logger.warning(
                    f"下载重试 {attempt + 1}/3 失败: {e}"
                )
        assert last_err is not None
        raise last_err

    async def download(
        self, api_url: str, filename: str, *, song_id: str | None = None
    ) -> Path | None:
        """下载并写入缓存目录."""
        self._cache.prepare()
        temp_path = None
        try:
            download_url = await self.resolve_play_url(api_url, song_id=song_id)
            if not download_url:
                return None

            temp_path = self._cache.temp_path(filename)
            cache_path = self._cache.root / filename
            headers = self.media_headers(download_url)
            logger.debug(
                f"开始下载音频: host={urlparse(download_url).hostname}"
            )

            result = await asyncio.to_thread(
                self._sync_download,
                download_url,
                headers,
                temp_path,
                cache_path,
            )
            logger.info(f"音乐下载完成并缓存: {result}")
            return result
        except Exception as e:
            self.last_error = f"下载失败: {e}"
            logger.error(self.last_error, exc_info=True)
            if temp_path and temp_path.exists():
                try:
                    temp_path.unlink()
                except Exception as cleanup_e:
                    logger.debug(f"清理临时文件失败: {cleanup_e}")
            return None

    def start_prefetch(
        self,
        media_url: str,
        song_id: str,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        """后台按网速 FFmpeg -c copy 整首落盘，不跟播放进度同步.

        类似 HTML audio 的缓冲：播的同时尽快把整文件拉完，听完前也可能已缓存好。
        换歌会取消上一次预取；暂停/停止当前歌不取消（继续缓冲）。
        """
        # 默认关闭在线预取落盘：在线曲目不写本地缓存目录，避免越攒越多并混入本地曲库
        if not self._config.get("ONLINE_PREFETCH", False):
            return
        if not song_id or song_id == "unknown":
            return
        self._cache.prepare()
        if self._cache.find_song_file(song_id) is not None:
            logger.debug(f"已有缓存，跳过预取: {song_id}")
            return

        # 同一首歌已在预取
        if (
            self._prefetch_task
            and not self._prefetch_task.done()
            and self._prefetch_song_id == song_id
        ):
            return

        self.cancel_prefetch()
        hdrs = dict(headers or self.media_headers(media_url))
        self._prefetch_song_id = song_id
        self._prefetch_task = asyncio.create_task(
            self._prefetch_copy_loop(media_url, song_id, hdrs),
            name=f"music:prefetch:{song_id}",
        )
        logger.info(f"后台预取缓存: song_id={song_id}")

    def cancel_prefetch(self) -> None:
        """取消后台预取（换歌时）."""
        task = self._prefetch_task
        self._prefetch_task = None
        self._prefetch_song_id = None
        if task and not task.done():
            task.cancel()

    async def _prefetch_copy_loop(
        self, media_url: str, song_id: str, headers: dict[str, str]
    ) -> None:
        final = self._cache.path_for_song(song_id)
        part = final.with_name(f"{final.stem}.part{final.suffix}")
        try:
            if part.exists():
                part.unlink()
        except Exception:
            pass

        try:
            ok = await self._ffmpeg_copy_url(media_url, part, headers)
            if not ok:
                return
            if not part.exists() or part.stat().st_size <= 1024:
                logger.warning(f"预取文件过小，丢弃: {part.name}")
                if part.exists():
                    part.unlink()
                return
            if final.exists():
                final.unlink()
            part.replace(final)
            logger.info(
                f"后台预取完成（可本地播）: {final.name} ({final.stat().st_size} bytes)"
            )
        except asyncio.CancelledError:
            logger.debug(f"后台预取取消: {song_id}")
            try:
                if part.exists():
                    part.unlink()
            except Exception:
                pass
            raise
        except Exception as e:
            logger.warning(f"后台预取失败 {song_id}: {e}", exc_info=True)
            try:
                if part.exists():
                    part.unlink()
            except Exception:
                pass
        finally:
            if self._prefetch_song_id == song_id:
                self._prefetch_task = None
                self._prefetch_song_id = None

    async def _ffmpeg_copy_url(
        self, media_url: str, out_path: Path, headers: dict[str, str]
    ) -> bool:
        """用 FFmpeg -c copy 按网速拉整首，不解码、不跟播放限速."""
        from src.audio_codecs.music_decoder import _ffmpeg_header_args

        ffmpeg = get_ffmpeg_path()
        cmd = [
            ffmpeg,
            "-y",
            "-reconnect",
            "1",
            "-reconnect_streamed",
            "1",
            "-reconnect_delay_max",
            "5",
        ]
        cmd.extend(_ffmpeg_header_args(headers))
        cmd.extend(
            [
                "-i",
                media_url,
                "-vn",
                "-c:a",
                "copy",
                "-loglevel",
                "error",
                str(out_path),
            ]
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                **_SUBPROCESS_KW,
            )
            _, stderr = await proc.communicate()
            if proc.returncode != 0:
                err = (stderr or b"").decode("utf-8", errors="ignore").strip()
                logger.warning(
                    f"FFmpeg copy 预取失败 rc={proc.returncode}: {err[:300]}"
                )
                return False
            return True
        except FileNotFoundError:
            logger.warning("FFmpeg 不可用，后台预取跳过")
            return False
        except Exception as e:
            logger.warning(f"FFmpeg copy 预取异常: {e}", exc_info=True)
            return False
