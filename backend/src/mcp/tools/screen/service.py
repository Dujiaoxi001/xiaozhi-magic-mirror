"""屏幕显示控制服务.

由 PIR 人体传感器（BCM GPIO17 / 物理 Pin 11）驱动：
  - 白天（07:00-22:00）静默 10 分钟、晚上静默 3 分钟后黑屏
  - 黑屏时检测到人立即亮屏
  - 语音关屏进入 manual_off 锁定，忽略传感器，直到语音开屏或兜底超时

"关屏" = 真正关闭 HDMI 输出：通过 Wayland output power management 协议
（wlopm --off HDMI-A-2）让 LCD 驱动板进入待机、熄灭背光，而不是在前端
盖一层黑色遮罩。wlopm 失败时降级为直接写 DRM dpms 节点（需免密 sudo）。
vcgencmd display_power 在 KMS(VC4) 驱动下无效，不使用。
前端只在原生关屏失败时才显示黑遮罩作为兜底。
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from datetime import datetime
from pathlib import Path

from src.logging import get_logger

logger = get_logger()

EV_SCREEN_STATE = "screen_state"

# ---- 可调参数 ----
PIR_GPIO = 17                 # BCM 编号（物理 Pin 11）
POLL_S = 0.25                 # 传感器轮询间隔
DAY_START_HOUR = 7           # 含
DAY_END_HOUR = 22            # 不含：[07:00, 22:00) 算白天
IDLE_DAY_S = 10 * 60         # 白天静默超时
IDLE_NIGHT_S = 3 * 60        # 晚上静默超时
MANUAL_OFF_MAX_S = 8 * 3600  # 语音关屏兜底：8 小时后自动恢复，防忘记开屏
NATIVE_DPMS = True           # 用 wlopm 真正关闭/点亮 HDMI 输出（非前端遮罩）
WLOPM_BIN = "wlopm"
WAYLAND_DISPLAY = os.environ.get("WAYLAND_DISPLAY") or "wayland-0"
XDG_RUNTIME_DIR = os.environ.get("XDG_RUNTIME_DIR") or "/run/user/1000"
RESYNC_S = 20                # 低频校正：DPMS 被外部改动时重新同步


def _is_day(now: float | None = None) -> bool:
    hour = datetime.fromtimestamp(now if now is not None else time.time()).hour
    return DAY_START_HOUR <= hour < DAY_END_HOUR


def _wlopm_env() -> dict:
    env = os.environ.copy()
    env["WAYLAND_DISPLAY"] = env.get("WAYLAND_DISPLAY") or WAYLAND_DISPLAY
    env["XDG_RUNTIME_DIR"] = env.get("XDG_RUNTIME_DIR") or XDG_RUNTIME_DIR
    return env


def _read_wlopm_state() -> dict | None:
    """返回 {输出名: 'on'/'off'}；查询失败时返回 None。"""
    try:
        r = subprocess.run(
            [WLOPM_BIN, "-j"], capture_output=True, text=True,
            timeout=2.0, env=_wlopm_env(),
        )
        if r.returncode != 0:
            return None
        data = json.loads(r.stdout)
        out: dict[str, str] = {}
        for item in data:
            name = str(item.get("output", "")).strip()
            mode = str(item.get("power-mode", "")).strip().lower()
            if name and mode in ("on", "off"):
                out[name] = mode
        return out or None
    except Exception as e:
        logger.debug(f"wlopm 状态查询失败: {e}")
        return None


def _sysfs_dpms(on: bool) -> bool:
    """兜底：直接写已连接 HDMI 的 DRM dpms 节点（需免密 sudo）。"""
    val = "On" if on else "Off"
    wrote = False
    try:
        for st in sorted(Path("/sys/class/drm").glob("card*-HDMI-A-*/status")):
            try:
                if st.read_text(encoding="utf-8").strip() != "connected":
                    continue
            except Exception:
                continue
            dpms = st.with_name("dpms")
            if not dpms.exists():
                continue
            subprocess.run(
                ["sudo", "-n", "sh", "-c", "echo %s > %s" % (val, str(dpms))],
                capture_output=True, timeout=2.0,
            )
            wrote = True
    except Exception as e:
        logger.debug(f"DRM dpms 兜底失败: {e}")
    if not wrote:
        return False
    try:
        for st in sorted(Path("/sys/class/drm").glob("card*-HDMI-A-*/status")):
            if st.read_text(encoding="utf-8").strip() != "connected":
                continue
            return st.with_name("dpms").read_text(encoding="utf-8").strip() == val
    except Exception:
        return False
    return False


class _PirInput:
    """读取 PIR OUT 电平；优先 lgpio，降级 gpiozero，再降级 pinctrl。"""

    def __init__(self, pin: int = PIR_GPIO) -> None:
        self.pin = pin
        self._backend = "none"
        self._chip = None
        self._dev = None
        self._lg = None
        try:
            import lgpio
            chip = lgpio.gpiochip_open(0)
            lgpio.gpio_claim_input(chip, pin)
            self._chip, self._lg, self._backend = chip, lgpio, "lgpio"
        except Exception as e:
            logger.warning(f"lgpio 初始化失败，尝试 gpiozero: {e}")
        if self._chip is None:
            try:
                import gpiozero
                self._dev = gpiozero.DigitalInputDevice(pin, pull_up=False)
                self._backend = "gpiozero"
            except Exception as e:
                logger.warning(f"gpiozero 初始化失败: {e}")
        logger.info(f"PIR 输入后端={self._backend} GPIO{pin}")

    def read(self) -> bool:
        """True = 检测到人；读取失败时保守返回 False。"""
        try:
            if self._chip is not None:
                return bool(self._lg.gpio_read(self._chip, self.pin))
            if self._dev is not None:
                return bool(self._dev.value)
            r = subprocess.run(
                ["pinctrl", "lev", str(self.pin)],
                capture_output=True, text=True, timeout=1.0,
            )
            return r.stdout.strip() == "1"
        except Exception:
            return False

    def close(self) -> None:
        try:
            if self._chip is not None and self._lg is not None:
                self._lg.gpio_free(self._chip, self.pin)
                self._lg.gpiochip_close(self._chip)
        except Exception:
            pass
        try:
            if self._dev is not None:
                self._dev.close()
        except Exception:
            pass
        self._chip = self._dev = self._lg = None


class ScreenService:
    """单例式屏幕控制服务，由容器持有，MCP 工具闭包注入。"""

    def __init__(self, event_bus) -> None:
        self._eb = event_bus
        self._task: asyncio.Task | None = None
        self._pir: _PirInput | None = None
        self.screen_on = True
        self.mode = "auto"  # auto | manual_off
        self.last_motion_ts = time.time()
        self.manual_off_ts = 0.0
        self._last_push: dict | None = None
        self._native_ok = True       # 最近一次原生关/开屏是否成功
        self._last_resync_ts = 0.0

    # ---------- 生命周期 ----------
    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._pir = _PirInput()
        # 服务启动时强制点亮：避免上次异常退出留下熄灭的屏幕
        self._native_ok = self._native_power(True)
        self.last_motion_ts = time.time()
        self._task = asyncio.create_task(self._loop(), name="screen:tick")
        await self._push("服务启动，屏幕常亮")
        logger.info(
            "ScreenService 已启动（GPIO17 / 白天 %ds / 晚上 %ds）"
            % (IDLE_DAY_S, IDLE_NIGHT_S)
        )

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        if self._pir is not None:
            self._pir.close()
            self._pir = None
        # 退出时确保屏幕亮着，避免服务异常退出留下熄灭的屏幕
        try:
            self.screen_on = True
            self.mode = "auto"
            self._native_power(True)
            await self._push("服务停止，恢复亮屏")
        except Exception:
            pass
        logger.info("ScreenService 已停止")

    # ---------- 对外 API（MCP 工具调用） ----------
    async def turn_off(self) -> str:
        """语音关屏：锁定，忽略 PIR，直到语音开屏或兜底超时。"""
        self.mode = "manual_off"
        self.manual_off_ts = time.time()
        self.last_motion_ts = time.time()
        await self._apply(False, "语音关闭屏幕")
        return "屏幕已关闭（背光熄灭），人体感应暂时停用。想要重新显示，请说「打开屏幕」。"

    async def turn_on(self) -> str:
        self.mode = "auto"
        self.last_motion_ts = time.time()
        await self._apply(True, "语音打开屏幕")
        return "屏幕已打开（背光点亮），恢复人体感应自动模式。"

    async def resume_auto(self) -> str:
        self.mode = "auto"
        self.last_motion_ts = time.time()
        await self._apply(True, "恢复自动模式")
        return "已恢复自动模式：白天静默10分钟、晚上静默3分钟自动熄屏，检测到人立即亮屏。"

    def status(self) -> dict:
        now = time.time()
        day = _is_day(now)
        return {
            "on": self.screen_on,
            "mode": self.mode,
            "period": "day" if day else "night",
            "idle_s": int(max(0, now - self.last_motion_ts)),
            "threshold_s": IDLE_DAY_S if day else IDLE_NIGHT_S,
        }

    # ---------- 内部 ----------
    def snapshot(self, reason: str) -> dict:
        now = time.time()
        day = _is_day(now)
        return {
            "on": self.screen_on,
            "mode": self.mode,
            "reason": reason,
            "period": "day" if day else "night",
            "threshold_s": IDLE_DAY_S if day else IDLE_NIGHT_S,
            "idle_s": int(max(0, now - self.last_motion_ts)),
            "manual_off": self.mode == "manual_off",
            "native_ok": self._native_ok,
            "ts": round(now, 3),
        }

    async def _push(self, reason: str) -> None:
        data = self.snapshot(reason)
        self._last_push = data
        try:
            await self._eb.emit(EV_SCREEN_STATE, data)
        except Exception as e:
            logger.debug(f"推送屏幕状态失败: {e}")

    async def _apply(self, on: bool, reason: str) -> None:
        prev_on = self.screen_on
        prev_mode = (self._last_push or {}).get("mode")
        self.screen_on = on
        self._native_ok = self._native_power(on)
        if on != prev_on or prev_mode != self.mode or self._last_push is None:
            await self._push(reason)

    def _native_power(self, on: bool) -> bool:
        """真正关闭/点亮屏幕输出，返回是否成功。

        主路径：wlopm（Wayland output power management，labwc/wlroots 支持），
        只切换电源模式、不移除 output，因此不会像 `wlr-randr --off` 那样
        打乱窗口布局。失败或未生效时降级为写 DRM dpms sysfs 节点。
        """
        if not NATIVE_DPMS:
            return False
        target = "on" if on else "off"
        outputs = list((_read_wlopm_state() or {}).keys())
        ok = False
        if outputs:
            for name in outputs:
                try:
                    subprocess.run(
                        [WLOPM_BIN, "--on" if on else "--off", name],
                        capture_output=True, timeout=2.0, env=_wlopm_env(),
                    )
                except Exception as e:
                    logger.debug(f"wlopm {target} {name} 失败: {e}")
            state = _read_wlopm_state()
            ok = bool(state) and all(state.get(n) == target for n in outputs)
            if ok:
                logger.info(
                    "屏幕已%s（wlopm %s: %s）"
                    % ("点亮" if on else "熄灭", target, ", ".join(outputs))
                )
        if not ok:
            ok = _sysfs_dpms(on)
            if ok:
                logger.info("屏幕已%s（DRM dpms 兜底）" % ("点亮" if on else "熄灭"))
        if not ok:
            logger.warning("原生屏幕电源控制失败，前端将用黑遮罩兜底（目标 %s）" % target)
        return ok

    async def _loop(self) -> None:
        try:
            while True:
                now = time.time()
                # 低频校正：若 DPMS 被系统或其它程序改回，按当前意图重新同步
                if now - self._last_resync_ts >= RESYNC_S:
                    self._last_resync_ts = now
                    state = _read_wlopm_state()
                    target = "on" if self.screen_on else "off"
                    if state and any(v != target for v in state.values()):
                        logger.info("检测到屏幕电源被外部改动，重新同步为 %s", target)
                        self._native_ok = self._native_power(self.screen_on)
                level = self._pir.read() if self._pir is not None else False
                if level:
                    self.last_motion_ts = now

                force_on = False
                if (self.mode == "manual_off"
                        and now - self.manual_off_ts >= MANUAL_OFF_MAX_S):
                    self.mode = "auto"
                    self.last_motion_ts = now
                    force_on = True
                    logger.info("语音关屏超过兜底时长，自动恢复自动模式并亮屏")

                if self.mode == "manual_off":
                    desired = False
                elif force_on or level:
                    desired = True
                else:
                    threshold = IDLE_DAY_S if _is_day(now) else IDLE_NIGHT_S
                    desired = (False if now - self.last_motion_ts >= threshold
                               else self.screen_on)

                if desired != self.screen_on:
                    if force_on:
                        reason = "语音关屏兜底超时，自动亮屏"
                    elif desired:
                        reason = "检测到人，立即亮屏"
                    elif self.mode == "manual_off":
                        reason = "语音关屏，保持黑屏"
                    else:
                        reason = "静默超时，自动熄屏"
                    await self._apply(desired, reason)
                elif self._last_push is None:
                    await self._push("状态同步")
                await asyncio.sleep(POLL_S)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"屏幕控制循环异常: {e}", exc_info=True)
