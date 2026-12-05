"""魔镜界面控制 MCP 工具：语音翻页 + 语音备忘。

链路：
  翻页：本工具 GET 本机 MM 后端 /mirror/action -> MMM-XiaoZhi node_helper
        -> socket 到前端 -> 前端广播 PAGE_* 通知给 MMM-pages。
  备忘：本工具 GET 本机 MM 后端 /AddMemo、/RemoveMemo，由 MMM-Memo 持久化。

只依赖 Python 标准库，不引入第三方 HTTP 客户端。
"""
from __future__ import annotations

import asyncio
import json
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from src.logging import get_logger
from src.mcp.tooling import McpTool, Property, PropertyList, PropertyType

logger = get_logger()

# MagicMirror 后端监听地址（本机）。端口与 config.js 保持一致。
MIRROR_BASE = "http://127.0.0.1:8080"
# 备忘便利贴标题（与 MMM-Memo 配置 memoTitle 对应，不区分大小写）。
MEMO_TITLE = "备忘"


def _http_get(path: str, query: dict[str, Any]) -> dict[str, Any]:
    """同步 GET 本机 MM 后端接口，返回解析后的 JSON。失败抛异常由调用方兜底。"""
    url = MIRROR_BASE + path + "?" + urllib.parse.urlencode(query)
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=5) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    try:
        return json.loads(body) if body else {"status": "ok"}
    except json.JSONDecodeError:
        return {"status": "ok", "raw": body}


def register_mirror_tools(add_tool: Callable[[McpTool], None]) -> None:
    """向 McpServer 注册魔镜界面控制工具。"""

    async def next_page(args: dict[str, Any]) -> bool:
        try:
            await asyncio.to_thread(_http_get, "/mirror/action", {"action": "next"})
            logger.info("[MirrorTools] 语音翻页：下一页")
            return True
        except Exception as e:
            logger.error(f"[MirrorTools] 下一页失败: {e}", exc_info=True)
            return False

    async def prev_page(args: dict[str, Any]) -> bool:
        try:
            await asyncio.to_thread(_http_get, "/mirror/action", {"action": "prev"})
            logger.info("[MirrorTools] 语音翻页：上一页")
            return True
        except Exception as e:
            logger.error(f"[MirrorTools] 上一页失败: {e}", exc_info=True)
            return False

    async def go_home(args: dict[str, Any]) -> bool:
        try:
            await asyncio.to_thread(_http_get, "/mirror/action", {"action": "home"})
            logger.info("[MirrorTools] 语音翻页：回到首页")
            return True
        except Exception as e:
            logger.error(f"[MirrorTools] 回首页失败: {e}", exc_info=True)
            return False

    async def goto_page(args: dict[str, Any]) -> bool:
        try:
            page = int(args.get("page", 0))
            await asyncio.to_thread(
                _http_get, "/mirror/action", {"action": "goto", "page": page}
            )
            logger.info(f"[MirrorTools] 语音翻页：跳到第 {page} 页")
            return True
        except Exception as e:
            logger.error(f"[MirrorTools] 跳页失败: {e}", exc_info=True)
            return False

    async def add_memo(args: dict[str, Any]) -> bool:
        try:
            item = str(args.get("item", "")).strip()
            if not item:
                logger.warning("[MirrorTools] 备忘内容为空，未添加")
                return False
            level = str(args.get("level", "INFO")).upper()
            if level not in ("INFO", "WARNING"):
                level = "INFO"
            await asyncio.to_thread(
                _http_get,
                "/AddMemo",
                {"memoTitle": MEMO_TITLE, "item": item, "level": level},
            )
            logger.info(f"[MirrorTools] 已添加备忘: {item}")
            return True
        except Exception as e:
            logger.error(f"[MirrorTools] 添加备忘失败: {e}", exc_info=True)
            return False

    async def remove_memo(args: dict[str, Any]) -> bool:
        try:
            target = str(args.get("target", "")).strip()
            if not target:
                logger.warning("[MirrorTools] 未指定要删除的备忘")
                return False
            await asyncio.to_thread(
                _http_get,
                "/RemoveMemo",
                {"memoTitle": MEMO_TITLE, "item": target},
            )
            logger.info(f"[MirrorTools] 删除备忘: {target}")
            return True
        except Exception as e:
            logger.error(f"[MirrorTools] 删除备忘失败: {e}", exc_info=True)
            return False

    tools: list[McpTool] = [
        McpTool(
            "self.mirror.next_page",
            (
                "Switch the MagicMirror to the NEXT page (forward one page).\n"
                "USE when the user says: '下一页', '翻到下一页', '往后翻', '下一个页面', "
                "'next page', 'go forward'.\n"
                "No parameters needed."
            ),
            PropertyList(),
            next_page,
        ),
        McpTool(
            "self.mirror.prev_page",
            (
                "Switch the MagicMirror to the PREVIOUS page (back one page).\n"
                "USE when the user says: '上一页', '翻到上一页', '往前翻', '返回上一页', "
                "'previous page', 'go back'.\n"
                "No parameters needed."
            ),
            PropertyList(),
            prev_page,
        ),
        McpTool(
            "self.mirror.go_home",
            (
                "Return the MagicMirror to the home (first) page.\n"
                "USE when the user says: '回到首页', '回主页', '回到第一页', 'home page'.\n"
                "No parameters needed."
            ),
            PropertyList(),
            go_home,
        ),
        McpTool(
            "self.mirror.goto_page",
            (
                "Jump directly to a specific page number (0-based).\n"
                "USE only when the user explicitly names a page number, e.g. "
                "'跳到第2页', '打开第三页'.\n"
                "Parameter:\n"
                "- page: Integer, zero-based page index. 0 = first page."
            ),
            PropertyList(
                [Property("page", PropertyType.INTEGER, min_value=0)]
            ),
            goto_page,
        ),
        McpTool(
            "self.mirror.add_memo",
            (
                "Add a memo note to the MagicMirror memo board.\n"
                "USE when the user says: '记一下', '记个备忘', '添加备忘', '提醒我记下来', "
                "'写个便签', 'add a memo/note'. The spoken content after the verb is the memo text.\n"
                "Parameters:\n"
                "- item: String, the memo text to save (required).\n"
                "- level: Optional, 'INFO' (normal) or 'WARNING' (highlighted red). Default INFO."
            ),
            PropertyList(
                [
                    Property("item", PropertyType.STRING),
                    Property("level", PropertyType.STRING, default_value="INFO"),
                ]
            ),
            add_memo,
        ),
        McpTool(
            "self.mirror.remove_memo",
            (
                "Remove a memo note from the MagicMirror memo board.\n"
                "USE when the user says: '删除备忘', '清掉备忘', '删掉便签'.\n"
                "Parameter:\n"
                "- target: String. The memo number shown before an item, or the literal "
                "'ALL' to clear every memo on the board."
            ),
            PropertyList(
                [Property("target", PropertyType.STRING)]
            ),
            remove_memo,
        ),
    ]

    for tool in tools:
        add_tool(tool)
    logger.info("已注册 %d 个魔镜界面控制 MCP 工具（翻页 + 备忘）", len(tools))
