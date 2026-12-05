"""MCP 插件.

管理 MCP 工具和消息处理。McpServer / MusicPlayer 必须由容器注入。
"""

from typing import TYPE_CHECKING, Any, Optional

from src.logging import get_logger
from src.mcp.mcp_server import McpServer
from src.plugins.base import Plugin

if TYPE_CHECKING:
    from src.bootstrap.protocols import PluginCommands, PluginContext
    from src.mcp.tools.music.music_player import MusicPlayer

logger = get_logger()


class McpPlugin(Plugin):
    name = "mcp"
    priority = 20  # 工具注册，需要较早初始化

    def __init__(
        self,
        server: Optional[McpServer] = None,
        music_player: Optional["MusicPlayer"] = None,
        reminder_service=None,
        screen_service=None,
        bluetooth_service=None,
    ) -> None:
        super().__init__()
        if server is None:
            raise ValueError("McpPlugin 需要容器注入的 McpServer")
        if music_player is None:
            raise ValueError("McpPlugin 需要容器注入的 MusicPlayer")
        self._server: McpServer = server
        self._music_player = music_player
        self._reminder_service = reminder_service
        self._screen_service = screen_service
        self._bluetooth_service = bluetooth_service

    async def setup(self, ctx: "PluginContext", cmd: "PluginCommands") -> None:
        await super().setup(ctx, cmd)
        server = self._server

        async def _send(msg: str):
            try:
                await cmd.send_mcp_message(msg)
            except Exception as e:
                logger.error(f"MCP 发送响应失败: {e}", exc_info=True)

        try:
            server.set_send_callback(_send)
            # 摄像头：懒创建一次，挂到 server，供 vision 配置与 take_photo 共用
            from src.mcp.tools.camera import create_camera, register_camera_tools
            from src.mcp.tools.screenshot import register_screenshot_tools

            camera = create_camera()
            server.set_camera(camera)
            register_camera_tools(server.add_tool, camera)
            register_screenshot_tools(server.add_tool, camera)

            server.add_common_tools(music_player=self._music_player)

            # 计时/闹钟工具 + 启动后台服务
            if self._reminder_service is not None:
                from src.mcp.tools.reminder import register_reminder_tools
                register_reminder_tools(server.add_tool, self._reminder_service)
                await self._reminder_service.start()

            # 屏幕显示控制工具 + 启动 PIR / 昼夜计时服务
            if self._screen_service is not None:
                from src.mcp.tools.screen import register_screen_tools
                register_screen_tools(server.add_tool, self._screen_service)
                await self._screen_service.start()

            # 蓝牙音频连接/断开工具（服务无后台循环，仅状态机 + 命令封装）
            if self._bluetooth_service is not None:
                from src.mcp.tools.bluetooth import register_bluetooth_tools
                register_bluetooth_tools(server.add_tool, self._bluetooth_service)
        except Exception as e:
            logger.error(f"MCP 工具注册失败: {e}", exc_info=True)

        try:
            self._music_player.set_event_bus(ctx.event_bus, ctx)
            logger.info("MusicPlayer EventBus 已注入")
        except Exception as e:
            logger.warning(f"设置 MusicPlayer EventBus 失败: {e}", exc_info=True)

    async def on_incoming_json(self, message: Any) -> None:
        if not isinstance(message, dict):
            return
        try:
            if message.get("type") == "mcp":
                payload = message.get("payload")
                if not payload:
                    return
                await self._server.parse_message(payload)
        except Exception as e:
            logger.error(f"MCP 消息处理失败: {e}", exc_info=True)

    def register_resources(self, pool) -> None:
        async def _mcp_cleanup():
            try:
                music_player = self._music_player
                if music_player.is_playing:
                    await music_player.stop()
                music_player.detach()
            except Exception as e:
                logger.debug(f"停止/detach 音乐播放器失败: {e}", exc_info=True)

            try:
                if self._reminder_service is not None:
                    await self._reminder_service.stop()
            except Exception as e:
                logger.debug(f"ReminderService 关闭失败: {e}", exc_info=True)

            try:
                if self._screen_service is not None:
                    await self._screen_service.stop()
            except Exception as e:
                logger.debug(f"ScreenService 关闭失败: {e}", exc_info=True)

            try:
                self._server.detach()
            except Exception as e:
                logger.debug(f"MCP shutdown 清理失败: {e}", exc_info=True)

        pool.register("mcp.server", _mcp_cleanup)
