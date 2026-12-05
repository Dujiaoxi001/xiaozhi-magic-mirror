"""在小智事件循环内后台启动 WebPanel HTTP/WS 服务。"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Tuple

import uvicorn

from .app import build_app
from .config import webpanel_config

logger = logging.getLogger("webpanel")


async def start_webpanel(container: Any) -> Tuple[asyncio.Task, uvicorn.Server]:
    """启动 WebPanel，返回 (asyncio.Task, uvicorn.Server)。

    调用方把 task 留在后台；需要关闭时调用 server.should_exit = True。
    """
    cfg = webpanel_config()
    app = build_app(container, cfg)
    config = uvicorn.Config(
        app,
        host=cfg["host"],
        port=cfg["port"],
        log_level="warning",
        access_log=False,
        lifespan="off",
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve(), name="webpanel")
    logger.info("WebPanel 监听 %s:%s", cfg["host"], cfg["port"])
    return task, server
