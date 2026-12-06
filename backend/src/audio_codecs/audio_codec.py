import asyncio
import threading
import time
from collections.abc import Callable
from typing import Protocol

import numpy as np

from src.audio_codecs.audio_buffer import PcmFifo
from src.audio_codecs.audio_converter import AudioConverter
from src.audio_codecs.opus_codec import OpusCodec, parse_opus_toc
from src.audio_codecs.stream_manager import AudioStreamManager
from src.constants.constants import AudioConfig
from src.logging import get_logger
from src.utils.audio_device import AudioDeviceManager, DeviceConfig
from src.utils.config_manager import get_config

logger = get_logger()

# 输入前置 AGC：补偿 USB 声卡板载 DSP 降噪后偏低的录音幅度
_INPUT_AGC_ENABLED = False
_INPUT_AGC_TARGET_RMS = 0.10
_INPUT_AGC_MAX_GAIN = 11.0
_INPUT_AGC_MIN_RMS = 0.001
_INPUT_AGC_ATTACK = 0.70   # 快速起振：唤醒词首音节不再被削平
_INPUT_AGC_RELEASE = 0.05
# 播放音乐时麦克风持续收到高电平回声，逐帧 RMS 归一化会形成 20ms 粒度的
# 增益抽吸，破坏唤醒词的频谱包络。高电平时平滑旁路 AGC，保持原始波形；
# 安静环境与远场语音仍走下方原有补偿逻辑。
_INPUT_AGC_BYPASS_RMS = 0.12
_INPUT_AGC_BYPASS_RELAX = 0.08

# —— 对话期音乐闪避（智能音箱 sidechain ducking）——
# 各状态下音乐轨的目标增益（线性幅度；1.0=正常，越小越轻）。
# 思路与市面智能音箱一致：有人声/交互时把音乐退到背景，人声优先，不暂停音乐。
_DUCK_GAIN_IDLE = 1.00         # 空闲：音乐正常播放
_DUCK_GAIN_LISTENING = 0.30    # 唤醒后听用户说话：保留一点背景
_DUCK_GAIN_SPEAKING = 0.18    # 小智播报：音乐退到很轻，保证人声清晰
# 平滑斜坡：每 20ms 混音块向目标增益逼近一次。压低快、恢复慢，避免音量突变。
_DUCK_ATTACK_K = 0.35   # 压低方向：约 60ms 内到位
_DUCK_RELEASE_K = 0.06  # 恢复方向：约 400ms 缓慢回升
# TTS/提醒音结束后保持低增益的尾音块数（20ms/块 ≈ 240ms），防止人声尾音后音乐突兀回弹
_DUCK_TAIL_CHUNKS = 12
# 音乐轨固定放大系数：对齐音乐母带与 TTS 语音的相对响度（>1 放大，混合处再 clip 防削波）
_MUSIC_BOOST = 1.50

# 音乐写入端水位背压目标（秒）：越小暂停/插话越跟手，越大抗抖动越强
_MUSIC_BACKLOG_TARGET_S = 1.20
# TTS / 音乐 FIFO 容量（秒），超限丢最旧；音乐轨加厚到 4s 抗弱网抖动
_TTS_FIFO_MAX_S = 10.0
_MUSIC_FIFO_MAX_S = 4.0


class AudioListener(Protocol):
    """音频监听器协议"""

    def on_audio_data(self, audio_data: np.ndarray) -> None:
        """接收音频数据

        Args:
            audio_data: float32 音频数据
        """
        ...


