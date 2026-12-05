"""
mirror_mcp_tools.py — 魔镜专用 MCP 工具

这些工具允许 AI 语音助手直接控制 MagicMirror 界面：
- 切换视图 (天气/日历/音乐/新闻)
- 播放音乐并自动切换面板
- 显示通知消息
- 调节屏幕亮度

工具通过 py-xiaozhi 的 MCP Server 注册，
调用时通过 EventBus 通知 MirrorBridge → stdout → node_helper → 前端
"""

import json
import asyncio
from typing import Any, Dict, Optional

# ==================== 工具定义 ====================

MIRROR_TOOLS = [
    {
        "name": "mirror_switch_view",
        "description": "切换魔镜显示视图。可用视图: home(主页), weather(天气), calendar(日历), news(新闻), music(音乐), camera(摄像头), clock(时钟), custom(自定义)",
        "parameters": {
            "type": "object",
            "properties": {
                "view": {
                    "type": "string",
                    "description": "目标视图名称",
                    "enum": ["home", "weather", "calendar", "news", "music", "camera", "clock", "custom"],
                },
                "data": {
                    "type": "object",
                    "description": "传递给视图的额外数据 (可选)",
                },
            },
            "required": ["view"],
        },
    },
    {
        "name": "mirror_play_music",
        "description": "在魔镜上播放音乐并自动切换到音乐面板。支持搜索并播放指定歌曲或歌手的音乐。",
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "歌曲名称 (可选)"},
                "artist": {"type": "string", "description": "歌手名称 (可选)"},
                "query": {"type": "string", "description": "搜索关键词"},
                "cover_url": {"type": "string", "description": "封面图片URL (可选)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "mirror_pause_music",
        "description": "暂停魔镜上正在播放的音乐",
        "parameters": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "mirror_show_message",
        "description": "在魔镜屏幕上显示一条通知消息",
        "parameters": {
            "type": "object",
            "properties": {
                "message": {"type": "string", "description": "要显示的消息内容"},
                "duration": {"type": "number", "description": "显示时长(毫秒), 默认5000"},
                "type": {
                    "type": "string",
                    "description": "消息类型: info/warning/success/error",
                    "enum": ["info", "warning", "success", "error"],
                },
            },
            "required": ["message"],
        },
    },
    {
        "name": "mirror_set_brightness",
        "description": "调节魔镜屏幕亮度",
        "parameters": {
            "type": "object",
            "properties": {
                "level": {
                    "type": "number",
                    "description": "亮度级别 0-100",
                    "minimum": 0,
                    "maximum": 100,
                },
                "auto_adjust": {
                    "type": "boolean",
                    "description": "是否根据时间自动调节 (白天亮/夜晚暗)",
                },
            },
            "required": ["level"],
        },
    },
    {
        "name": "mirror_show_weather",
        "description": "在魔镜上显示天气详情页面",
        "parameters": {
            "type": "object",
            "properties": {
                "location": {"type": "string", "description": "城市名称 (可选)"},
                "days": {
                    "type": "number",
                    "description": "预报天数 1-7",
                    "minimum": 1,
                    "maximum": 7,
                },
            },
        },
    },
    {
        "name": "mirror_take_screenshot",
        "description": "截取魔镜当前屏幕画面",
        "parameters": {
            "type": "object",
            "properties": {
                "save_path": {"type": "string", "description": "保存路径 (可选)"},
            },
        },
    },
    {
        "name": "mirror_voice_feedback",
        "description": "让魔镜通过语音播报一条消息 (同时显示在屏幕上)",
        "parameters": {
            "type": "object",
            "properties": {
                "message": {"type": "string", "description": "要播报的内容"},
                "show_on_screen": {"type": "boolean", "description": "是否同时在屏幕显示"},
            },
            "required": ["message"],
        },
    },
]


# ==================== 工具执行器 ====================

