"""天气补充聚合：日出日落 / 月相 / 紫外线 / 生活指数（openmeteo + 本地天文公式）。

不依赖第三方空气质量 key；AQI 暂留空位。数据源 openmeteo 与魔镜原生 weather 模块一致。
"""
from __future__ import annotations

import datetime
import logging
from typing import Any, Dict

import aiohttp

logger = logging.getLogger("webpanel.weather_extra")

LAT = 34.3416
LON = 108.9398
OPENMETEO = "https://api.open-meteo.com/v1/forecast"

# WMO 天气码 -> 中文
_WMO = {
    0: "晴", 1: "大部晴朗", 2: "多云", 3: "阴",
    45: "雾", 48: "雾凇",
    51: "小毛毛雨", 53: "毛毛雨", 55: "大毛毛雨",
    56: "冻雨", 57: "强冻雨",
    61: "小雨", 63: "中雨", 65: "大雨",
    66: "冻雨", 67: "强冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒",
    80: "小阵雨", 81: "阵雨", 82: "强阵雨",
    85: "小阵雪", 86: "大阵雪",
    95: "雷雨", 96: "雷雨夹雹", 99: "强雷雨夹雹",
}

_RAIN_CODES = set(range(51, 68)) | {80, 81, 82, 95, 96, 99}
_SNOW_CODES = set(range(71, 78)) | {85, 86}


def _hhmm(iso: str) -> str:
    if not iso or "T" not in iso:
        return ""
    return iso.split("T", 1)[1][:5]


def _moon_phase(now_utc: datetime.datetime) -> Dict[str, Any]:
    """按月龄（0-29.53 天）估算月相。参考新月：2000-01-06 18:14 UTC。"""
    ref = datetime.datetime(2000, 1, 6, 18, 14)
    syn = 29.53058867
    age = ((now_utc - ref).total_seconds() / 86400) % syn
    if age < 1.0 or age >= 28.6:
        name, emoji = "新月", "🌑"
    elif age < 6.4:
        name, emoji = "娥眉月", "🌒"
    elif age < 9.7:
        name, emoji = "上弦月", "🌓"
    elif age < 13.9:
        name, emoji = "盈凸月", "🌔"
    elif age < 15.9:
        name, emoji = "满月", "🌕"
    elif age < 20.1:
        name, emoji = "亏凸月", "🌖"
    elif age < 23.5:
        name, emoji = "下弦月", "🌗"
    else:
        name, emoji = "残月", "🌘"
    return {"age": round(age, 1), "name": name, "emoji": emoji}


def _uv_level(uv: float) -> Dict[str, str]:
    if uv < 3:
        return {"level": "弱", "advice": "无需特别防护"}
    if uv < 6:
        return {"level": "中等", "advice": "外出注意防晒"}
    if uv < 8:
        return {"level": "强", "advice": "涂防晒、戴帽"}
    if uv < 11:
        return {"level": "很强", "advice": "尽量避开正午日晒"}
    return {"level": "极强", "advice": "减少户外暴露"}


def _dress(t: float) -> str:
    if t >= 25:
        return "短袖薄衫"
    if t >= 18:
        return "薄外套/长袖"
    if t >= 12:
        return "厚外套或针织"
    if t >= 5:
        return "羽绒服/棉服"
    return "厚羽绒服加保暖"


def _wash(precip: float, code: int) -> str:
    if precip >= 1 or code in _RAIN_CODES:
        return "不宜洗车"
    return "适合洗车"


def _sport(t: float, wind: float, precip: float, code: int) -> str:
    if precip >= 1 or code in _RAIN_CODES:
        return "建议室内"
    if wind > 30:
        return "风大宜室内"
    if t < 0 or t > 32:
        return "谨慎户外"
    return "适宜户外"


async def fetch_extra() -> Dict[str, Any]:
    params = {
        "latitude": LAT,
        "longitude": LON,
        "current": "temperature_2m,precipitation,wind_speed_10m,uv_index,weathercode",
        "daily": "sunrise,sunset,uv_index_max",
        "timezone": "Asia/Shanghai",
        "forecast_days": 1,
    }
    out: Dict[str, Any] = {"ok": False}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                OPENMETEO, params=params, timeout=aiohttp.ClientTimeout(total=8)
            ) as resp:
                resp.raise_for_status()
                data = await resp.json()

        cur = data.get("current", {}) or {}
        daily = data.get("daily", {}) or {}
        t = cur.get("temperature_2m")
        precip = cur.get("precipitation") or 0.0
        wind = cur.get("wind_speed_10m") or 0.0
        uv = cur.get("uv_index")
        code = cur.get("weathercode")
        uv_max = (daily.get("uv_index_max") or [None])[0]
        uv_val = uv if uv is not None else uv_max

        sunrise = _hhmm((daily.get("sunrise") or [""])[0])
        sunset = _hhmm((daily.get("sunset") or [""])[0])
        moon = _moon_phase(datetime.datetime.utcnow())

        uv_info = _uv_level(float(uv_val)) if uv_val is not None else {"level": "", "advice": ""}

        out = {
            "ok": True,
            "temperature": t,
            "condition": _WMO.get(code, ""),
            "precipitation": precip,
            "wind_speed": round(wind, 1),
            "uv": {"index": round(float(uv_val), 1) if uv_val is not None else None, **uv_info},
            "sunrise": sunrise,
            "sunset": sunset,
            "moon": moon,
            "advice": {
                "dress": _dress(float(t)) if t is not None else "",
                "wash": _wash(float(precip), code if code is not None else -1),
                "sport": _sport(
                    float(t) if t is not None else 15,
                    float(wind),
                    float(precip),
                    code if code is not None else -1,
                ),
            },
        }
    except Exception as e:
        logger.warning("weather extra fetch failed: %s", e)
        out["error"] = str(e)
    return out
