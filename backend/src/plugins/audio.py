"""音频插件.

负责音频采集、编码、播放和发送。
AudioCodec 经 Events.AUDIO_CODEC_CHANGED 发布，不直连 MusicPlayer。
"""

import asyncio
import os
import re
import subprocess
import time
import wave
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from src.audio_codecs.audio_codec import AudioCodec
from src.constants.constants import AudioConfig
from src.logging import get_logger
from src.plugins.base import Plugin
from src.utils.resource_finder import get_app_root

if TYPE_CHECKING:
    from src.bootstrap.protocols import PluginCommands, PluginContext

logger = get_logger()

MAX_CONCURRENT_AUDIO_SENDS = 4

# 提醒音渐强直接调「系统主音量」（Pulse/PipeWire 默认输出设备），而不是给 PCM 乘数字增益。
# 不绑死 ALSA 声卡编号：无论出声设备是 USB 声卡、蓝牙 A2DP 音箱还是 3.5mm 耳机孔，
# wireplumber 把默认 sink 切到哪个，这里就调哪个的音量；换硬件无需再改代码。
_VOLUME_TARGET = "@DEFAULT_SINK@"
# 启动时把默认输出设备固定到满幅，避免唤醒提示音/语音/音乐被系统层默认音量压低
_BOOT_VOLUME_PCT = 70
_VOLUME_START_PCT = 65      # 起始系统音量：响铃即听得见
_VOLUME_HOLD_S = 3.0        # 前 3 秒保持起始音量
_VOLUME_RAMP_S = 10.0       # 之后 10 秒内升到上限（快速叫醒）
_VOLUME_CEIL_PCT = 80       # 封顶：不到 100%，不盖住人声、不影响唤醒
_VOLUME_DUCK_PCT = 60       # 用户语音交互时临时压低（仍听得见闹钟）
_VOLUME_TTS_PCT = 70        # TTS 播报时临时压低
_VOLUME_DUCK_MAX_S = 8.0    # duck 最长持续秒数；超时无条件恢复渐强，防止状态机卡死
# 闹钟母带平均电平偏低（约 -24dB），喂入前补 +6dB（×1.995），clip 防削波；计时提醒不补
_ALARM_BOOST = float(10 ** (6 / 20))


def _state_name(state) -> str:
    """把状态事件解析为小写状态名。

    state_manager 广播的是 {"old_state":..., "new_state":...}，
    这里同时兼容直接传 DeviceState 枚举或字符串。
    """
    payload = state
    if isinstance(payload, dict):
        payload = payload.get("new_state", "")
    return str(getattr(payload, "value", payload)).lower()


def _is_voice_interaction_state(state) -> bool:
    """LISTENING（用户说话）与 SPEAKING（小智回答）都属于语音交互。"""
    return _state_name(state) in ("listening", "speaking")


def _duck_target_pct(state) -> int | None:
    """把设备状态事件解析成提醒音需要压低到的音量；None 表示无需压低。"""
    name = _state_name(state)
    if name == "listening":
        return _VOLUME_DUCK_PCT
    if name == "speaking":
        return _VOLUME_TTS_PCT
    return None


def _reminder_volume_pct(elapsed: float) -> int:
    """按本次响铃已播放秒数返回系统音量百分比（45 → 78 封顶）。"""
    if elapsed <= _VOLUME_HOLD_S:
        return _VOLUME_START_PCT
    t = (elapsed - _VOLUME_HOLD_S) / _VOLUME_RAMP_S
    if t >= 1.0:
        return _VOLUME_CEIL_PCT
    return int(
        round(_VOLUME_START_PCT + (_VOLUME_CEIL_PCT - _VOLUME_START_PCT) * t)
    )


