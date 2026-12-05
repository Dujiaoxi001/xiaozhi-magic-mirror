"""
MMM-XiaoZhi Python Bridge Package

桥接 py-xiaozhi 核心与 MagicMirror² 前端。
"""

from .launcher import MirrorBridge, main, send_message, log, error
from .mirror_mcp_tools import MirrorMCPExecutor, MIRROR_TOOLS, register_mirror_tools

__all__ = [
    "MirrorBridge",
    "MirrorMCPExecutor",
    "MIRROR_TOOLS",
    "register_mirror_tools",
    "main",
    "send_message",
    "log",
    "error",
]
