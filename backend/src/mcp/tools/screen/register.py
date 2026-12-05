"""屏幕显示控制 MCP 工具（语音开关屏 / 恢复自动）。"""
from __future__ import annotations

from collections.abc import Callable

from src.logging import get_logger
from src.mcp.tooling import McpTool, Property, PropertyList, PropertyType

from .service import ScreenService

logger = get_logger()

_OFF_WORDS = ("off", "close", "blank", "关闭", "关屏", "熄屏", "黑屏")
_ON_WORDS = ("on", "open", "wake", "打开", "开屏", "亮屏", "恢复显示")
_AUTO_WORDS = ("auto", "resume", "自动", "恢复自动")


def register_screen_tools(
    add_tool: Callable[[McpTool], None], service: ScreenService
) -> None:
    """向 McpServer 注册屏幕控制工具。"""

    async def set_screen(args: dict) -> str:
        a = args or {}
        action = str(a.get("action", a.get("state", ""))).strip().lower()
        if not action:
            return "请说明是要关闭屏幕、打开屏幕，还是恢复自动模式。"
        if action in _OFF_WORDS or "关" in action or "黑" in action or "照镜子" in action:
            return await service.turn_off()
        if action in _AUTO_WORDS or "自动" in action:
            return await service.resume_auto()
        if action in _ON_WORDS or "开" in action or "亮" in action:
            return await service.turn_on()
        return "请说明是要关闭屏幕、打开屏幕，还是恢复自动模式。"

    tools: list[McpTool] = [
        McpTool(
            "set_screen",
            (
                "控制魔法镜子屏幕的真正熄灭与点亮（关闭 HDMI 输出、熄灭 LCD 背光），"
                "只影响屏幕显示，不影响音乐、音量、提醒、闹钟和语音功能。"
                "用户说'关闭屏幕'、'关屏'、'把屏幕关了'、'黑屏'、'熄屏'、"
                "'我要照镜子'、'只想用镜子'、'让屏幕别显示'时，action 传 off："
                "屏幕背光立即熄灭，人体感应暂时停用，直到用户再说打开屏幕。"
                "用户说'打开屏幕'、'开屏'、'亮屏'、'把屏幕打开'、'恢复显示'时，"
                "action 传 on：屏幕背光重新点亮并恢复人体感应自动模式。"
                "用户说'恢复自动'、'让屏幕自动'时，action 传 auto。"
                "不要因为'关灯'、'关音乐'、'关闭提醒'等其它请求调用本工具。"
            ),
            PropertyList([
                Property("action", PropertyType.STRING, default_value="off"),
            ]),
            set_screen,
        ),
    ]

    for tool in tools:
        add_tool(tool)
    logger.info(f"已注册 {len(tools)} 个屏幕控制 MCP 工具")
