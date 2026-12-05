"""蓝牙音频控制 MCP 工具注册.

闭包持有 BluetoothService 实例，不写模块级单例。工具结果回传云端大模型，
由大模型组织语言播报；候选设备列表以序号+名称形式返回，便于语音选择。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from src.logging import get_logger
from src.mcp.tooling import McpTool, Property, PropertyList, PropertyType

from .service import BluetoothService

logger = get_logger()


def _format_devices(snapshot: dict[str, Any]) -> str:
    """把候选设备列表拼成大模型可读的中文文案."""
    devices = snapshot.get("devices") or []
    if not devices:
        return snapshot.get("message") or "暂无可选蓝牙设备。"
    lines = [f"{d['index']}. {d['name']}" + ("（已配对）" if d.get("paired") else "")
             for d in devices]
    head = snapshot.get("message") or "发现以下蓝牙设备："
    return head + "\n" + "\n".join(lines)


def register_bluetooth_tools(
    add_tool: Callable[[McpTool], None], service: BluetoothService
) -> None:
    """向 McpServer 注册蓝牙连接/断开/状态工具."""

    async def scan(args: dict[str, Any]) -> str:
        logger.info("[BluetoothTools] 触发蓝牙扫描")
        snap = await service.scan()
        return _format_devices(snap)

    async def pick(args: dict[str, Any]) -> str:
        a = args or {}
        index = a.get("index")
        name = a.get("name")
        mac = a.get("mac")
        if index is not None:
            try:
                index = int(index)
            except (TypeError, ValueError):
                index = None
        logger.info(f"[BluetoothTools] 选择设备 index={index} name={name} mac={mac}")
        snap = await service.pick(index=index, name=name, mac=mac)
        if snap.get("state") == "connected":
            cur = snap.get("current") or {}
            return f"已连接蓝牙音箱 {cur.get('name', '')}，声音已切换到蓝牙输出。"
        return snap.get("message") or "蓝牙连接未成功，请查看屏幕提示。"

    async def disconnect(args: dict[str, Any]) -> str:
        logger.info("[BluetoothTools] 断开蓝牙")
        snap = await service.disconnect()
        return snap.get("message") or "已断开蓝牙。"

    async def status(args: dict[str, Any]) -> str:
        snap = await service.status()
        return json.dumps(snap, ensure_ascii=False)

    tools: list[McpTool] = [
        McpTool(
            "self.bluetooth.scan",
            (
                "Scan nearby Bluetooth audio devices and list them for the user to pick.\n"
                "USE when the user wants to connect/pair a Bluetooth speaker or headset: "
                "'连接蓝牙', '配对蓝牙音箱', '搜一下蓝牙设备', 'connect bluetooth speaker', "
                "'pair headphones'.\n"
                "Returns the discovered devices numbered 1,2,3... with their names. "
                "After this, ask the user which one to connect, then call bluetooth.pick."
            ),
            PropertyList(),
            scan,
        ),
        McpTool(
            "self.bluetooth.pick",
            (
                "Connect to a previously scanned Bluetooth device by its number, name, or MAC.\n"
                "Call AFTER bluetooth.scan when the user answers which device they want: "
                "'第一个', '连第二个', '连 JBL', '连接漫步者', 'the first one', "
                "pick by index when the user says a number/ordinal; otherwise match the name.\n"
                "Parameters (provide at least one):\n"
                "- index: Integer, 1-based position in the scanned list.\n"
                "- name: String, device name or partial name to match.\n"
                "- mac: String, exact MAC address if known."
            ),
            PropertyList(
                [
                    Property("index", PropertyType.INTEGER, default_value=None),
                    Property("name", PropertyType.STRING, default_value=None),
                    Property("mac", PropertyType.STRING, default_value=None),
                ]
            ),
            pick,
        ),
        McpTool(
            "self.bluetooth.disconnect",
            (
                "Disconnect the currently connected Bluetooth audio device.\n"
                "USE for: '断开蓝牙', '关掉蓝牙音箱', '断开耳机', 'disconnect bluetooth'."
            ),
            PropertyList(),
            disconnect,
        ),
        McpTool(
            "self.bluetooth.status",
            (
                "Get current Bluetooth state, the active device, and the scanned candidate list. "
                "Returns a JSON payload with state/message/current/devices/default_sink."
            ),
            PropertyList(),
            status,
        ),
    ]

    for tool in tools:
        add_tool(tool)
    logger.info("已注册 %d 个蓝牙 MCP 工具", len(tools))