class AudioPlugin(Plugin):
    name = "audio"
    priority = 10  # 最高优先级，其他插件依赖 audio_codec

    def __init__(self) -> None:
        super().__init__()
        self.codec: AudioCodec | None = None
        self._send_sem = asyncio.Semaphore(MAX_CONCURRENT_AUDIO_SENDS)
        self._in_silence_period = False
        self._reminder_audio_task = None
        # 提醒开始前的系统音量，用于停止后恢复；None 表示未接管/已恢复
        self._reminder_orig_volume: int | None = None
        # 当前实际写入系统音量（用于避免重复调用 pactl）
        self._reminder_applied_pct: int | None = None
        # 非 None 表示因用户语音交互而临时压低的音量值
        self._reminder_ducked: int | None = None
        # duck 生效时刻，用于超时自动恢复（设备状态可能长期停在 LISTENING）
        self._reminder_ducked_at: float | None = None

    async def setup(self, ctx: "PluginContext", cmd: "PluginCommands") -> None:
        await super().setup(ctx, cmd)

        if os.getenv("XIAOZHI_DISABLE_AUDIO") == "1":
            logger.warning("XIAOZHI_DISABLE_AUDIO=1，音频插件以禁用模式运行")
            return

        try:
            self.codec = AudioCodec()
            await self.codec.initialize()
            self.codec.set_encoded_callback(self._on_encoded_audio)
            # 快速状态切换时事件可能丢失，给混音器注入权威状态读取函数兜底。
            self.codec.set_state_provider(ctx.get_device_state)
            # 待机未开上行通道时跳过 Opus 编码，省常驻编码开销。
            self.codec.set_capture_provider(self._should_encode_microphone)

            from src.core.event_bus import Events

            ctx.event_bus.on(Events.CONFIG_CHANGED, self._on_config_changed)
            ctx.event_bus.on(
                Events.AUDIO_DEVICES_REFRESH_REQUEST, self._on_devices_refresh_request
            )
            # 响铃期间用户被唤醒/说话时压低提醒音，保证语音指令能被听清
            ctx.event_bus.on(
                Events.DEVICE_STATE_CHANGED, self._on_device_state_for_duck
            )
            # codec 在 start() 再发布：MusicPlayer 在 McpPlugin.setup 中订阅 EventBus

        except Exception as e:
            logger.error(f"音频插件初始化失败: {e}", exc_info=True)
            self.codec = None
            self.mark_failed()
            raise

    async def start(self) -> None:
        await super().start()
        # 固定出声声卡 PCM 满幅，消除系统层默认音量对提示音的衰减
        self._set_system_volume(_BOOT_VOLUME_PCT)
        if self.codec and not self.failed:
            await self._publish_audio_codec(self.codec)

    async def _publish_audio_codec(self, codec) -> None:
        """向订阅者（如 MusicPlayer）发布 AudioCodec 实例或 None."""
        if not self._ctx or not self._ctx.event_bus:
            logger.warning(
                "无法发布 AUDIO_CODEC_CHANGED：PluginContext / EventBus 未就绪"
            )
            return
        from src.core.event_bus import Events

        try:
            await self._ctx.event_bus.emit(Events.AUDIO_CODEC_CHANGED, codec)
        except Exception as e:
            logger.warning(f"发布 AUDIO_CODEC_CHANGED 失败: {e}", exc_info=True)

    async def _on_device_state_for_duck(self, state=None) -> None:
        """按设备状态驱动音乐闪避，并在提醒音响铃期间临时压低提醒音。

        LISTENING（已唤醒、正在听用户说话）与 SPEAKING（TTS 播报）都属于
        语音交互，音乐在两种状态下都保持压低；回到 IDLE 才恢复。
        提醒音响铃时 LISTENING 压到 45%、SPEAKING 压到 55%，IDLE 恢复渐强曲线。
        """
        if self.codec:
            self.codec.set_voice_interaction_active(
                _is_voice_interaction_state(state)
            )

        task = self._reminder_audio_task
        if task is None or task.done():
            return
        target = _duck_target_pct(state)
        if target is None:
            if self._reminder_ducked is not None or self._reminder_ducked_at is not None:
                self._reminder_ducked = None
                self._reminder_ducked_at = None
                logger.debug("语音交互结束，提醒音恢复渐强音量")
            return
        if self._reminder_ducked == target:
            return
        self._reminder_ducked = target
        self._reminder_ducked_at = time.monotonic()
        if self._set_system_volume(target):
            self._reminder_applied_pct = target
            logger.info("提醒音临时压低到 %d%%（设备状态事件）", target)

    async def _on_config_changed(self, data=None):
        """配置变更时重新加载音频设备（含 PortAudio 重枚举）."""
        if self.codec:
            logger.info("AudioPlugin: 收到配置变更事件，重新加载音频设备")
            await self.codec.reload_devices(reenumerate=True)

    async def _on_devices_refresh_request(self, data=None):
        """设置页请求刷新设备列表：停流 → 重枚举 → 再开流.

        payload 可为 asyncio.Future，完成后 set_result(list_audio_devices 结果)。
        """
        from src.utils.audio_utils import list_audio_devices, refresh_portaudio_devices

        future = data if isinstance(data, asyncio.Future) else None
        result = {"input": [], "output": []}
        try:
            if self.codec:
                # 停流后才能安全 _terminate PortAudio
                self.codec.stop_streams_for_enumeration()
                refresh_portaudio_devices(reinitialize=True)
                result = list_audio_devices(include_virtual=True)
                # 按当前配置重新打开流（名称匹配可能已指向新 index）
                ok = await self.codec.reload_devices(reenumerate=False)
                if not ok:
                    logger.error("AudioPlugin: 设备刷新后重新打开音频流失败")
            else:
                # 无 codec（禁用音频）时仍尽量枚举，供设置页展示
                refresh_portaudio_devices(reinitialize=True)
                result = list_audio_devices(include_virtual=True)
            logger.info(
                "AudioPlugin: 设备刷新完成 "
                f"in={len(result.get('input', []))} out={len(result.get('output', []))}"
            )
        except Exception as e:
            logger.error(f"AudioPlugin: 设备刷新失败: {e}", exc_info=True)
        finally:
            if future is not None and not future.done():
                future.set_result(result)

    async def on_device_state_changed(self, state):
        """
        设备状态变化时处理.

        应答提示音不再挂在这里：TTS 结束会自动回 LISTENING，且重复进入
        LISTENING 时状态相同会被状态管理器去重、不广播，导致第二次唤醒漏响。
        提示音改为唤醒词命中时由 wake_word 插件直接调用 play_wake_chime()。
        """
        if not self.codec:
            return

    def play_wake_chime(self) -> None:
        """唤醒词命中时播放应答音（公开入口，供 wake_word 插件调用）.

        每次本地唤醒词命中都触发，不受设备状态是否已处于 LISTENING 影响；
        同时进入短暂静音期，避免应答音被麦克风回采形成回声。
        """
        if not self.codec:
            return
        self._in_silence_period = True
        self._play_wake_chime()
        asyncio.create_task(self._release_silence_period())

    async def _release_silence_period(self) -> None:
        try:
            await asyncio.sleep(0.2)
        finally:
            self._in_silence_period = False

    def _build_wake_chime(self) -> "np.ndarray":
        """生成唤醒提示音 PCM：温润柔和的两声轻铃，单声道 float32 @ 输出采样率.

        多谐波叠加 + 轻微颤音 + 柔和包络，避免单纯正弦的电子生硬感。
        """
        sr = AudioConfig.OUTPUT_SAMPLE_RATE

        def _tone(freq: float, dur: float, amp: float) -> "np.ndarray":
            n = int(sr * dur)
            t = np.arange(n) / sr
            # 基频 + 二/三/四次谐波，音色更丰满温暖
            wave = (
                np.sin(2 * np.pi * freq * t)
                + 0.40 * np.sin(2 * np.pi * 2 * freq * t)
                + 0.18 * np.sin(2 * np.pi * 3 * freq * t)
                + 0.08 * np.sin(2 * np.pi * 4 * freq * t)
            )
            # 轻微颤音，增加自然活感
            vib = 1.0 + 0.012 * np.sin(2 * np.pi * 5.5 * t)
            wave *= vib
            # 柔和起音、渐弱收尾，避免爆音和硬切
            env = np.ones(n, dtype=np.float32)
            attack = int(0.012 * sr)
            release = int(0.07 * sr)
            if attack > 0:
                env[:attack] = np.linspace(0, 1, attack)
            if 0 < release < n:
                env[-release:] = np.linspace(1, 0, release)
            return (wave * env * amp).astype(np.float32)

        gap = np.zeros(int(0.05 * sr), dtype=np.float32)
        return np.concatenate(
            [
                _tone(760.0, 0.11, 0.30),
                gap,
                _tone(1020.0, 0.17, 0.32),
            ]
        )

    @staticmethod
    def _normalize_chime(pcm: "np.ndarray", peak: float = 0.98) -> "np.ndarray":
        """把提示音峰值归一化到近满幅；静音段原样返回，避免低电平 wav/合成音偏轻。"""
        if pcm is None or len(pcm) == 0:
            return pcm
        mx = float(np.max(np.abs(pcm)))
        if mx <= 1e-6:
            return pcm
        return (pcm * (peak / mx)).astype(np.float32)

    def _play_wake_chime(self) -> None:
        """后台把提示音推入独立提醒音通道，经已绑定的声卡输出.

        优先播放资源 wav（可替换成任意真人/成品应答音效）；
        文件缺失或解码失败时回退到实时合成提示音。
        走 alert FIFO 而非音乐 FIFO：不被音乐闪避增益压制，固定大音量。
        """
        if not self.codec:
            return
        try:
            pcm = self._load_wake_chime_file()
            if pcm is None:
                pcm = self._build_wake_chime()
            pcm = self._normalize_chime(pcm)
            asyncio.create_task(self.codec.play_alert_pcm(pcm))
        except Exception as e:
            logger.debug(f"唤醒提示音播放失败: {e}")

    def _reminder_sound_path(self, kind: str) -> Path:
        file_name = "reminder_alarm.wav" if kind == "alarm" else "reminder_timer.wav"
        return get_app_root() / "assets" / "sounds" / file_name

    def _load_reminder_sound(self, kind: str):
        """读取提醒音 wav 为输出采样率 float32 mono；失败返回 None."""
        path = self._reminder_sound_path(kind)
        if not path.exists():
            logger.debug(f"提醒音文件不存在: {path}")
            return None
        try:
            with wave.open(str(path), "rb") as wf:
                channels = wf.getnchannels()
                sample_width = wf.getsampwidth()
                rate = wf.getframerate()
                n_frames = wf.getnframes()
                raw = wf.readframes(n_frames)
            if sample_width == 2:
                audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
            elif sample_width == 4:
                audio = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
            elif sample_width == 1:
                audio = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
            else:
                logger.debug(f"提醒音 wav 不支持的位深: {sample_width * 8} bit")
                return None
            if channels > 1:
                audio = audio.reshape(-1, channels).mean(axis=1)
            target = AudioConfig.OUTPUT_SAMPLE_RATE
            if rate != target and audio.size:
                new_n = int(len(audio) * target / rate)
                if new_n <= 0:
                    return None
                idx = np.linspace(0, len(audio) - 1, new_n)
                audio = np.interp(idx, np.arange(len(audio)), audio).astype(np.float32)
            return audio
        except Exception as e:
            logger.debug(f"加载提醒音失败: {e}")
            return None

    def _get_system_volume(self) -> int | None:
        """读取当前默认输出设备主音量百分比；失败返回 None。"""
        try:
            r = subprocess.run(
                ["pactl", "get-sink-volume", _VOLUME_TARGET],
                capture_output=True, text=True, timeout=2,
            )
            if r.returncode != 0:
                return None
            m = re.search(r"/\s*(\d+)%", r.stdout)
            return int(m.group(1)) if m else None
        except Exception as e:
            logger.debug(f"读取系统音量失败: {e}")
            return None

    def _set_system_volume(self, pct: int) -> bool:
        """设置当前默认输出设备主音量百分比（同步调用，保证与停止恢复串行）。"""
        pct = max(0, min(100, int(pct)))
        try:
            r = subprocess.run(
                ["pactl", "set-sink-volume", _VOLUME_TARGET, f"{pct}%"],
                capture_output=True, text=True, timeout=2,
            )
            return r.returncode == 0
        except Exception as e:
            logger.debug(f"设置系统音量失败: {e}")
            return False

    def _restore_system_volume(self) -> None:
        """把系统音量恢复到提醒开始前的值（幂等）。"""
        self._reminder_ducked = None
        self._reminder_ducked_at = None
        self._reminder_applied_pct = None
        orig = self._reminder_orig_volume
        if orig is None:
            return
        self._reminder_orig_volume = None
        if self._set_system_volume(orig):
            logger.info(f"提醒停止，系统音量已恢复到 {orig}%")
        else:
            logger.warning(f"提醒停止，但系统音量恢复到 {orig}% 失败")

    async def play_reminder_sound(self, kind: str) -> bool:
        """启动提醒音循环播放（timer/alarm），直到 stop_reminder_sound 被调用。"""
        if not self.codec:
            logger.debug("提醒音跳过：codec 未就绪")
            return False
        path = self._reminder_sound_path(kind)
        if not path.exists():
            logger.debug(f"提醒音文件不存在: {path}")
            return False
        if self._reminder_audio_task and not self._reminder_audio_task.done():
            # 已有提醒音在循环：多个到点事件共用一个循环，由用户统一停止
            logger.debug("已有提醒音循环在播放，跳过重复启动")
            return True
        self._reminder_audio_task = asyncio.create_task(
            self._stream_reminder_sound(kind)
        )
        return True

    def stop_reminder_sound(self) -> bool:
        """立即停止当前提醒音（取消后台流并清空未播放队列）。"""
        task = self._reminder_audio_task
        stopped = False
        if task is not None:
            if not task.done():
                task.cancel()
                stopped = True
            self._reminder_audio_task = None
        if self.codec and self.codec.clear_alert_queue() > 0:
            stopped = True
        self._restore_system_volume()
        if stopped:
            logger.info("提醒音已停止")
        return stopped

    def _pcm_from_wav_bytes(self, raw: bytes, channels: int, sample_width: int, rate: int):
        """把一段 WAV 原始字节解成输出采样率 float32 mono。"""
        if sample_width == 2:
            audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        elif sample_width == 4:
            audio = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
        elif sample_width == 1:
            audio = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
        else:
            return None
        if channels > 1:
            audio = audio.reshape(-1, channels).mean(axis=1)
        target = AudioConfig.OUTPUT_SAMPLE_RATE
        if rate != target and audio.size:
            new_n = int(len(audio) * target / rate)
            if new_n <= 0:
                return None
            idx = np.linspace(0, len(audio) - 1, new_n)
            audio = np.interp(idx, np.arange(len(audio)), audio).astype(np.float32)
        return audio

    async def _stream_reminder_sound(self, kind: str) -> None:
        """无限循环分块喂入提醒音，直到被 stop_reminder_sound 取消。

        每轮重新打开 wav；队列常保持约 2 秒余量，循环衔接处不会断音。
        按「本次响铃开始时间」渐强设置系统主音量：起始 75%（响铃即听得见），
        保持 3 秒后 10 秒内升到 95% 封顶，之后一直以 95% 循环播放，
        不到 100% 以免盖住人声、影响语音唤醒；
        用户语音交互时临时压低到 60%，TTS 播报时压到 70%，且最多压低 8 秒。
        闹钟音效在喂入前补 +6dB 软增益（防削波），计时提醒保持母带电平。
        停止时由 stop_reminder_sound / finally 恢复到提醒开始前的音量。
        """
        path = self._reminder_sound_path(kind)
        rounds = 0
        t0 = time.monotonic()
        orig = self._get_system_volume()
        self._reminder_orig_volume = orig
        volume_ok = orig is not None and self._set_system_volume(_VOLUME_START_PCT)
        if volume_ok:
            logger.info(
                "提醒音系统音量渐强开始：%d%% → %d%% 封顶（约 %g 秒），停止后恢复 %d%%",
                _VOLUME_START_PCT,
                _VOLUME_CEIL_PCT,
                _VOLUME_HOLD_S + _VOLUME_RAMP_S,
                orig,
            )
        else:
            logger.warning("无法控制系统音量，提醒音按当前系统音量播放（不渐强）")
        self._reminder_applied_pct = _VOLUME_START_PCT if volume_ok else None
        self._reminder_ducked = None
        last_set = t0
        full_logged = False
        try:
            while True:
                with wave.open(str(path), "rb") as wf:
                    channels = wf.getnchannels()
                    sample_width = wf.getsampwidth()
                    rate = wf.getframerate()
                    chunk_frames = max(1, int(rate * 0.5))
                    while True:
                        raw = wf.readframes(chunk_frames)
                        if not raw:
                            break
                        pcm = self._pcm_from_wav_bytes(raw, channels, sample_width, rate)
                        if pcm is not None and kind == "alarm":
                            # 闹钟母带偏轻，补 +6dB，clip 防止削波破音
                            pcm = np.clip(pcm * _ALARM_BOOST, -1.0, 1.0)
                        if pcm is not None and self.codec:
                            await self.codec.play_alert_pcm(pcm)
                        # 每约 1 秒更新一次系统音量，避免频繁启动 pactl 进程
                        now = time.monotonic()
                        if volume_ok and now - last_set >= 1.0:
                            # duck 只允许在短时语音交互期间生效。AEC 关闭时扬声器
                            # 串扰会让设备状态长期停在 LISTENING，若不超时就会把
                            # 闹钟音量永久钉在压低值（早上听不见的根因）。
                            if (self._reminder_ducked is not None
                                    and self._reminder_ducked_at is not None
                                    and now - self._reminder_ducked_at >= _VOLUME_DUCK_MAX_S):
                                self._reminder_ducked = None
                                self._reminder_ducked_at = None
                                logger.info(
                                    "提醒音压低超时，恢复渐强音量（设备状态卡在监听）"
                                )
                            pct = _reminder_volume_pct(now - t0)
                            if self._reminder_ducked is not None:
                                pct = min(pct, self._reminder_ducked)
                            if pct != self._reminder_applied_pct:
                                self._set_system_volume(pct)
                                self._reminder_applied_pct = pct
                            last_set = now
                            if pct >= _VOLUME_CEIL_PCT and not full_logged:
                                full_logged = True
                                logger.info(
                                    "提醒音系统音量已达 %d%% 上限，"
                                    "持续循环播放直到用户停止",
                                    _VOLUME_CEIL_PCT,
                                )
                rounds += 1
                logger.debug(f"提醒音第 {rounds} 遍播完，继续循环: {kind}")
        except asyncio.CancelledError:
            logger.info(f"提醒音循环已停止（共播放 {rounds} 遍）: {kind}")
        except Exception as e:
            logger.warning(f"提醒音播放失败: {e}", exc_info=True)
        finally:
            self._restore_system_volume()

    def _wake_chime_path(self) -> Path:
        return (
            get_app_root()
            / "assets"
            / "sounds"
            / "zh-CN"
            / "wake_chime.wav"
        )

    def _load_wake_chime_file(self) -> "np.ndarray | None":
        """读取应答音 wav 为 输出采样率 的 float32 mono；失败返回 None."""
        path = self._wake_chime_path()
        if not path.exists():
            return None
        try:
            with wave.open(str(path), "rb") as wf:
                channels = wf.getnchannels()
                sample_width = wf.getsampwidth()
                rate = wf.getframerate()
                n_frames = wf.getnframes()
                raw = wf.readframes(n_frames)

            if sample_width == 2:
                audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
            elif sample_width == 4:
                audio = (
                    np.frombuffer(raw, dtype=np.int32).astype(np.float32)
                    / 2147483648.0
                )
            elif sample_width == 1:
                audio = (
                    np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0
                ) / 128.0
            else:
                logger.debug(f"提示音 wav 不支持的位深: {sample_width * 8} bit")
                return None

            if channels > 1:
                audio = audio.reshape(-1, channels).mean(axis=1)

            target = AudioConfig.OUTPUT_SAMPLE_RATE
            if rate != target:
                # 简单线性重采样到输出采样率
                old_n = len(audio)
                if old_n == 0:
                    return None
                new_n = int(old_n * target / rate)
                if new_n <= 0:
                    return None
                idx = np.linspace(0, old_n - 1, new_n)
                audio = np.interp(idx, np.arange(old_n), audio).astype(np.float32)

            return audio
        except Exception as e:
            logger.debug(f"加载提示音 wav 失败: {e}")
            return None

    async def on_incoming_json(self, message) -> None:
        """
        处理 TTS 事件.
        """
        if not isinstance(message, dict):
            return

        try:
            if message.get("type") == "tts":
                state = message.get("state")
                if state == "start":
                    # 音乐不挂起、不清队列：解码器持续播放，混音侧在 TTS 在场时
                    # 自动把音乐音量压低（duck gain），TTS 结束后恢复正常音量。
                    logger.debug("TTS 开始：音乐继续播放，混音压低音量")
                elif state == "stop":
                    # 兜底：处理「TTS 期间起播、被置为 tts 暂停」的歌；未暂停时为空操作
                    await self._resume_music_after_tts()
        except Exception as e:
            logger.error(f"处理 TTS 事件失败: {e}", exc_info=True)

    def _music_parallel_enabled(self) -> bool:
        """并行播放判定：AEC 引擎在位且配置允许时，TTS 不暂停音乐.

        引擎旁路（库缺失/连续失败自禁）时自动回退为暂停策略，
        避免无回声消除的裸并行污染识别。
        """
        try:
            config = self._ctx.get_config()
            if not bool(config.get_config("AEC_OPTIONS.MUSIC_PARALLEL", True)):
                return False
            return bool(self.codec and self.codec.aec_active)
        except Exception:
            return False

    async def on_incoming_audio(self, data: bytes) -> None:
        """
        接收并播放音频数据.
        """
        if self.codec:
            try:
                await self.codec.write_audio(data)
            except Exception as e:
                logger.debug(f"写入音频数据失败: {e}")

    async def _pause_music_for_tts(self):
        """TTS 开始时暂停音乐（TTS/音乐分队列混音，互不丢帧；音乐余量自然淡出）."""
        try:
            from src.core.event_bus import Events
            from src.mcp.tools.music.events import MusicControlRequest

            logger.info("TTS 开始，发送音乐暂停请求")
            await self._ctx.event_bus.emit(
                Events.MUSIC_PAUSE_REQUEST, MusicControlRequest(source="tts")
            )
        except Exception as e:
            logger.warning(f"发送音乐暂停请求失败: {e}", exc_info=True)

    async def _resume_music_after_tts(self):
        """TTS 结束后恢复音乐（并行模式下仅兜底，多数时候无实际暂停）."""
        try:
            from src.core.event_bus import Events
            from src.mcp.tools.music.events import MusicControlRequest

            log = logger.debug if self._music_parallel_enabled() else logger.info
            log("TTS 播放完成，发送音乐恢复请求")
            await self._ctx.event_bus.emit(
                Events.MUSIC_RESUME_REQUEST, MusicControlRequest(source="tts")
            )
        except Exception as e:
            logger.error(f"发送音乐恢复请求失败: {e}", exc_info=True)

    def register_resources(self, pool) -> None:
        codec = self.codec
        if codec:

            async def _cleanup():
                """音频编解码器完整清理：先通知订阅者清 codec，再 close."""
                import gc

                try:
                    # Music 收到 None 会自行 stop；完整 detach 由 mcp/容器负责
                    await self._publish_audio_codec(None)
                except Exception as e:
                    logger.debug(f"发布 codec 清除失败: {e}", exc_info=True)
                gc.collect()
                await codec.close()

            pool.register("audio.codec", _cleanup)

    def _on_encoded_audio(self, encoded_data: bytes) -> None:
        """
        音频编码回调（从音频线程调用）.
        """
        try:
            if not self._cmd:
                return
            self._cmd.schedule_command_nowait(self._send_audio_async, encoded_data)
        except Exception as e:
            logger.error(f"调度音频发送失败: {e}", exc_info=True)

    async def _send_audio_async(self, encoded_data: bytes) -> None:
        """
        异步发送音频数据.
        """
        async with self._send_sem:
            try:
                if not self._ctx.is_audio_channel_opened():
                    return
                if self._should_send_microphone_audio():
                    await self._cmd.send_audio(encoded_data)
            except Exception as e:
                logger.error(f"发送音频数据失败: {e}", exc_info=True)

    def _should_send_microphone_audio(self) -> bool:
        """
        判断是否应该发送麦克风音频.
        """
        try:
            if self._in_silence_period:
                return False
            return self._ctx.should_capture_audio()
        except Exception as e:
            logger.warning(
                f"判断是否发送麦克风音频失败，默认不发送: {e}", exc_info=True
            )
            return False

    def _should_encode_microphone(self) -> bool:
        """判断是否需要对麦克风帧做 Opus 编码（与上行发送门控对齐）。

        待机监听唤醒词期间通道未开，返回 False，输入回调跳过编码；
        判定异常时默认编码，避免门控抖动导致语音上行静默。
        """
        try:
            if not self._ctx.is_audio_channel_opened():
                return False
            return self._should_send_microphone_audio()
        except Exception:
            return True