class AudioCodec:
    """音频编解码器 - 协调器模式

    组合各个组件，协调数据流

    数据流：
    - 输入：设备(float32) → 下混+重采样(float32) → Opus编码(float32→bytes) → 网络
    - 输出：网络 → Opus解码(bytes→float32) → 重采样+上混(float32) → 设备(float32)
    """

    def __init__(self):
        """初始化音频编解码器"""
        # 刷新协议配置（支持 Settings UI 修改后生效）
        AudioConfig.reload()

        # 组件（依赖注入）
        self.device_manager = AudioDeviceManager(get_config())
        self.opus_codec = OpusCodec(
            input_sample_rate=AudioConfig.INPUT_SAMPLE_RATE,
            output_sample_rate=AudioConfig.OUTPUT_SAMPLE_RATE,
            channels=AudioConfig.CHANNELS,
        )
        self.converter = AudioConverter()
        self.stream_manager = None

        # TTS 与音乐分流：各自 FIFO，输出回调里混音（互不排队阻塞）
        self._tts_fifo = PcmFifo(
            int(AudioConfig.OUTPUT_SAMPLE_RATE * _TTS_FIFO_MAX_S)
        )
        self._music_fifo = PcmFifo(
            int(AudioConfig.OUTPUT_SAMPLE_RATE * _MUSIC_FIFO_MAX_S)
        )
        # 独立提醒音 FIFO：与 TTS 分开，停止提醒音时不影响 TTS 播报
        self._alert_fifo = PcmFifo(
            int(AudioConfig.OUTPUT_SAMPLE_RATE * _TTS_FIFO_MAX_S)
        )
        self._mix_chunk = int(AudioConfig.OUTPUT_SAMPLE_RATE * 0.02)  # 20ms
        # 闪避：当前平滑后的音乐增益（仅输出回调线程更新），以及尾音保持计数。
        self._duck_gain = 1.0
        self._duck_tail = 0
        # 事件总线线程设置、输出回调线程读取，需要加锁同步。兼容旧接口。
        self._voice_interaction_active = False
        self._voice_state_lock = threading.Lock()
        # 事件可能在快速状态切换时丢失；混音回调直接读取权威状态作为兜底。
        self._state_provider: Callable[[], object] | None = None

        # 监听器（线程安全）
        self._encoded_callback: Callable | None = None
        # 上行编码门控：仅在真正需要把麦克风音频发到云端时才做 Opus 编码，
        # 待机监听唤醒词期间跳过编码（KWS 走监听器波形，不依赖 Opus）。
        self._capture_provider: Callable[[], bool] | None = None
        self._audio_listeners: list[AudioListener] = []
        self._listeners_lock = threading.Lock()

        # 设备配置（初始化后填充）
        self.device_config: DeviceConfig | None = None

        # AEC（Self far：播放回调最终 PCM 作参考），initialize 时按配置创建
        self._aec = None

        # 输入前置 AGC 当前增益（跨帧平滑）
        self._input_agc_gain = 1.0

        # 状态标记
        self._is_closing = False
        self._closed = False
        self._server_opus_logged = False
        self._last_output_status_log = 0.0

    async def initialize(self):
        """初始化所有组件

        流程：
        1. 加载/检测设备
        2. 刷新协议配置 + 初始化 Opus
        3. 配置格式转换管线
        4. 创建音频流
        5. 启动音频流
        """
        try:
            # 1. 加载/检测设备
            self.device_config = self.device_manager.load_or_detect_devices()

            # 2. 刷新协议配置并初始化 Opus
            AudioConfig.reload()
            self.opus_codec.close()
            self.opus_codec = OpusCodec(
                input_sample_rate=AudioConfig.INPUT_SAMPLE_RATE,
                output_sample_rate=AudioConfig.OUTPUT_SAMPLE_RATE,
                channels=AudioConfig.CHANNELS,
            )
            self.opus_codec.initialize()

            # 3. 配置格式转换管线
            self._configure_pipeline()

            # 4. 按配置创建 AEC（Self far），失败自动旁路
            self._setup_aec()

            # 5. 创建音频流
            self.stream_manager = AudioStreamManager(self.device_config)
            self.stream_manager.create_streams(
                input_callback=self._input_callback,
                output_callback=self._output_callback,
            )

            # 6. 启动音频流
            self.stream_manager.start()

            logger.info("AudioCodec 初始化完成")

        except Exception as e:
            logger.error(f"初始化音频设备失败: {e}", exc_info=True)
            await self.close()
            raise

    def _apply_input_agc(self, audio: np.ndarray) -> np.ndarray:
        """输入前置增益：补偿 USB 声卡板载 DSP 降噪后偏低的录音幅度。

        仅在检测到有效语音时把信号抬向目标幅度；静音期不放大底噪，
        增益平滑回落，避免噪声泵浦与削波。
        """
        if not _INPUT_AGC_ENABLED or audio is None or len(audio) == 0:
            return audio
        rms = float(np.sqrt(np.mean(audio * audio)))
        # 高电平（多为喇叭音乐串扰/贴麦声压）：平滑旁路 AGC，避免逐帧
        # 增益抽吸把唤醒词切成碎片；安静与远场语音仍走原有补偿逻辑。
        if rms > _INPUT_AGC_BYPASS_RMS:
            self._input_agc_gain += (
                1.0 - self._input_agc_gain
            ) * _INPUT_AGC_BYPASS_RELAX
            out = audio * self._input_agc_gain
            return np.clip(out, -1.0, 1.0).astype(np.float32, copy=False)
        if rms < _INPUT_AGC_MIN_RMS:
            # 静音/极弱帧：增益缓慢回落，但仍应用当前增益。
            # 旧实现在这里直接 return 原始信号，导致中文音节间隙增益被"断开"，
            # 唤醒词每个字开头都被削平，远场时更难命中。
            self._input_agc_gain += (1.0 - self._input_agc_gain) * _INPUT_AGC_RELEASE
        else:
            desired = min(_INPUT_AGC_MAX_GAIN, _INPUT_AGC_TARGET_RMS / max(rms, 1e-9))
            self._input_agc_gain += (desired - self._input_agc_gain) * _INPUT_AGC_ATTACK
        out = audio * self._input_agc_gain
        return np.clip(out, -1.0, 1.0).astype(np.float32, copy=False)

    def _input_callback(self, indata, frames, time_info, status):
        """输入回调：设备 → 编码 → 发送

        数据流：多声道/高采样率 → 下混 → 重采样 → Opus编码 → 网络

        Args:
            indata: float32 音频数据，shape (frames, channels)
            frames: 帧数
            time_info: 时间信息
            status: 状态标志
        """
        if status and "overflow" not in str(status).lower():
            logger.warning(f"输入流状态: {status}")

        if self._is_closing:
            return

        try:
            # 1. 格式转换（下混 + 重采样）
            # 保留 indata 的 (frames, channels) 形状，让 downmix_to_mono 正确下混
            audio_converted = self.converter.convert_input(
                indata, AudioConfig.INPUT_FRAME_SIZE
            )
            if audio_converted is None:
                return  # 数据不足，等待下一帧

            # 1.5 AEC：以播放回调抽取的 far 参考消回声（旁路时原样返回）
            if self._aec is not None and self._aec.active:
                audio_converted = self._aec.process_near(audio_converted)

            # 1.8 输入前置 AGC：抬升偏弱的远场语音（静音底噪不放大）
            audio_converted = self._apply_input_agc(audio_converted)

            # 2. Opus 编码（float32 输入）；待机未开上行通道时跳过，省编码开销
            if self._encoded_callback and self._should_encode():
                try:
                    opus_data = self.opus_codec.encode(
                        audio_converted, AudioConfig.INPUT_FRAME_SIZE
                    )
                    self._encoded_callback(opus_data)
                except Exception as e:
                    logger.warning(f"编码失败: {e}", exc_info=True)

            # 3. 通知监听器（线程安全）
            with self._listeners_lock:
                for listener in self._audio_listeners:
                    try:
                        listener.on_audio_data(audio_converted.copy())
                    except Exception as e:
                        logger.warning(f"监听器处理失败: {e}", exc_info=True)

        except Exception as e:
            logger.error(f"输入回调错误: {e}", exc_info=True)

    def _output_callback(self, outdata, frames, time_info, status):
        """输出回调：解码 → 转换 → 播放

        数据流：队列 → 重采样 → 上混 → 设备

        循环从队列取 chunk 喂给 convert_output，直到 resampler
        内部缓冲区凑够 frames 或队列耗尽。解决采样率非整除
        （如 16kHz→44100Hz）或服务器帧时长不匹配时的卡顿问题。

        Args:
            outdata: float32 输出缓冲区，shape (frames, channels)
            frames: 帧数
            time_info: 时间信息
            status: 状态标志
        """
        if status:
            now = time.monotonic()
            if now - self._last_output_status_log > 2.0:
                self._last_output_status_log = now
                logger.warning(f"输出流状态: {status}")

        try:
            audio_converted = None

            while audio_converted is None:
                audio_data = self._pull_mixed(self._mix_chunk)
                if audio_data is None:
                    break
                audio_converted = self.converter.convert_output(audio_data, frames)

            if audio_converted is None:
                audio_converted = self.converter.drain_output_buffer(frames)

            if audio_converted is None or len(audio_converted) < frames:
                outdata.fill(0.0)
                if audio_converted is not None and len(audio_converted) > 0:
                    outdata[: len(audio_converted)] = audio_converted
            else:
                outdata[:] = audio_converted[:frames]

            # AEC far：设备实际写出的最终 PCM（TTS+音乐混合，含静音保持连续）
            if self._aec is not None and self._aec.active:
                self._aec.feed_far(outdata)

        except Exception as e:
            logger.error(f"输出回调错误: {e}", exc_info=True)
            outdata.fill(0.0)

    def _configure_pipeline(self):
        """配置格式转换管线（设备 ↔ 协议）。

        根据设备原生参数和协议要求参数，设置输入/输出转换链。
        输入：设备(f32, device_rate, device_ch) → 协议(f32, 16kHz, 1ch)
        输出：协议(f32, opus_out_rate, 1ch) → 设备(f32, device_rate, device_ch)
        """
        self.converter.setup_input_converter(
            from_rate=self.device_config.input_sample_rate,
            to_rate=AudioConfig.INPUT_SAMPLE_RATE,
            from_channels=self.device_config.input_channels,
            to_channels=1,
        )
        self.converter.setup_output_converter(
            from_rate=AudioConfig.OUTPUT_SAMPLE_RATE,
            to_rate=self.device_config.output_sample_rate,
            from_channels=1,
            to_channels=self.device_config.output_channels,
        )

        # 协议输出采样率可能随配置热重载变化，FIFO/混音块随之重建
        # （此时音频流已停止，无并发读取）
        self._tts_fifo = PcmFifo(
            int(AudioConfig.OUTPUT_SAMPLE_RATE * _TTS_FIFO_MAX_S)
        )
        self._music_fifo = PcmFifo(
            int(AudioConfig.OUTPUT_SAMPLE_RATE * _MUSIC_FIFO_MAX_S)
        )
        self._alert_fifo = PcmFifo(
            int(AudioConfig.OUTPUT_SAMPLE_RATE * _TTS_FIFO_MAX_S)
        )
        self._mix_chunk = int(AudioConfig.OUTPUT_SAMPLE_RATE * 0.02)
        self._duck_gain = 1.0
        self._duck_tail = 0

    def set_voice_interaction_active(self, active: bool) -> None:
        """由设备状态驱动：LISTENING/SPEAKING 为 True，IDLE 为 False（兼容旧接口）。"""
        active = bool(active)
        with self._voice_state_lock:
            if self._voice_interaction_active == active:
                return
            self._voice_interaction_active = active
        logger.info(
            "背景音乐%s",
            "已在唤醒/对话期间压低" if active else "已在对话结束时开始恢复",
        )

    def set_state_provider(self, provider: Callable[[], object] | None) -> None:
        """注入权威设备状态读取函数，作为事件丢失时的兜底。"""
        with self._voice_state_lock:
            self._state_provider = provider

    def set_capture_provider(self, provider: Callable[[], bool] | None) -> None:
        """注入上行采集判定函数；返回 False 时输入回调跳过 Opus 编码。"""
        self._capture_provider = provider

    def _should_encode(self) -> bool:
        """是否需要对麦克风帧做 Opus 编码。

        provider 缺失或异常时默认编码，保证旧行为不回归。
        """
        provider = self._capture_provider
        if provider is None:
            return True
        try:
            return bool(provider())
        except Exception:
            return True

    def _read_device_state_name(self) -> str:
        """读取兜底设备状态名；provider 与事件标志不一致时回写校正。"""
        with self._voice_state_lock:
            voice_active = self._voice_interaction_active
            provider = self._state_provider
        name = ""
        if provider is not None:
            try:
                state = provider()
                name = str(getattr(state, "value", state)).lower()
                provider_active = name in ("listening", "speaking")
                if provider_active != voice_active:
                    self.set_voice_interaction_active(provider_active)
            except Exception:
                pass
        return name

    @staticmethod
    def _duck_target_gain(state_name: str, voice_present: bool) -> float:
        """按设备状态与人声在场情况给出音乐轨目标增益。"""
        if voice_present:
            return _DUCK_GAIN_SPEAKING
        if state_name == "listening":
            return _DUCK_GAIN_LISTENING
        if state_name == "speaking":
            return _DUCK_GAIN_SPEAKING
        return _DUCK_GAIN_IDLE

    def _pull_mixed(self, n: int) -> np.ndarray | None:
        """输出回调线程：从 TTS/提醒音/音乐 FIFO 取 n 样本并混音。

        智能音箱式闪避：交互/播报时音乐退到背景（分档 + 平滑斜坡），
        人声优先；不暂停音乐、不清队列。提醒音与 TTS 分队列互不影响。
        """
        tts = self._tts_fifo.pull(n)
        alert = self._alert_fifo.pull(n)
        music = self._music_fifo.pull(n)

        if tts is None and alert is None and music is None:
            return None

        voice_present = tts is not None or alert is not None
        state_name = self._read_device_state_name()
        target = self._duck_target_gain(state_name, voice_present)

        # 人声/TTS/提醒音在场时刷新尾音保持；否则尾音逐块递减。
        if voice_present:
            self._duck_tail = _DUCK_TAIL_CHUNKS
        elif self._duck_tail > 0:
            self._duck_tail -= 1

        # 平滑逼近目标增益：压低快（attack），恢复慢（release），避免音量突变。
        if self._duck_gain > target:
            self._duck_gain += (target - self._duck_gain) * _DUCK_ATTACK_K
        else:
            self._duck_gain += (target - self._duck_gain) * _DUCK_RELEASE_K
        if abs(self._duck_gain - target) < 1e-4:
            self._duck_gain = target

        voice = tts
        if alert is not None:
            voice = alert if voice is None else np.clip(voice + alert, -1.0, 1.0)

        if music is None:
            return voice
        music = music * self._duck_gain * _MUSIC_BOOST
        music = np.clip(music, -1.0, 1.0)
        if voice is None:
            return music
        return np.clip(voice + music, -1.0, 1.0)

    def _setup_aec(self):
        """按 AEC_OPTIONS.ENABLED 创建/重建 AEC 引擎（Self far）。

        设备热重载后 far 采样率可能变化，须随 device_config 重建；
        创建失败不抛出，引擎自身旁路（active=False）。
        """
        if self._aec is not None:
            self._aec.close()
            self._aec = None

        try:
            config = get_config()
            if not bool(config.get_config("AEC_OPTIONS.ENABLED", False)):
                logger.info("AEC 未启用（AEC_OPTIONS.ENABLED=false）")
                return

            from src.audio_processing.aec_engine import AecEngine

            frame_delay = config.get_config("AEC_OPTIONS.FRAME_DELAY", 3)
            self._aec = AecEngine(
                near_rate=AudioConfig.INPUT_SAMPLE_RATE,
                far_rate=self.device_config.output_sample_rate,
                # FRAME_DELAY 以协议帧为单位，换算毫秒后叠加基础输出延迟
                delay_ms=40 + int(frame_delay) * AudioConfig.FRAME_DURATION,
                enable_preprocess=bool(
                    config.get_config("AEC_OPTIONS.ENABLE_PREPROCESS", True)
                ),
            )
        except Exception as e:
            logger.warning(f"创建 AEC 引擎失败，已旁路: {e}", exc_info=True)
            self._aec = None

    # === 对外接口（保持兼容） ===

    @property
    def aec_active(self) -> bool:
        """AEC 引擎是否在位且工作中（音乐并行策略等依赖此判断）."""
        aec = self._aec
        return bool(aec is not None and aec.active)

    def set_encoded_callback(self, callback: Callable[[bytes], None]):
        """设置编码回调

        Args:
            callback: 回调函数，接收 Opus 编码数据
        """
        self._encoded_callback = callback
        if callback:
            logger.info("已设置编码音频回调")
        else:
            logger.info("已清除编码音频回调")

    def add_audio_listener(self, listener: AudioListener):
        """添加音频监听器（线程安全）

        Args:
            listener: 实现 AudioListener 协议的监听器对象
        """
        with self._listeners_lock:
            if listener not in self._audio_listeners:
                self._audio_listeners.append(listener)
                logger.info(f"已添加音频监听器: {listener.__class__.__name__}")

    def remove_audio_listener(self, listener: AudioListener):
        """移除音频监听器（线程安全）

        Args:
            listener: 要移除的监听器对象
        """
        with self._listeners_lock:
            if listener in self._audio_listeners:
                self._audio_listeners.remove(listener)
                logger.info(f"已移除音频监听器: {listener.__class__.__name__}")

    async def write_audio(self, opus_data: bytes):
        """解码并播放音频（Opus → 扬声器）

        自动从 Opus TOC 字节检测帧时长，无需依赖客户端配置。

        Args:
            opus_data: Opus 编码数据
        """
        try:
            toc_info = parse_opus_toc(opus_data)
            if toc_info is None:
                return

            if not self._server_opus_logged:
                self._server_opus_logged = True
                logger.info(
                    f"服务端 Opus 参数: "
                    f"{toc_info['mode']} {toc_info['bandwidth_hz']} | "
                    f"帧时长 {toc_info['duration_ms']}ms "
                    f"({toc_info['frame_ms']}ms×{toc_info['num_frames']})"
                )

            frame_size = int(
                AudioConfig.OUTPUT_SAMPLE_RATE * toc_info["duration_ms"] / 1000
            )
            audio_float32 = self.opus_codec.decode(opus_data, frame_size)

            self._tts_fifo.push(audio_float32)

        except Exception as e:
            logger.warning(f"音频写入失败: {e}", exc_info=True)

    async def write_pcm_direct(self, pcm_float32: np.ndarray):
        """写入音乐 PCM（float32，供 MusicPlayer 使用），带水位背压.

        写完后若音乐缓冲超过目标水位则等待回放消耗——这是音乐链路
        唯一的节拍来源（解码器时钟在暂停后会失准，不能作为依据）。
        背压上限 2 秒兜底退出，FIFO 容量丢最旧保证不会无限膨胀。
        """
        self._music_fifo.push(pcm_float32)

        target = int(AudioConfig.OUTPUT_SAMPLE_RATE * _MUSIC_BACKLOG_TARGET_S)
        for _ in range(100):
            if self._is_closing or self._music_fifo.size <= target:
                break
            await asyncio.sleep(0.02)

    async def play_alert_pcm(self, pcm_float32: np.ndarray, max_backlog_s: float = 2.0) -> None:
        """入队一小段提醒音 PCM（float32 mono），走独立提醒音队列自动闪避音乐.

        仅等待队列腾出空间，不等待整段播放完成；调用方可立即继续 TTS。
        """
        if pcm_float32 is None or len(pcm_float32) == 0:
            return
        rate = AudioConfig.OUTPUT_SAMPLE_RATE
        max_pending = int(rate * max_backlog_s)
        while not self._is_closing and self._alert_fifo.size > max_pending:
            await asyncio.sleep(0.05)
        self._alert_fifo.push(pcm_float32.astype(np.float32, copy=False))

    async def clear_audio_queue(self):
        """清空 TTS 播放队列（打断/中止时用；音乐队列不受影响）."""
        self._server_opus_logged = False
        self.converter.clear_output_buffer()
        count = self._tts_fifo.clear()
        if count > 0:
            logger.info(f"清空 TTS 队列，丢弃 {count} 样本")

    def clear_alert_queue(self) -> int:
        """清空提醒音队列，不影响 TTS/音乐。返回丢弃样本数。"""
        return self._alert_fifo.clear()

    async def clear_music_queue(self):
        """清空音乐播放队列（停止/跳转时用；TTS 队列不受影响）."""
        count = self._music_fifo.clear()
        if count > 0:
            logger.info(f"清空音乐队列，丢弃 {count} 样本")

    async def reinitialize_stream(self, is_input: bool = True):
        """重建音频流（支持热插拔）

        Args:
            is_input: True=输入流, False=输出流

        Returns:
            bool: 是否成功
        """
        if not self.stream_manager:
            return False

        if is_input:
            return self.stream_manager.reinitialize_stream(
                is_input=True, input_callback=self._input_callback
            )
        else:
            return self.stream_manager.reinitialize_stream(
                is_input=False, output_callback=self._output_callback
            )

    def stop_streams_for_enumeration(self) -> None:
        """停掉本编解码器占用的 sounddevice 流，供热插拔枚举前调用.

        调用后必须再 ``reload_devices()`` 或自行 ``create_streams``，否则无采集/播放。
        """
        if self.stream_manager:
            self.stream_manager.stop()
            logger.info("AudioCodec: 已停止音频流（供设备枚举）")

    async def reload_devices(self, *, reenumerate: bool = True):
        """热重载音频设备配置

        流程：
        1. 停止当前音频流
        2. （可选）重初始化 PortAudio 并重新枚举（利于后连蓝牙出现）
        3. 重新加载设备配置 + 协议配置
        4. 重建格式转换器 + Opus 编解码器
        5. 重新创建并启动音频流

        Args:
            reenumerate: 是否在停流后强制刷新 PortAudio 设备表

        Returns:
            bool: 是否成功
        """
        logger.info("AudioCodec: 开始热重载音频设备...")

        try:
            # 1. 停止当前流（必须在 PortAudio reinit 之前）
            if self.stream_manager:
                self.stream_manager.stop()
                logger.debug("AudioCodec: 已停止当前音频流")

            # 2. 热插拔：重建 PortAudio 上下文后再按名称匹配
            if reenumerate:
                from src.utils.audio_utils import refresh_portaudio_devices

                refresh_portaudio_devices(reinitialize=True)

            # 3. 重新加载设备配置
            self.device_manager.config.reload_config()
            self.device_config = self.device_manager.load_or_detect_devices()
            logger.info(
                "AudioCodec: 新设备配置 - 输入ID: "
                f"{self.device_config.input_device_id}, 输出ID: "
                f"{self.device_config.output_device_id}"
            )

            # 4. 刷新协议配置并重建 Opus 编解码器
            AudioConfig.reload()
            self.opus_codec.close()
            self.opus_codec = OpusCodec(
                input_sample_rate=AudioConfig.INPUT_SAMPLE_RATE,
                output_sample_rate=AudioConfig.OUTPUT_SAMPLE_RATE,
                channels=AudioConfig.CHANNELS,
            )
            self.opus_codec.initialize()

            # 5. 重建格式转换器
            self.converter.clear_buffers()
            self._configure_pipeline()

            # 5.5 重建 AEC（far 采样率跟随新输出设备，滤波器状态清零）
            self._setup_aec()

            # 6. 重新创建音频流
            self.stream_manager = AudioStreamManager(self.device_config)
            self.stream_manager.create_streams(
                input_callback=self._input_callback,
                output_callback=self._output_callback,
            )

            # 7. 启动音频流
            self.stream_manager.start()

            logger.info("AudioCodec: 音频设备热重载完成")
            return True

        except Exception as e:
            logger.error(f"AudioCodec: 热重载音频设备失败: {e}", exc_info=True)
            return False

    async def close(self):
        """关闭音频编解码器"""
        self._is_closing = True

        try:
            # 1. 停止音频流
            if self.stream_manager:
                self.stream_manager.stop()

            # 2. 清空队列
            await self.clear_audio_queue()
            await self.clear_music_queue()
            self.clear_alert_queue()

            # 2.5 释放 AEC（须在流停止后）
            if self._aec is not None:
                self._aec.close()
                self._aec = None

            # 3. 释放转换器（含 soxr 重采样器）
            self.converter.close()

            # 4. 释放 Opus
            self.opus_codec.close()

            # 5. 清理监听器
            with self._listeners_lock:
                self._audio_listeners.clear()

            logger.info("AudioCodec 已关闭")
            self._closed = True

        except Exception as e:
            logger.error(f"关闭音频编解码器失败: {e}", exc_info=True)
        finally:
            self._is_closing = False

    def __del__(self):
        """析构函数 - 执行同步清理"""
        # 如果已正确关闭或正在关闭，跳过
        if getattr(self, "_closed", False) or getattr(self, "_is_closing", False):
            return

        logger.warning("AudioCodec 未正确关闭，执行紧急清理（建议使用 async close()）")

        try:
            # 1. 停止音频流（同步）
            if self.stream_manager:
                self.stream_manager.stop()

            # 2. 清空队列（同步版本）
            count = self._tts_fifo.clear() + self._music_fifo.clear() + self._alert_fifo.clear()
            if count > 0:
                logger.debug(f"析构函数清空了 {count} 样本音频")

            # 3. 释放转换器（同步，含 soxr 重采样器）
            if self.converter:
                self.converter.close()

            # 4. 释放 Opus（同步）
            if self.opus_codec:
                self.opus_codec.close()

            # 5. 清理监听器（同步）
            try:
                with self._listeners_lock:
                    self._audio_listeners.clear()
            except Exception as e:
                logger.warning(
                    f"清理音频监听器失败（锁可能已损坏）: {e}", exc_info=True
                )

            logger.debug("AudioCodec 析构清理完成")

        except Exception as e:
            logger.error(f"析构函数清理失败: {e}", exc_info=True)
