"""蓝牙音频后台服务（扫描 / 配对 / 信任 / 连接 / 断开 / 状态机）.

面向「语音引导式连接蓝牙音箱」闭环：
- 语音触发 ``scan``：扫描附近设备，候选列表存本服务状态机（不依赖大模型记 MAC）；
- 语音 ``pick``：按序号 / 名称 / MAC 选中，未配对则自动 pair → trust → connect，
  连上后经 PipeWire/Pulse 把默认输出 sink 切到蓝牙；
- ``disconnect``：断开当前蓝牙音频；``status``：返回上屏快照。

命令行走 ``bluetoothctl``；权限不足时用免密 ``sudo`` 兜底。所有子进程调用为
同步阻塞方法，由上层经 ``asyncio.to_thread`` 调度，避免阻塞事件循环。
"""

from __future__ import annotations

import asyncio
import re
import subprocess
from typing import Any, Optional

from src.logging import get_logger

logger = get_logger()

_MAC_RE = re.compile(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})")
# 扫描等待秒数（scan on 后给蓝牙栈发现设备的时间）
_SCAN_TIMEOUT_S = 8.0
# 单条 bluetoothctl 命令超时
_CMD_TIMEOUT_S = 10.0
# 自动尝试的常用配对 PIN（多数 SSP 音箱免密；保留占位以便后续 agent 扩展）
_DEFAULT_PINS = ["0000", "1234"]


