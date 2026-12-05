"""WebPanel 配置读取（带默认值，config.json 缺项也能跑）。"""
from __future__ import annotations

from typing import Any, Dict


def webpanel_config() -> Dict[str, Any]:
    try:
        from src.utils.config_manager import get_config

        cm = get_config()
        get = lambda path, default: cm.get_config(path, default)
    except Exception:
        get = lambda path, default: default

    return {
        "host": str(get("WEBPANEL.HOST", "0.0.0.0")),
        "port": int(get("WEBPANEL.PORT", 8180)),
        # 空串 = 局域网免密；非空则所有 API / WS 需校验访问码
        "access_code": str(get("WEBPANEL.ACCESS_CODE", "") or "").strip(),
        # Home Assistant 对接（阶段 5 启用）
        "ha_base_url": str(get("WEBPANEL.HA_BASE_URL", "") or "").strip().rstrip("/"),
        "ha_token": str(get("WEBPANEL.HA_TOKEN", "") or "").strip(),
        # 手机浏览器跳转 HA 后台用的对外地址；留空则前端按当前主机 :8123 推导
        "ha_external_url": str(get("WEBPANEL.HA_EXTERNAL_URL", "") or "").strip().rstrip("/"),
    }
