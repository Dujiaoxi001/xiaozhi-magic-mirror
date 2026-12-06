"""音乐相关配置读取."""

from src.logging import get_logger

logger = get_logger()

DEFAULT_SEARCH_URL = "http://search.kuwo.cn/r.s"
DEFAULT_KG_SEARCH_URL = "https://songsearch.kugou.com/song_search_v2"
DEFAULT_URL_API = "https://lxmusicapi.onrender.com"
# 本地自建 KuGouMusicApi 实例（封装移动端加密/设备标识），仅监听 127.0.0.1
DEFAULT_URL_API_KG = "http://127.0.0.1:3000"
DEFAULT_URL_API_KEY = "share-v3"
DEFAULT_LYRICS_URL = "http://m.kuwo.cn/newh5/singles/songinfoandlrc"


def _cfg_str(cm, path: str, default: str) -> str:
    # 设置页允许留空=用默认；get_config 对 "" 不会回落 default
    value = cm.get_config(path, default)
    if value is None:
        return default
    text = str(value).strip()
    return text if text else default


def _cfg_dict(cm, path: str, default: dict) -> dict:
    """读取一个字典配置项；缺失或非 dict 时回退 default（浅拷贝）."""
    value = cm.get_config(path, None)
    if not isinstance(value, dict):
        return dict(default)
    return dict(value)


def _cfg_bool(cm, path: str, default: bool) -> bool:
    value = cm.get_config(path, None)
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on", "是")


def load_music_config() -> dict:
    from src.utils.config_manager import get_config

    cm = get_config()
    pick = _cfg_str

    # 各通道开关：默认网易云优先，酷狗次之，酷我保底
    channels = _cfg_dict(cm, "MUSIC.CHANNELS", {"wy": True, "kg": True, "kw": True})
    # 各通道登录凭证（Cookie/Token），只存本机，不向前端明文回传
    credentials = _cfg_dict(cm, "MUSIC.CREDENTIALS", {"kw": {}, "kg": {}, "wy": {}})

    return {
        "SEARCH_URL": pick(cm, "MUSIC.SEARCH_URL", DEFAULT_SEARCH_URL),
        "KG_SEARCH_URL": pick(cm, "MUSIC.KG_SEARCH_URL", DEFAULT_KG_SEARCH_URL),
        "URL_API": pick(cm, "MUSIC.URL_API", DEFAULT_URL_API),
        "URL_API_KG": pick(cm, "MUSIC.URL_API_KG", DEFAULT_URL_API_KG),
        "URL_API_KEY": pick(cm, "MUSIC.URL_API_KEY", DEFAULT_URL_API_KEY),
        "LYRICS_URL": pick(cm, "MUSIC.LYRICS_URL", DEFAULT_LYRICS_URL),
        "DEFAULT_SOURCE": pick(cm, "MUSIC.DEFAULT_PLATFORM", "wy") or "wy",
        "DEFAULT_BR": pick(cm, "MUSIC.DEFAULT_QUALITY", "320k") or "320k",
        "SEARCH_LIMIT": 12,
        "CHANNELS": channels,
        "CREDENTIALS": credentials,
        # 在线曲目是否后台预取落盘到本地缓存目录；默认关闭，避免在线歌越攒越多、混入本地曲库
        "ONLINE_PREFETCH": _cfg_bool(cm, "MUSIC.ONLINE_PREFETCH", False),
        "HEADERS": {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Connection": "keep-alive",
        },
    }