class MirrorMCPExecutor:
    """
    执行魔镜 MCP 工具调用。

    当 AI 调用工具时，将结果通过 EventBus 广播，
    MirrorBridge 会捕获并转发给前端。
    """

    def __init__(self, event_bus=None, app=None):
        self.event_bus = event_bus
        self.app = app
        self._last_result = None

    async def execute(self, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """执行工具调用"""
        handler_map = {
            "mirror_switch_view": self._switch_view,
            "mirror_play_music": self._play_music,
            "mirror_pause_music": self._pause_music,
            "mirror_show_message": self._show_message,
            "mirror_set_brightness": self._set_brightness,
            "mirror_show_weather": self._show_weather,
            "mirror_take_screenshot": self._take_screenshot,
            "mirror_voice_feedback": self._voice_feedback,
        }

        handler = handler_map.get(tool_name)
        if not handler:
            return {"success": False, "error": f"Unknown tool: {tool_name}"}

        try:
            result = await handler(arguments)
            self._last_result = result
            return result
        except Exception as e:
            return {"success": False, "error": str(e)}

    # ---- 工具实现 ----

    async def _switch_view(self, args: Dict) -> Dict:
        view = args.get("view", "home")
        data = args.get("data", {})

        if self.event_bus:
            await self.event_bus.publish("mcp_tool_call", {
                "name": "mirror_switch_view",
                "arguments": args,
            })
            await self.event_bus.publish("view_switch_request", {
                "view": view,
                "data": data,
            })

        return {"success": True, "view": view, "message": f"已切换到{view}视图"}

    async def _play_music(self, args: Dict) -> Dict:
        query = args.get("query", "")
        title = args.get("title", "")
        artist = args.get("artist", "")

        # 如果有 py-xiaozhi 内置的音乐播放器，委托给它
        if self.app and hasattr(self.app, "music_player"):
            try:
                result = await self.app.music_player.play(query)
                music_info = {
                    "title": result.get("title", title),
                    "artist": result.get("artist", artist),
                    "cover": result.get("cover", args.get("cover_url", "")),
                    "progress": 0,
                }
            except Exception:
                music_info = {
                    "title": title or query,
                    "artist": artist,
                    "cover": args.get("cover_url", ""),
                    "progress": 0,
                }
        else:
            music_info = {
                "title": title or query,
                "artist": artist,
                "cover": args.get("cover_url", ""),
                "progress": 0,
            }

        if self.event_bus:
            await self.event_bus.publish("mcp_tool_call", {
                "name": "mirror_play_music",
                "arguments": args,
            })
            await self.event_bus.publish("music_state_changed", {
                **music_info,
                "playing": True,
            })

        return {"success": True, "music": music_info, "message": f"正在播放: {title or query}"}

    async def _pause_music(self, args: Dict) -> Dict:
        if self.app and hasattr(self.app, "music_player"):
            try:
                await self.app.music_player.pause()
            except Exception:
                pass

        if self.event_bus:
            await self.event_bus.publish("mcp_tool_call", {
                "name": "mirror_pause_music",
                "arguments": {},
            })
            await self.event_bus.publish("music_stopped", {})

        return {"success": True, "message": "音乐已暂停"}

    async def _show_message(self, args: Dict) -> Dict:
        message = args.get("message", "")
        duration = args.get("duration", 5000)
        msg_type = args.get("type", "info")

        if self.event_bus:
            await self.event_bus.publish("mcp_tool_call", {
                "name": "mirror_show_message",
                "arguments": args,
            })
            await self.event_bus.publish("notification_request", {
                "message": message,
                "duration": duration,
                "type": msg_type,
            })

        return {"success": True, "message": f"已显示通知: {message}"}

    async def _set_brightness(self, args: Dict) -> Dict:
        level = max(0, min(100, args.get("level", 50)))
        auto = args.get("auto_adjust", False)

        if self.event_bus:
            await self.event_bus.publish("mcp_tool_call", {
                "name": "mirror_set_brightness",
                "arguments": args,
            })
            await self.event_bus.publish("brightness_request", {
                "level": level,
                "auto_adjust": auto,
            })

        return {"success": True, "level": level, "message": f"亮度已设为 {level}%"}

    async def _show_weather(self, args: Dict) -> Dict:
        location = args.get("location", "")
        days = args.get("days", 3)

        if self.event_bus:
            await self.event_bus.publish("mcp_tool_call", {
                "name": "mirror_show_weather",
                "arguments": args,
            })
            await self.event_bus.publish("view_switch_request", {
                "view": "weather",
                "data": {"location": location, "days": days},
            })

        return {"success": True, "message": f"正在显示{location or '本地'}天气"}

    async def _take_screenshot(self, args: Dict) -> Dict:
        save_path = args.get("save_path", "/tmp/mirror_screenshot.png")

        # 尝试调用系统截图
        import subprocess
        try:
            subprocess.run(
                ["scrot", save_path], check=True, timeout=5
            )
            success = True
        except (subprocess.SubprocessError, FileNotFoundError):
            # scrot 不可用，尝试其他方法
            try:
                subprocess.run(
                    ["import", "-window", "root", save_path], check=True, timeout=5
                )
                success = True
            except (subprocess.SubprocessError, FileNotFoundError):
                success = False

        if self.event_bus:
            await self.event_bus.publish("mcp_tool_call", {
                "name": "mirror_take_screenshot",
                "arguments": args,
            })

        return {
            "success": success,
            "path": save_path if success else None,
            "message": f"截图已保存到 {save_path}" if success else "截图失败",
        }

    async def _voice_feedback(self, args: Dict) -> Dict:
        message = args.get("message", "")
        show = args.get("show_on_screen", True)

        # 触发 TTS 播报
        if self.event_bus:
            await self.event_bus.publish("tts_request", {
                "text": message,
            })
            if show:
                await self.event_bus.publish("notification_request", {
                    "message": message,
                    "duration": 5000,
                    "type": "info",
                })

        return {"success": True, "message": f"正在播报: {message}"}


# ==================== 注册到 py-xiaozhi MCP Server ====================

def register_mirror_tools(mcp_server, event_bus=None, app=None):
    """
    将魔镜工具注册到 py-xiaozhi 的 MCP Server 中。

    在 launcher.py 中调用此函数:
        from mirror_mcp_tools import register_mirror_tools
        register_mirror_tools(mcp_server, event_bus, app)
    """
    executor = MirrorMCPExecutor(event_bus=event_bus, app=app)

    # 注册工具定义
    for tool_def in MIRROR_TOOLS:
        mcp_server.register_tool(
            name=tool_def["name"],
            description=tool_def["description"],
            parameters=tool_def["parameters"],
            handler=lambda name, args, _executor=executor: _executor.execute(name, args),
        )

    return executor
