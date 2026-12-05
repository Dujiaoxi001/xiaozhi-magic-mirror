"""计时/闹钟工具 MCP.

- register_reminder_tools: 显式注册
- ReminderService: 容器持有的后台计时服务
"""

from .register import register_reminder_tools
from .service import ReminderService

__all__ = ["register_reminder_tools", "ReminderService"]
