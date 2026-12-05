import asyncio
import os
import signal
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlparse

import numpy as np

from src.constants.constants import AudioConfig
from src.logging import get_logger
from src.utils.resource_finder import get_ffmpeg_path, get_ffprobe_path

logger = get_logger()


def _dbg(msg: str) -> None:
    """独立调试打点（绕开日志重定向），与 playback.py 同一文件。"""
    try:
        import time as _t
        with open("/tmp/xz-next-debug.log", "a") as f:
            f.write(f"{_t.strftime('%H:%M:%S')} {msg}\n")
    except Exception:
        pass

_SUBPROCESS_KW = (
    {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}
)

# 二进制可用性预检结果缓存：首次检查通过后不再重复起 -version 子进程
_ffmpeg_checked: bool | None = None
_ffprobe_checked: bool | None = None

# 本地路径或 http(s) 流
AudioSource = str | Path


def is_http_url(source: AudioSource) -> bool:
    text = str(source).strip()
    return text.startswith("http://") or text.startswith("https://")


def _source_label(source: AudioSource) -> str:
    if is_http_url(source):
        host = urlparse(str(source)).hostname or "http"
        return f"stream:{host}"
    path = Path(source)
    return path.name


def _ffmpeg_header_args(headers: Mapping[str, str] | None) -> list[str]:
    """拼给 ffmpeg 的 -headers / -user_agent（HTTP 源常用）."""
    if not headers:
        return []
    args: list[str] = []
    ua = None
    lines: list[str] = []
    for key, value in headers.items():
        if not value:
            continue
        if key.lower() == "user-agent":
            ua = str(value)
            continue
        lines.append(f"{key}: {value}")
    if lines:
        blob = "".join(f"{line}\r\n" for line in lines)
        args.extend(["-headers", blob])
    if ua:
        args.extend(["-user_agent", ua])
    return args


