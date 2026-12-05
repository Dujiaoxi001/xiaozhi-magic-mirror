"""屏幕显示控制（PIR 人体传感器 + 昼夜静默计时 + 语音开关）。"""
from .register import register_screen_tools
from .service import ScreenService

__all__ = ["ScreenService", "register_screen_tools"]
