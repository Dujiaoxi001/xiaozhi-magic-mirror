"""音量 MCP 工具：由 register_volume_tools 注入 VolumeController，无模块级单例."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

from src.logging import get_logger
from src.mcp.tooling import McpTool, Property, PropertyList, PropertyType

from .volume_controller import VolumeController

logger = get_logger()


def create_volume_controller() -> VolumeController | None:
    """创建音量控制器；依赖不足或初始化失败时返回 None."""
    if not VolumeController.check_dependencies():
        return None
    try:
        return VolumeController()
    except Exception as e:
        logger.error(f"音量控制器初始化失败: {e}", exc_info=True)
        return None


def register_volume_tools(
    add_tool: Callable[[McpTool], None],
    controller: VolumeController | None = None,
) -> None:
    """向 McpServer 注册音量工具（闭包持有 controller，不写全局单例）.

    controller 为 None 时尝试 create_volume_controller()；仍失败则注册
    会返回「不可用」结果的工具，避免工具列表缺失。
    """
    if controller is None:
        controller = create_volume_controller()

    async def set_volume(args: dict[str, Any]) -> bool:
        try:
            volume = args["volume"]
            logger.info(f"[VolumeTools] 设置音量到 {volume}")
            if not (0 <= volume <= 100):
                logger.warning(f"[VolumeTools] 音量值超出范围: {volume}")
                return False
            if controller is None:
                logger.warning("[VolumeTools] 音量控制依赖不完整，无法设置音量")
                return False
            await asyncio.to_thread(controller.set_volume, volume)
            logger.info(f"[VolumeTools] 音量设置成功: {volume}")
            return True
        except KeyError:
            logger.error("[VolumeTools] 缺少volume参数")
            return False
        except Exception as e:
            logger.error(f"[VolumeTools] 设置音量失败: {e}", exc_info=True)
            return False

    async def adjust_volume(args: dict[str, Any]) -> int:
        """相对调节：在工具内部读取当前音量→加减→写回，返回调节后的实际值。

        大模型不需要知道当前音量，也不会把「调大一点」猜成一个绝对数字。
        """
        try:
            if controller is None:
                logger.warning("[VolumeTools] 音量控制依赖不完整，无法调节音量")
                return -1
            direction = str(args.get("direction", "up")).lower()
            step = int(args.get("step", 10))
            step = max(1, min(50, step))
            current = await asyncio.to_thread(controller.get_volume)
            down_words = ("down", "decrease", "quieter", "lower", "smaller", "小", "低", "降", "减")
            is_down = any(w in direction for w in down_words)
            delta = -step if is_down else step
            target = max(0, min(100, current + delta))
            await asyncio.to_thread(controller.set_volume, target)
            actual = await asyncio.to_thread(controller.get_volume)
            logger.info(
                "[VolumeTools] 相对调节音量: 当前 %d %s %d -> 实际 %d",
                current, direction, step, actual,
            )
            return actual
        except Exception as e:
            logger.error(f"[VolumeTools] 相对调节音量失败: {e}", exc_info=True)
            return -1

    async def get_volume(args: dict[str, Any]) -> int:
        try:
            logger.info("[VolumeTools] 获取当前音量")
            if controller is None:
                logger.warning("[VolumeTools] 音量控制依赖不完整，返回默认音量")
                return VolumeController.DEFAULT_VOLUME
            current = await asyncio.to_thread(controller.get_volume)
            logger.info(f"[VolumeTools] 当前音量: {current}")
            return current
        except Exception as e:
            logger.error(f"[VolumeTools] 获取音量失败: {e}", exc_info=True)
            return VolumeController.DEFAULT_VOLUME

    async def get_volume_status(args: dict[str, Any]) -> str:
        try:
            if controller is not None:
                current = await asyncio.to_thread(controller.get_volume)
                status = {
                    "volume": current,
                    "muted": current == 0,
                    "available": True,
                }
            else:
                status = {
                    "volume": 50,
                    "muted": False,
                    "available": False,
                    "reason": "Dependencies not available",
                }
        except Exception as e:
            logger.warning(f"[VolumeTools] 获取音量状态失败: {e}", exc_info=True)
            status = {
                "volume": 50,
                "muted": False,
                "available": False,
                "error": str(e),
            }
        return json.dumps(status, ensure_ascii=False)

    tools: list[McpTool] = [
        McpTool(
            "self.audio_speaker.set_volume",
            (
                "Set the system speaker volume to an EXACT absolute value (0-100).\n"
                "USE ONLY when the user gives a specific number or says mute/unmute.\n"
                "Examples: 'set volume to 50', '音量设为50', '音量调到80', '静音'(volume=0).\n"
                "DO NOT use this for relative requests like '调大一点/小一点', '声音大点/小点', "
                "'turn up/down', 'louder/quieter' without a number — use "
                "self.audio_speaker.adjust_volume for those, it applies the change to the "
                "current level automatically and never needs a guessed number.\n"
                "Parameter:\n"
                "- volume: Integer (0-100). The exact target volume. 0 = mute."
            ),
            PropertyList(
                [Property("volume", PropertyType.INTEGER, min_value=0, max_value=100)]
            ),
            set_volume,
        ),
        McpTool(
            "self.audio_speaker.adjust_volume",
            (
                "Adjust the system speaker volume RELATIVE to its current level.\n"
                "USE for any request to make it louder/quieter WITHOUT an exact number: "
                "'音量调大一点/小一点', '声音大点/小点', '调高/调低音量', 'turn volume up/down', "
                "'louder/quieter', 'increase/decrease volume'.\n"
                "This tool reads the current volume and applies the change internally — "
                "do NOT read the current volume first, do NOT guess a target number.\n"
                "Parameters:\n"
                "- direction: 'up' to make louder, 'down' to make quieter.\n"
                "- step: Integer (1-50) percent to change. Use 10 for vague '一点', "
                "20 for '大点/多点', 5 for '稍微'.\n"
                "Returns the resulting volume (0-100)."
            ),
            PropertyList(
                [
                    Property("direction", PropertyType.STRING, default_value="up"),
                    Property("step", PropertyType.INTEGER, default_value=10, min_value=1, max_value=50),
                ]
            ),
            adjust_volume,
        ),
        McpTool(
            "self.audio_speaker.get_volume",
            (
                "Get the current system speaker volume level.\n"
                "Use when user asks about: current volume, volume level, how loud, what's the volume.\n"
                "Examples: 'what is the current volume?', 'how loud is it?', 'check volume level', "
                "'现在音量多少?', '查看音量', '音量是多少'.\n"
                "Returns: Integer (0-100) representing the current volume level."
            ),
            PropertyList(),
            get_volume,
        ),
        McpTool(
            "self.audio_speaker.get_volume_status",
            (
                "Get detailed speaker volume status including whether audio output is muted and "
                "whether the volume controller dependencies are available. Returns a JSON payload "
                "with fields: volume (0-100), muted (bool), available (bool), reason/error(optional)."
            ),
            PropertyList(),
            get_volume_status,
        ),
    ]

    for tool in tools:
        add_tool(tool)
    logger.info(
        "已注册 %d 个音量 MCP 工具（注入 VolumeController, available=%s）",
        len(tools),
        controller is not None,
    )