class MusicDecoder:
    """只负责把音源解成 PCM；缓存预取不走这里（避免和播放进度绑死）."""

    @staticmethod
    async def get_duration(
        source: AudioSource,
        headers: Mapping[str, str] | None = None,
    ) -> float:
        """ffprobe 取时长；source 可以是本地文件或 http(s) URL."""
        try:
            ffprobe = get_ffprobe_path()
            global _ffprobe_checked
            if _ffprobe_checked is None:
                try:
                    check = await asyncio.create_subprocess_exec(
                        ffprobe,
                        "-version",
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        **_SUBPROCESS_KW,
                    )
                    await check.wait()
                    _ffprobe_checked = True
                except FileNotFoundError:
                    logger.warning(
                        "ffprobe 不可用（未找到内置 libs/ffmpeg 且系统 PATH 无 ffprobe），"
                        f"无法获取音频时长。尝试路径: {ffprobe}"
                    )
                    _ffprobe_checked = False
                    return 0
                except OSError as e:
                    logger.warning(f"ffprobe 启动失败: {ffprobe}: {e}", exc_info=True)
                    _ffprobe_checked = False
                    return 0
            elif not _ffprobe_checked:
                return 0

            cmd = [ffprobe, "-v", "error"]
            if is_http_url(source):
                cmd.extend(_ffmpeg_header_args(headers))
            cmd.extend(
                [
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(source),
                ]
            )

            process = await asyncio.create_subprocess_exec(
                *cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **_SUBPROCESS_KW
            )

            stdout, stderr = await process.communicate()

            if process.returncode == 0:
                duration_str = stdout.decode("utf-8").strip()
                duration = float(duration_str)
                logger.debug(f"解析音频时长: {duration:.2f}秒 ({_source_label(source)})")
                return duration
            else:
                error_msg = stderr.decode("utf-8", errors="ignore")
                logger.warning(f"ffprobe 获取时长失败: {error_msg}")
                return 0

        except Exception as e:
            logger.warning(f"解析音频时长失败: {e}", exc_info=True)
            return 0

    def __init__(self, sample_rate: int = 24000, channels: int = 1):
        self.sample_rate = sample_rate
        self.channels = channels
        self._process: subprocess.Process | None = None
        self._decode_task: asyncio.Task | None = None
        self._stopped = False

    async def start_decode(
        self,
        source: AudioSource,
        output_queue: asyncio.Queue,
        start_position: float = 0.0,
        headers: Mapping[str, str] | None = None,
        cache_path: Path | None = None,
    ) -> bool:
        """开始解码。source 为本地路径或 http(s)。

        cache_path 已废弃忽略：缓存由后台按网速 copy，不跟播放进度绑。
        """
        _ = cache_path
        http = is_http_url(source)
        if not http:
            path = Path(source)
            if not path.exists():
                logger.error(f"音频文件不存在: {path}")
                return False
            source = path

        self._stopped = False

        try:
            ffmpeg = get_ffmpeg_path()
            global _ffmpeg_checked
            if _ffmpeg_checked is None:
                try:
                    result = await asyncio.create_subprocess_exec(
                        ffmpeg,
                        "-version",
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        **_SUBPROCESS_KW,
                    )
                    await result.wait()
                    if result.returncode not in (0, None):
                        logger.error(
                            f"FFmpeg 无法启动（退出码 {result.returncode}）: {ffmpeg}。"
                            "安装包应内置可移植二进制；若仍失败请反馈版本与平台。"
                            "源码运行请执行 ./scripts/bundle_ffmpeg.sh 或安装系统 ffmpeg"
                        )
                        return False
                    _ffmpeg_checked = True
                except FileNotFoundError:
                    logger.error(
                        "FFmpeg 不可用：未找到内置 libs/ffmpeg/<plat>/<arch>/ffmpeg，"
                        f"且系统 PATH 中也没有。尝试路径: {ffmpeg}。"
                        "安装包用户无需单独安装系统 FFmpeg；若使用安装包仍失败，"
                        "请重新下载完整安装包。源码运行请安装 ffmpeg 或执行 "
                        "./scripts/bundle_ffmpeg.sh"
                    )
                    return False
                except OSError as e:
                    logger.error(
                        f"FFmpeg 启动失败（可能缺少动态库）: {ffmpeg}: {e}",
                        exc_info=True,
                    )
                    return False
            elif not _ffmpeg_checked:
                return False

            cmd = [ffmpeg]

            if http:
                cmd.extend(
                    [
                        "-reconnect",
                        "1",
                        "-reconnect_streamed",
                        "1",
                        "-reconnect_delay_max",
                        "5",
                    ]
                )
                cmd.extend(_ffmpeg_header_args(headers))

            if start_position > 0.1:
                cmd.extend(["-ss", f"{start_position:.3f}"])

            cmd.extend(
                [
                    "-i",
                    str(source),
                    "-f",
                    "s16le",
                    "-ar",
                    str(self.sample_rate),
                    "-ac",
                    str(self.channels),
                    "-loglevel",
                    "error",
                    "-",
                ]
            )

            self._process = await asyncio.create_subprocess_exec(
                *cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **_SUBPROCESS_KW
            )

            self._decode_task = asyncio.create_task(self._read_pcm_stream(output_queue))

            position_info = f" from {start_position:.1f}s" if start_position > 0 else ""
            mode = "流式" if http else "文件"
            logger.info(
                f"开始解码音频({mode}): {_source_label(source)}{position_info} "
                f"[{self.sample_rate}Hz, {self.channels}ch]"
            )
            return True

        except Exception as e:
            logger.error(f"启动音频解码失败: {e}", exc_info=True)
            return False

    async def _read_pcm_stream(self, output_queue: asyncio.Queue):
        frame_duration_ms = AudioConfig.FRAME_DURATION
        frame_size_samples = int(self.sample_rate * (frame_duration_ms / 1000))
        frame_size_bytes = frame_size_samples * 2 * self.channels
        logger.info(
            f"解码器参数: 帧大小={frame_size_samples}样本, "
            f"{frame_size_bytes}字节, {frame_duration_ms}ms"
        )

        eof_reached = False
        frame_count = 0

        try:
            while not self._stopped:
                chunk = await self._process.stdout.read(frame_size_bytes)

                if not chunk:
                    duration_decoded = frame_count * frame_duration_ms / 1000
                    logger.info(
                        f"音频解码完成，共 {frame_count} 帧，时长约 {duration_decoded:.1f}秒"
                    )

                    if self._process:
                        try:
                            await asyncio.wait_for(self._process.wait(), timeout=2.0)
                        except (asyncio.TimeoutError, Exception):
                            pass
                        try:
                            stderr_output = await self._process.stderr.read()
                            if stderr_output:
                                err = stderr_output.decode("utf-8", errors="ignore")
                                if err.strip():
                                    logger.warning(f"FFmpeg: {err.strip()[:300]}")
                        except Exception as e:
                            logger.debug(f"读取 FFmpeg stderr 失败: {e}")

                    eof_reached = True
                    break

                frame_count += 1

                audio_array_int16 = np.frombuffer(chunk, dtype=np.int16)
                audio_array = audio_array_int16.astype(np.float32) / 32768.0

                if self.channels > 1:
                    audio_array = audio_array.reshape(-1, self.channels)

                # 节拍完全由下游背压决定：queue 满则在 put 处等位
                # （AudioCodec.write_pcm_direct 按缓冲水位放行）。
                # 不再用「墙钟-起播时刻」限速——暂停期间墙钟照走，
                # 恢复后会误判落后而全速灌数据，把播放队列冲爆。
                await output_queue.put(audio_array)

        except asyncio.CancelledError:
            logger.debug("解码任务被取消")
        except Exception as e:
            logger.error(f"读取 PCM 流失败: {e}", exc_info=True)
        finally:
            if eof_reached:
                try:
                    await output_queue.put(None)
                except Exception as e:
                    logger.debug(f"发送 EOF 信号失败: {e}")

    async def stop(self):
        if self._stopped:
            _dbg("decoder.stop: 已 stopped，直接返回")
            return

        self._stopped = True
        logger.debug("停止音频解码器")
        _dbg("decoder.stop: 进入停止流程")

        if self._decode_task and not self._decode_task.done():
            self._decode_task.cancel()
            _dbg("decoder.stop: 等待 decode_task 结束")
            try:
                # 性能：切歌时旧解码器会被立即替换，无需优雅退出。
                # 原先 2s 等待会阻塞 MCP 工具返回，让播报晚 2-4 秒。
                await asyncio.wait_for(self._decode_task, timeout=0.2)
            except asyncio.TimeoutError:
                _dbg("decoder.stop: decode_task 超时未结束(0.2s)，继续收尾")
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.error(f"解码任务异常: {e}", exc_info=True)
        _dbg("decoder.stop: decode_task 已处理")

        proc = self._process
        self._process = None
        if proc is not None and proc.returncode is None:
            pid = proc.pid
            try:
                proc.terminate()
                _dbg("decoder.stop: 已 terminate，等待 proc 退出")
                # 性能：缩短等待，避免阻塞 MCP 工具返回导致播报延迟
                await asyncio.wait_for(proc.wait(), timeout=0.3)
            except asyncio.TimeoutError:
                try:
                    _dbg("decoder.stop: terminate 超时，kill 进程")
                    proc.kill()
                    # 性能：kill 后短等即可，避免累计到数秒
                    await asyncio.wait_for(proc.wait(), timeout=0.5)
                except Exception as e:
                    logger.debug(f"强制结束 FFmpeg 失败: {e}")
            except ProcessLookupError:
                pass
            except Exception as e:
                if str(e).strip():
                    logger.debug(f"结束 FFmpeg 进程: {e}")
            # 兜底：进程仍未回收时按 pid 二次 SIGKILL（防残留成孤儿双写）
            try:
                if proc.returncode is None:
                    os.kill(pid, signal.SIGKILL)
                    _dbg(f"decoder.stop: 二次 kill pid={pid}")
            except ProcessLookupError:
                pass
            except Exception:
                pass
        _dbg("decoder.stop: 完成")

    @staticmethod
    def kill_stale(keep_pid: int | None = None) -> int:
        """兜底扫描并清理残留的 ffmpeg 解码子进程（切歌漏清时回收）。

        只匹配命令行带本解码器特征（s16le 或 Music 目录）的 ffmpeg，
        避免误杀其它程序。返回杀掉的进程数。
        """
        killed = 0
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            pid = int(entry)
            if keep_pid is not None and pid == keep_pid:
                continue
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    cmd = f.read().replace(b"\x00", b" ").decode("utf-8", "ignore")
                if "ffmpeg" in cmd and ("s16le" in cmd or "/Music/" in cmd):
                    os.kill(pid, signal.SIGKILL)
                    killed += 1
                    _dbg(f"kill_stale: 清理残留 ffmpeg pid={pid}")
            except (ProcessLookupError, PermissionError, FileNotFoundError):
                continue
            except Exception:
                continue
        return killed

    def is_running(self) -> bool:
        return (
            not self._stopped
            and self._process is not None
            and self._process.returncode is None
        )

    async def wait_completion(self):
        if self._decode_task and not self._decode_task.done():
            try:
                await self._decode_task
            except Exception as e:
                logger.error(f"等待解码完成失败: {e}", exc_info=True)