class BluetoothService:
    """蓝牙音频设备状态机 + 命令封装.

    状态 ``state``:
    - idle: 空闲
    - scanning: 正在扫描
    - choosing: 已列出候选，等待选择
    - connecting: 正在配对/连接
    - connected: 已连接蓝牙音频
    - failed: 上一步失败（message 说明原因）
    """

    def __init__(self, event_bus: Any = None) -> None:
        self._eb = event_bus
        self._lock = asyncio.Lock()
        self.state: str = "idle"
        self.message: str = ""
        self.devices: list[dict[str, Any]] = []
        self.current: Optional[dict[str, Any]] = None
        self._sink_name: str = ""

    # ------------------------------------------------------------------ 命令层
    def _run(self, args: list[str], *, sudo: bool = False) -> tuple[int, str]:
        """执行命令，返回 (returncode, stdout+stderr)。权限不足自动 sudo 兜底一次."""
        cmd = list(args)
        try:
            r = subprocess.run(
                cmd, capture_output=True, text=True, timeout=_CMD_TIMEOUT_S
            )
            out = (r.stdout or "") + (r.stderr or "")
            if r.returncode != 0 and self._is_permission_denied(out) and not sudo:
                return self._run(["sudo", "-n"] + cmd, sudo=True)
            return r.returncode, out
        except FileNotFoundError as e:
            logger.warning(f"命令不存在: {cmd[0]} ({e})")
            return 127, str(e)
        except subprocess.TimeoutExpired:
            logger.warning(f"命令超时: {' '.join(cmd)}")
            return 124, "timeout"
        except Exception as e:
            logger.warning(f"命令执行失败: {' '.join(cmd)} ({e})")
            return 1, str(e)

    @staticmethod
    def _is_permission_denied(out: str) -> bool:
        low = (out or "").lower()
        return any(k in low for k in ("permission", "denied", "not allowed", "access denied"))

    # ------------------------------------------------------------------ 解析层
    @staticmethod
    def _parse_devices(out: str) -> list[dict[str, str]]:
        """解析 ``bluetoothctl devices`` / ``paired-devices`` 输出为 [{mac, name}]."""
        result: list[dict[str, str]] = []
        seen: set[str] = set()
        for line in (out or "").splitlines():
            line = line.strip()
            if not line.startswith("Device "):
                continue
            m = _MAC_RE.search(line)
            if not m:
                continue
            mac = m.group(1).upper()
            if mac in seen:
                continue
            # 名称 = MAC 之后的剩余文本，去掉前后空白
            name = line[m.end():].strip(" \t")
            name = name.strip() or "(未命名设备)"
            seen.add(mac)
            result.append({"mac": mac, "name": name})
        return result

    def _paired_macs(self) -> set[str]:
        rc, out = self._run(["bluetoothctl", "paired-devices"])
        if rc != 0:
            return set()
        return {d["mac"] for d in self._parse_devices(out)}

    def _connected_macs(self) -> set[str]:
        """当前已连接的设备 MAC（逐个 info 查 Connected: yes，数量很少可接受）."""
        rc, out = self._run(["bluetoothctl", "devices"])
        connected: set[str] = set()
        for d in self._parse_devices(out):
            info_rc, info = self._run(["bluetoothctl", "info", d["mac"]])
            if info_rc == 0 and re.search(r"Connected:\s*yes", info):
                connected.add(d["mac"])
        return connected

    # ------------------------------------------------------------------ 快照
    def snapshot(self) -> dict[str, Any]:
        """供前端轮询 / MCP 工具返回的全量快照."""
        devices = []
        paired = self._paired_macs()
        connected = self._connected_macs()
        for i, d in enumerate(self.devices, start=1):
            devices.append(
                {
                    "index": i,
                    "mac": d["mac"],
                    "name": d["name"],
                    "paired": d["mac"] in paired,
                    "connected": d["mac"] in connected,
                }
            )
        return {
            "state": self.state,
            "message": self.message,
            "current": self.current,
            "devices": devices,
            "default_sink": self._default_sink_name(),
        }

    @staticmethod
    def _default_sink_name() -> str:
        try:
            r = subprocess.run(
                ["pactl", "get-default-sink"],
                capture_output=True, text=True, timeout=_CMD_TIMEOUT_S,
            )
            return r.stdout.strip() if r.returncode == 0 else ""
        except Exception:
            return ""

    def _set_state(self, state: str, message: str = "") -> None:
        self.state = state
        self.message = message
        logger.info(f"[Bluetooth] state={state} msg={message}")
        self._push_update()

    def _push_update(self) -> None:
        """事件总线推送快照（备用；前端主走 HTTP 轮询）."""
        if self._eb is None:
            return
        try:
            self._eb.emit("bluetooth_update", self.snapshot())
        except Exception as e:
            logger.debug(f"推送蓝牙状态失败: {e}")

    # ------------------------------------------------------------------ 业务流程
    async def scan(self, timeout: float = _SCAN_TIMEOUT_S) -> dict[str, Any]:
        """扫描附近蓝牙设备，填充候选列表；返回快照."""
        async with self._lock:
            self._set_state("scanning", "正在扫描附近蓝牙设备…")
            await asyncio.to_thread(self._run, ["bluetoothctl", "scan", "on"])
            try:
                await asyncio.sleep(timeout)
            finally:
                await asyncio.to_thread(self._run, ["bluetoothctl", "scan", "off"])

            rc, out = await asyncio.to_thread(self._run, ["bluetoothctl", "devices"])
            devices = self._parse_devices(out)
            # 去掉本机控制器自身（若被列出）
            self.devices = [d for d in devices if not self._is_local_controller(d["mac"])]

            if self.devices:
                self._set_state(
                    "choosing",
                    f"发现 {len(self.devices)} 台蓝牙设备，请说序号或名称选择要连接的音箱。",
                )
            else:
                self._set_state("failed", "附近没有发现蓝牙设备，请确认音箱已开机并进入配对模式。")
            return self.snapshot()

    def _is_local_controller(self, mac: str) -> bool:
        rc, out = self._run(["bluetoothctl", "show"])
        m = _MAC_RE.search(out)
        return bool(m and m.group(1).upper() == mac.upper())

    def _find_candidate(
        self, index: Optional[int] = None, name: Optional[str] = None, mac: Optional[str] = None
    ) -> Optional[dict[str, str]]:
        """按序号(1 起)/名称模糊匹配/MAC 从候选中定位一台."""
        if mac:
            mac_up = mac.upper()
            for d in self.devices:
                if d["mac"].upper() == mac_up:
                    return d
        if index is not None:
            if 1 <= index <= len(self.devices):
                return self.devices[index - 1]
        if name:
            key = name.casefold().strip()
            for d in self.devices:
                if key and (key in d["name"].casefold() or d["name"].casefold() in key):
                    return d
        return None

    async def pick(
        self,
        index: Optional[int] = None,
        name: Optional[str] = None,
        mac: Optional[str] = None,
    ) -> dict[str, Any]:
        """选中候选设备：未配对则 pair → trust → connect，成功切默认 sink."""
        async with self._lock:
            candidate = self._find_candidate(index=index, name=name, mac=mac)
            if candidate is None:
                self._set_state("failed", "没有找到对应的蓝牙设备，请先扫描再选择。")
                return self.snapshot()

            mac = candidate["mac"]
            label = candidate["name"]
            self._set_state("connecting", f"正在连接 {label}…")

            paired = mac in self._paired_macs()
            if not paired:
                ok, msg = await asyncio.to_thread(self._pair_and_trust, mac)
                if not ok:
                    self._set_state("failed", f"配对失败：{msg}")
                    return self.snapshot()

            connected, conn_msg = await asyncio.to_thread(self._connect, mac)
            if not connected:
                self._set_state("failed", f"连接失败：{conn_msg}")
                return self.snapshot()

            self._switch_sink_for(mac)
            self.current = {"mac": mac, "name": label}
            self._set_state("connected", f"已连接蓝牙音箱 {label}，声音已切换到蓝牙。")
            return self.snapshot()

    def _pair_and_trust(self, mac: str) -> tuple[bool, str]:
        """配对并信任；返回 (是否成功, 说明)."""
        rc, out = self._run(["bluetoothctl", "pair", mac])
        if rc != 0 and not self._paired_macs():
            return False, (out.strip().splitlines()[-1] if out.strip() else "配对被拒绝或需要 PIN")
        # 信任设备，便于开机自动回连
        self._run(["bluetoothctl", "trust", mac])
        return True, "paired"

    def _connect(self, mac: str) -> tuple[bool, str]:
        rc, out = self._run(["bluetoothctl", "connect", mac])
        if rc != 0:
            return False, (out.strip().splitlines()[-1] if out.strip() else "连接超时")
        # 二次确认 Connected 状态
        info_rc, info = self._run(["bluetoothctl", "info", mac])
        if info_rc == 0 and re.search(r"Connected:\s*yes", info):
            return True, "connected"
        return False, "未确认连接状态"

    def _switch_sink_for(self, mac: str) -> None:
        """把 PipeWire 默认输出切到对应蓝牙 A2DP sink（若存在）."""
        mac_hex = mac.replace(":", "").lower()
        rc, out = self._run(["pactl", "list", "short", "sinks"])
        target = ""
        for line in (out or "").splitlines():
            if "bluez_output" in line and mac_hex in line.replace(":", ""):
                target = line.split()[1]
                break
        if not target:
            # 兜底：取第一个 bluez_output
            for line in (out or "").splitlines():
                if "bluez_output" in line:
                    target = line.split()[1]
                    break
        if target:
            self._run(["pactl", "set-default-sink", target])
            self._sink_name = target
            logger.info(f"默认输出已切换到蓝牙 sink: {target}")
        else:
            logger.warning("未发现蓝牙 A2DP sink，保持当前默认输出")

    async def disconnect(self) -> dict[str, Any]:
        """断开当前蓝牙音频；默认输出交回 wireplumber 自动回退."""
        async with self._lock:
            cur = self.current
            if cur is None:
                # 没有记录当前设备时，断开所有已连接蓝牙
                for mac in self._connected_macs():
                    await asyncio.to_thread(self._run, ["bluetoothctl", "disconnect", mac])
                self._set_state("idle", "已断开蓝牙。")
                return self.snapshot()

            await asyncio.to_thread(self._run, ["bluetoothctl", "disconnect", cur["mac"]])
            self.current = None
            self._sink_name = ""
            self._set_state("idle", f"已断开 {cur['name']}，输出回到默认设备。")
            return self.snapshot()

    async def status(self) -> dict[str, Any]:
        """返回当前快照（不触发扫描/连接）."""
        return self.snapshot()
