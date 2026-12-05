import asyncio
import queue as queue_module
import threading
import time
from pathlib import Path
from typing import Callable, Optional

import numpy as np

from src.constants.constants import AudioConfig
from src.logging import get_logger
from src.utils.config_manager import ConfigManager, get_config
from src.utils.resource_finder import get_app_root, get_user_keywords_path

logger = get_logger()

_STOP_SENTINEL = object()


class WakeWordDetector:

    def __init__(self):
        self.audio_codec = None
        self._running = False
        self._paused = False
        self._detect_thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._audio_queue: Optional[queue_module.Queue] = None
        # 队列积压/丢帧诊断：播放音乐时 CPU 争用会放大 ONNX 解码长尾
        self._queue_dropped = 0
        self._last_drop_log = 0.0

        self._last_detection_time = 0
        self._detection_cooldown = 1.5

        self.on_detected_callback: Optional[Callable] = None
        self.on_error: Optional[Callable] = None

        self.enabled = False
        self._model_loaded = False
        self._model_dir: Optional[Path] = None
        self._keyword_spotter = None
        self._stream = None

        # 添加锁保护 sherpa-onnx 对象的访问
        self._onnx_lock = threading.Lock()
        self._stopping = False  # 标记是否正在停止

        self._sample_rate = AudioConfig.INPUT_SAMPLE_RATE
        self._num_threads = 4
        self._provider = "cpu"
        self._max_active_paths = 2
        self._keywords_score = 1.8
        self._keywords_threshold = 0.2
        self._num_trailing_blanks = 1

    async def initialize(self, model_path: Optional[str] = None) -> bool:
        try:
            # 1. 检查配置是否启用
            config = get_config()
            if not config.get_config("WAKE_WORD_OPTIONS.USE_WAKE_WORD", False):
                logger.info("唤醒词功能已禁用")
                self.enabled = False
                return False

            # 2. 加载配置参数
            self._load_config(config)

            # 3. 确定模型路径
            if model_path is None:
                model_path = config.get_config("WAKE_WORD_OPTIONS.MODEL_PATH", "models")

            self._model_dir = get_app_root() / model_path

            if not self._model_dir.exists():
                logger.error(f"模型目录不存在: {self._model_dir}")
                self.enabled = False
                return False

            # 4. 停止旧检测循环并释放旧模型
            if self._running:
                await self.stop()
            self._release_model()

            # 5. 加载新模型
            if not self._load_model():
                self.enabled = False
                return False

            self.enabled = True
            self._model_loaded = True
            logger.info(f"唤醒词检测器初始化成功: {self._model_dir}")
            return True

        except Exception as e:
            logger.error(f"唤醒词检测器初始化失败: {e}", exc_info=True)
            self.enabled = False
            return False

    def _load_config(self, config: ConfigManager):
        self._num_threads = config.get_config("WAKE_WORD_OPTIONS.NUM_THREADS", 4)
        self._provider = config.get_config("WAKE_WORD_OPTIONS.PROVIDER", "cpu")
        self._max_active_paths = config.get_config("WAKE_WORD_OPTIONS.MAX_ACTIVE_PATHS", 2)
        self._keywords_score = config.get_config("WAKE_WORD_OPTIONS.KEYWORDS_SCORE", 1.8)
        self._keywords_threshold = config.get_config("WAKE_WORD_OPTIONS.KEYWORDS_THRESHOLD", 0.2)
        self._num_trailing_blanks = config.get_config("WAKE_WORD_OPTIONS.NUM_TRAILING_BLANKS", 1)

        # Validate
        if not 0.1 <= self._keywords_threshold <= 1.0:
            logger.warning(f"关键词阈值 {self._keywords_threshold} 超出范围，重置为0.25")
            self._keywords_threshold = 0.25

        if not 0.1 <= self._keywords_score <= 10.0:
            logger.warning(f"关键词分数 {self._keywords_score} 超出范围，重置为2.0")
            self._keywords_score = 2.0

        logger.info(
            f"KWS配置: 阈值={self._keywords_threshold}, "
            f"分数={self._keywords_score}, 路径={self._max_active_paths}, "
            f"线程={self._num_threads}"
        )

    def _load_model(self) -> bool:
        """Load sherpa-onnx KeywordSpotter model."""
        try:
            import sherpa_onnx

            encoder_path = self._model_dir / "encoder.onnx"
            decoder_path = self._model_dir / "decoder.onnx"
            joiner_path = self._model_dir / "joiner.onnx"
            tokens_path = self._model_dir / "tokens.txt"

            lang = get_config().get_config("WAKE_WORD_OPTIONS.WAKE_WORD_LANG", "zh")
            keywords_path = get_user_keywords_path(lang)

            required_files = [encoder_path, decoder_path, joiner_path, tokens_path, keywords_path]
            for file_path in required_files:
                if not file_path.exists():
                    logger.error(f"模型文件不存在: {file_path}")
                    return False

            # Windows: sherpa-onnx C++ 用 std::ifstream(narrow_char*) 读取 tokens.txt，
            # 路径含非 ASCII 字符时 GBK 代码页会吞掉反斜杠导致打开失败。
            # 将 tokens.txt 复制到 ASCII 安全路径的用户目录下。
            tokens_path = self._ensure_ascii_path(tokens_path, lang)

            logger.info(f"加载 KeywordSpotter 模型: {self._model_dir}")

            with self._onnx_lock:
                self._keyword_spotter = sherpa_onnx.KeywordSpotter(
                    tokens=str(tokens_path),
                    encoder=str(encoder_path),
                    decoder=str(decoder_path),
                    joiner=str(joiner_path),
                    keywords_file=str(keywords_path),
                    num_threads=self._num_threads,
                    sample_rate=self._sample_rate,
                    feature_dim=80,
                    max_active_paths=self._max_active_paths,
                    keywords_score=self._keywords_score,
                    keywords_threshold=self._keywords_threshold,
                    num_trailing_blanks=self._num_trailing_blanks,
                    provider=self._provider,
                )

            logger.info("KeywordSpotter 模型加载成功")
            return True

        except ImportError as e:
            logger.error(f"sherpa_onnx 导入失败: {e}", exc_info=True)
            return False
        except Exception as e:
            logger.error(f"加载模型失败: {e}", exc_info=True)
            return False

    @staticmethod
    def _ensure_ascii_path(file_path: Path, lang: str) -> Path:
        """On Windows, copy file to an ASCII-safe path if needed.

        sherpa-onnx reads tokens.txt via std::ifstream with narrow char paths.
        Under GBK code page, UTF-8 encoded non-ASCII directory names corrupt
        the path (certain trailing bytes consume the backslash separator).
        """
        import sys

        if sys.platform != "win32":
            return file_path

        if str(file_path).isascii():
            return file_path

        import shutil

        safe_dir = get_user_keywords_path(lang).parent
        safe_path = safe_dir / file_path.name
        shutil.copy2(file_path, safe_path)
        logger.debug(f"已复制 {file_path.name} 到 ASCII 安全路径: {safe_path}")
        return safe_path

    def _release_model(self):
        if not self._model_loaded:
            return
        with self._onnx_lock:
            try:
                spotter = self._keyword_spotter
                stream = self._stream
                self._keyword_spotter = None
                self._stream = None

                # 必须先释放 spotter，再释放 stream。
                # KeywordSpotter 在 C++ 层拥有 stream 的所有权，
                # 反序释放会导致 spotter 析构时 double free stream。
                if spotter is not None:
                    del spotter

                if stream is not None:
                    del stream

                self._model_loaded = False
                logger.debug("模型资源已释放")

            except Exception as e:
                logger.debug(f"释放模型资源时出错: {e}")

    def on_detected(self, callback: Callable):
        self.on_detected_callback = callback

    def on_audio_data(self, audio_data: np.ndarray):
        if not self.enabled or not self._running or self._paused:
            return

        if self._audio_queue is None:
            return

        try:
            self._audio_queue.put_nowait(audio_data.copy())
        except queue_module.Full:
            try:
                self._audio_queue.get_nowait()
                self._audio_queue.put_nowait(audio_data.copy())
                self._queue_dropped += 1
                now = time.time()
                # 限流：5 秒一条，避免高负载时日志刷屏
                if now - self._last_drop_log > 5.0:
                    self._last_drop_log = now
                    logger.warning(
                        f"唤醒词队列积压，累计丢弃 {self._queue_dropped} 帧旧音频"
                        f"（当前积压 {self._audio_queue.qsize()} 帧）；"
                        "播放音乐时 CPU 争用会加剧，可能导致唤醒词音频流断裂"
                    )
            except (queue_module.Empty, queue_module.Full):
                pass
        except Exception as e:
            logger.debug(f"音频数据入队失败: {type(e).__name__}: {e}")

    async def start(self, audio_codec) -> bool:
        if not self.enabled:
            logger.warning("唤醒词功能未启用")
            return False

        if not self._keyword_spotter:
            logger.error("模型未加载，请先调用 initialize()")
            return False

        try:
            self.audio_codec = audio_codec
            self._running = True
            self._paused = False
            self._loop = asyncio.get_running_loop()

            # 线程安全队列：音频回调线程入队，独立检测线程消费
            # ONNX 解码存在周期性 70~90ms 长尾，250 帧(5s)缓冲吸收长尾，避免音频流断裂。
            self._audio_queue = queue_module.Queue(maxsize=250)

            # Create detection stream
            self._stream = self._keyword_spotter.create_stream()

            # Register as audio listener
            self.audio_codec.add_audio_listener(self)

            # 检测推理放在独立守护线程，避免 ONNX 长尾阻塞主线程事件循环、
            # 进而打断音频实时回调（音乐断续）。
            self._detect_thread = threading.Thread(
                target=self._detect_worker, name="kws-detect", daemon=True
            )
            self._detect_thread.start()

            logger.info("唤醒词检测器已启动")
            return True

        except Exception as e:
            logger.error(f"启动检测器失败: {e}", exc_info=True)
            return False

    async def stop(self):
        self._stopping = True
        self._running = False

        # Remove audio listener
        if self.audio_codec:
            self.audio_codec.remove_audio_listener(self)
            self.audio_codec = None

        # 用哨兵唤醒阻塞在 queue.get() 上的检测线程
        if self._audio_queue:
            try:
                self._audio_queue.put_nowait(_STOP_SENTINEL)
            except queue_module.Full:
                try:
                    self._audio_queue.get_nowait()
                    self._audio_queue.put_nowait(_STOP_SENTINEL)
                except (queue_module.Empty, queue_module.Full):
                    pass

        # 等待检测线程自然退出（由哨兵触发）
        if self._detect_thread:
            self._detect_thread.join(timeout=1.0)
            if self._detect_thread.is_alive():
                logger.warning("唤醒词检测线程未在 1s 内退出")
            self._detect_thread = None

        # Clear queue
        self._drain_queue()
        self._audio_queue = None

        self._stopping = False
        logger.info("唤醒词检测器已停止")

    def _drain_queue(self):
        if not self._audio_queue:
            return
        while True:
            try:
                self._audio_queue.get_nowait()
            except queue_module.Empty:
                break

    async def reload(self, model_path: Optional[str] = None) -> bool:
        was_running = self._running
        codec = self.audio_codec

        logger.info(f"热重载唤醒词模型: {model_path}")

        # Re-initialize with new model
        if not await self.initialize(model_path):
            return False

        # Restart if was running
        if was_running and codec:
            return await self.start(codec)

        return True

    async def shutdown(self):
        """Fully shutdown and release all resources."""
        await self.stop()
        self._release_model()
        self.enabled = False
        logger.info("唤醒词检测器已关闭")

    def pause(self):
        """Pause detection (keeps model loaded)."""
        self._paused = True

    def resume(self):
        """Resume detection."""
        self._paused = False

    def _detect_worker(self):
        error_count = 0
        MAX_ERRORS = 5

        while self._running and not self._stopping:
            try:
                if self._paused or self._stopping:
                    time.sleep(0.1)
                    continue

                self._process_audio()
                # 音频帧 20ms/帧；队列有积压立即消费，空闲 10ms 轮询，降低无效唤醒。
                backlog = self._audio_queue.qsize() if self._audio_queue else 0
                time.sleep(0 if backlog > 4 else 0.01)
                error_count = 0

            except Exception as e:
                error_count += 1
                logger.error(f"检测循环错误 ({error_count}/{MAX_ERRORS}): {e}", exc_info=True)
                if self.on_error:
                    self._invoke_callback(self.on_error, e)

                if error_count >= MAX_ERRORS:
                    logger.critical("达到最大错误次数，停止检测")
                    break

                time.sleep(1)

    def _invoke_callback(self, cb, *args):
        """从检测线程把回调调度回主线程事件循环执行（协程/同步回调都支持）。"""
        if cb is None:
            return
        try:
            if asyncio.iscoroutinefunction(cb):
                def _schedule():
                    if self._loop and self._loop.is_running():
                        self._loop.call_soon_threadsafe(
                            lambda: asyncio.ensure_future(cb(*args))
                        )
                    else:
                        asyncio.ensure_future(cb(*args))
                _schedule()
            else:
                if self._loop and self._loop.is_running():
                    self._loop.call_soon_threadsafe(lambda: cb(*args))
                else:
                    cb(*args)
        except Exception as e:
            logger.error(f"唤醒词回调调度失败: {e}", exc_info=True)

    def _process_audio(self):
        if self._stopping or not self._audio_queue:
            return

        try:
            audio_data = self._audio_queue.get_nowait()
        except queue_module.Empty:
            return

        if audio_data is _STOP_SENTINEL:
            return

        if audio_data is None or len(audio_data) == 0:
            return

        detected_result = None

        with self._onnx_lock:
            if self._stopping or self._stream is None or self._keyword_spotter is None:
                return

            try:
                self._stream.accept_waveform(
                    sample_rate=self._sample_rate, waveform=audio_data
                )

                if self._keyword_spotter.is_ready(self._stream):
                    self._keyword_spotter.decode_stream(self._stream)
                    result = self._keyword_spotter.get_result(self._stream)

                    if result:
                        detected_result = result
                        self._keyword_spotter.reset_stream(self._stream)
            except Exception as e:
                logger.debug(f"处理音频时出错: {e}")

        if detected_result is not None:
            self._handle_detection(detected_result)

    def _handle_detection(self, result):
        # Anti-repeat check
        current_time = time.time()
        if current_time - self._last_detection_time < self._detection_cooldown:
            return

        self._last_detection_time = current_time
        logger.info(f"本地唤醒词命中: {result}")

        # 短暂暂停检测，让打断流程完成，避免旧音频触发重复检测
        self._paused = True
        try:
            self._invoke_callback(self.on_detected_callback, result, result)
        finally:
            # 快速退出：正在停止时跳过延迟和队列清理
            if self._stopping:
                self._paused = False
                return
            # 延迟后恢复检测（等待 abort + clear_audio_queue 完成）
            time.sleep(0.3)
            # 排空队列中残留的旧音频帧
            self._drain_queue()
            self._paused = False
