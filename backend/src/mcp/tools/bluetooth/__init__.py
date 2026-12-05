"""蓝牙音频控制 MCP 工具 + 后台服务.

- BluetoothService: 扫描/配对/信任/连接/断开/状态机
- register_bluetooth_tools: 向 McpServer 注册（闭包持有 service，无模块单例）
"""

from .register import register_bluetooth_tools
from .service import BluetoothService

__all__ = ["BluetoothService", "register_bluetooth_tools"]
