"""Linux 音量后端（pactl / wpctl / amixer）."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

from src.logging import get_logger

logger = get_logger()

DEFAULT_VOLUME = 70

# 板载/非外接输出声卡的 id 前缀，探测 amixer 目标时优先排除
_NON_PREFERRED_IDS = ("vc4hdmi", "headphones", "bcm2835")


def _run_command(
    cmd: list[str], *, check: bool = False
) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=check)
    except Exception as e:
        logger.debug(f"执行命令失败 {' '.join(cmd)}: {e}")
        return None


class LinuxVolumeBackend:
    def __init__(self) -> None:
        self.linux_tool: str | None = None
        self._amixer_card: str | None = None
        self._amixer_control: str | None = None
        self._init()

    def _init(self) -> None:
        self.linux_tool = self._pick_tool()

        if not self.linux_tool:
            logger.error("未找到可用的Linux音量控制工具 (pactl/wpctl/amixer)")
            raise Exception("未找到可用的Linux音量控制工具")

        if self.linux_tool == "amixer":
            self._detect_amixer_device()

        logger.debug(f"Linux音量控制初始化成功，使用: {self.linux_tool}")

    @staticmethod
    def _pick_tool() -> str | None:
        """选择实际可用的音量工具；二进制存在但守护进程未运行时跳过。"""
        if shutil.which("pactl"):
            probe = _run_command(["pactl", "info"])
            if probe and probe.returncode == 0:
                return "pactl"
            logger.debug("pactl 已安装但 PulseAudio 不可用，改用其他后端")
        if shutil.which("wpctl"):
            probe = _run_command(["wpctl", "status"])
            if probe and probe.returncode == 0:
                return "wpctl"
            logger.debug("wpctl 已安装但 WirePlumber 不可用，改用其他后端")
        if shutil.which("amixer"):
            return "amixer"
        return None

    # ---------- amixer 设备探测 ----------
    def _detect_amixer_device(self) -> None:
        """探测可用的 ALSA 播放声卡与控件。

        部分 USB 声卡没有 Master、只有 PCM；同时需排除板载耳机/HDMI。
        探测结果缓存到 ``self._amixer_card`` / ``self._amixer_control``。
        """
        priority = ("Master", "PCM", "Speaker", "Headphone", "Front", "Line")
        preferred: list[tuple[str, str]] = []
        fallback: list[tuple[str, str]] = []

        for card in range(0, 8):
            res = _run_command(["amixer", "-c", str(card), "scontrols"])
            if not res or res.returncode != 0:
                continue
            controls = re.findall(r"Simple mixer control '([^']+)',\d+", res.stdout)
            if not controls:
                continue
            picked = next((c for c in priority if c in controls), controls[0])
            entry = (str(card), picked)
            if self._is_preferred_card(self._read_card_id(card)):
                preferred.append(entry)
            else:
                fallback.append(entry)

        if preferred:
            self._amixer_card, self._amixer_control = preferred[0]
        elif fallback:
            self._amixer_card, self._amixer_control = fallback[0]
        else:
            self._amixer_card, self._amixer_control = None, "Master"
        logger.debug(
            f"amixer 探测结果: card={self._amixer_card} control={self._amixer_control}"
        )

    @staticmethod
    def _read_card_id(card: int) -> str:
        try:
            return Path(f"/proc/asound/card{card}/id").read_text().strip().lower()
        except Exception:
            return ""

    @staticmethod
    def _is_preferred_card(card_id: str) -> bool:
        if not card_id:
            return False
        return not card_id.startswith(_NON_PREFERRED_IDS)

    # ---------- 对外接口 ----------
    def get_volume(self) -> int:
        tool = self.linux_tool
        if tool == "pactl":
            return self._get_pactl()
        if tool == "wpctl":
            return self._get_wpctl()
        if tool == "amixer":
            return self._get_amixer()
        return DEFAULT_VOLUME

    def set_volume(self, volume: int) -> None:
        tool = self.linux_tool
        if tool == "pactl":
            self._set_pactl(volume)
        elif tool == "wpctl":
            self._set_wpctl(volume)
        elif tool == "amixer":
            self._set_amixer(volume)

    # ---------- pactl ----------
    def _get_pactl(self) -> int:
        try:
            default = _run_command(["pactl", "get-default-sink"])
            sink = default.stdout.strip() if default and default.returncode == 0 else ""
            result = _run_command(["pactl", "list", "sinks"])
            if result and result.returncode == 0:
                # 优先解析默认 sink（蓝牙/板载跟随切换），避免读到列表里第一条其他声卡
                if sink:
                    block = result.stdout.split("Name: " + sink)
                    if len(block) > 1:
                        match = re.search(r"Volume:.*?(\d+)%", block[1])
                        if match:
                            volume = int(match.group(1))
                            logger.debug(f"pactl获取音量成功: {volume}% ({sink})")
                            return volume
                for line in result.stdout.split("\n"):
                    if "Volume:" in line:
                        match = re.search(r"(\d+)%", line)
                        if match:
                            volume = int(match.group(1))
                            logger.debug(f"pactl获取音量成功: {volume}%")
                            return volume
                logger.warning("pactl输出中未找到音量信息")
            else:
                logger.warning(
                    f"pactl命令执行失败: {result.returncode if result else 'None'}"
                )
        except Exception as e:
            logger.warning(f"通过pactl获取音量失败: {e}", exc_info=True)
        return DEFAULT_VOLUME

    def _set_pactl(self, volume: int) -> None:
        try:
            result = _run_command(
                ["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{volume}%"]
            )
            if result and result.returncode == 0:
                logger.debug(f"pactl设置音量成功: {volume}%")
            else:
                logger.warning(
                    f"pactl设置音量失败: {result.returncode if result else 'None'}"
                )
        except Exception as e:
            logger.warning(f"通过pactl设置音量失败: {e}", exc_info=True)

    # ---------- wpctl ----------
    def _get_wpctl(self) -> int:
        try:
            result = _run_command(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"])
            if result and result.returncode == 0:
                match = re.search(r"(\d+\.?\d*)", result.stdout)
                if match:
                    volume = int(float(match.group(1)) * 100)
                    logger.debug(f"wpctl获取音量成功: {volume}%")
                    return volume
                logger.warning(f"wpctl输出格式无法解析: {result.stdout}")
            else:
                logger.warning(
                    f"wpctl命令执行失败: {result.returncode if result else 'None'}"
                )
        except Exception as e:
            logger.warning(f"通过wpctl获取音量失败: {e}", exc_info=True)
        return DEFAULT_VOLUME

    def _set_wpctl(self, volume: int) -> None:
        try:
            result = _run_command(
                [
                    "wpctl",
                    "set-volume",
                    "@DEFAULT_AUDIO_SINK@",
                    f"{volume / 100.0:.2f}",
                ]
            )
            if result and result.returncode == 0:
                logger.debug(f"wpctl设置音量成功: {volume}%")
            else:
                logger.warning(
                    f"wpctl设置音量失败: {result.returncode if result else 'None'}"
                )
        except Exception as e:
            logger.warning(f"通过wpctl设置音量失败: {e}", exc_info=True)

    # ---------- amixer ----------
    def _amixer_command(self, *args: str) -> list[str]:
        cmd: list[str] = ["amixer"]
        if self._amixer_card is not None:
            cmd += ["-c", self._amixer_card]
        cmd += list(args)
        return cmd

    def _get_amixer(self) -> int:
        try:
            result = _run_command(
                self._amixer_command("get", self._amixer_control or "Master")
            )
            if result and result.returncode == 0:
                match = re.search(r"\[(\d+)%\]", result.stdout)
                if match:
                    volume = int(match.group(1))
                    logger.debug(f"amixer获取音量成功: {volume}%")
                    return volume
                logger.warning(f"amixer输出格式无法解析: {result.stdout}")
            else:
                logger.warning(
                    f"amixer读取失败: {result.returncode if result else 'None'}"
                )
        except Exception as e:
            logger.warning(f"通过amixer获取音量失败: {e}", exc_info=True)
        return DEFAULT_VOLUME

    def _set_amixer(self, volume: int) -> None:
        try:
            result = _run_command(
                self._amixer_command(
                    "sset", self._amixer_control or "Master", f"{volume}%"
                )
            )
            if result and result.returncode == 0:
                logger.debug(f"amixer设置音量成功: {volume}%")
            else:
                logger.warning(
                    f"amixer设置音量失败: {result.returncode if result else 'None'}"
                )
        except Exception as e:
            logger.warning(f"通过amixer设置音量失败: {e}", exc_info=True)
