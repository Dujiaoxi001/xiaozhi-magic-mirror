"""
launcher.py — MMM-XiaoZhi Python 桥接启动器 (v9)

对接 py-xiaozhi 真实 ServiceContainer 事件总线与命令适配器：
  - 上行：设备状态 / 语音识别字幕 / TTS 回复字幕 / 音乐状态 / 歌词 / 连接状态
  - 下行：发文本、打断、开始/结束对话、音乐暂停/继续/停止/跳转
  - 用 NoOpViewport 替换 CLI 终端视口，避免抢占 stdin、把终端切成 raw 模式。

协议：stdout 每行一个 JSON 对象；诊断日志一律走 stderr。
"""
import asyncio
import json
import os
import sys
import traceback
from pathlib import Path

# --- 诊断：收到 SIGUSR1 时把全部线程栈转储到 /tmp/xz-stack.log ---
import faulthandler
import signal


def _dump_stack(signum, frame):
    try:
        with open("/tmp/xz-stack.log", "a") as f:
            f.write("\n===== SIGUSR1 stack dump =====\n")
            faulthandler.dump_traceback(f, all_threads=True)
    except Exception:
        pass


try:
    faulthandler.enable()
    signal.signal(signal.SIGUSR1, _dump_stack)
except Exception:
    pass


def _setup_path() -> str:
    """定位 py-xiaozhi 目录。

    优先环境变量，其次按 launcher.py 的位置推导项目根
    （<项目根>/MagicMirror/modules/MMM-XiaoZhi/python_bridge/launcher.py），
    最后退回 ~/py-xiaozhi。整个项目搬到任意路径都能用。
    """
    env_path = os.environ.get("PY_XIAOZHI_PATH", "").strip()
    here = Path(__file__).resolve()
    project_root = here.parents[4] if len(here.parents) > 4 else Path.home()
    candidates = [
        env_path,
        str(project_root / "py-xiaozhi"),
        str(Path.home() / "py-xiaozhi"),
        "/home/raspberry/py-xiaozhi",
    ]
    for c in candidates:
        if c and Path(c, "main.py").exists():
            sys.path.insert(0, c)
            return c
    return ""


XIAOZHI_PATH = _setup_path()

# 运行时数据：默认 <py-xiaozhi>/userdata，保证「只复制两个文件夹」就能带走配置与提醒
if XIAOZHI_PATH:
    os.environ.setdefault("XIAOZHI_DATA_DIR", str(Path(XIAOZHI_PATH) / "userdata"))


def send(msg_type: str, **kw) -> None:
    """向 MM 后端输出一行 JSON（唯一允许的 stdout 写入）。"""
    try:
        print(json.dumps({"type": msg_type, **kw}, ensure_ascii=False), flush=True)
    except Exception:
        pass


def log(msg: str) -> None:
    print(f"[launcher] {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# 空视口：替代 CLI 终端，不读键盘、不清屏、不碰 stdin
# ---------------------------------------------------------------------------
class NoOpViewport:
    async def start(self, mode: str = "cli") -> None:
        pass

    async def close(self) -> None:
        pass

    def set_status(self, status: str, connected: bool = True) -> None:
        pass

    def set_emotion(self, emotion: str) -> None:
        pass

    def set_chat_text(self, text: str) -> None:
        pass

    def set_music_line(self, text: str) -> None:
        pass

    def set_button_text(self, text: str) -> None:
        pass

    def set_auto_mode(self, auto_mode: bool) -> None:
        pass

    def is_auto_mode(self) -> bool:
        return False


def _patch_viewport() -> None:
    """把 create_viewport 换成 NoOpViewport，杜绝 CLI 终端抢占输入。"""
    try:
        import src.ui.shared.factory as factory  # noqa: WPS433
        factory.create_viewport = lambda *a, **k: NoOpViewport()
        log("viewport patched -> NoOpViewport")
    except Exception as e:
        log(f"patch viewport failed: {e}")


def _state_value(state) -> str:
    if state is None:
        return "idle"
    return getattr(state, "value", str(state))


class MirrorBridge:
    """订阅事件总线，把内部事件翻译成 MM JSON 消息。"""

    def __init__(self, container) -> None:
        self.container = container
        self.eb = container.event_bus

    def subscribe(self) -> None:
        from src.core.event_bus import Events

        self.eb.on(Events.DEVICE_STATE_CHANGED, self._on_state)
        self.eb.on(Events.INCOMING_JSON, self._on_incoming_json)
        self.eb.on(Events.MUSIC_STATE_CHANGED, self._on_music_state)
        self.eb.on(Events.MUSIC_LYRICS_UPDATE, self._on_music_lyrics)
        self.eb.on(Events.MUSIC_SPECTRUM, self._on_music_spectrum)
        self.eb.on(Events.REMINDER_UPDATE, self._on_reminder_update)
        self.eb.on(Events.REMINDER_DUE, self._on_reminder_due)
        self.eb.on(Events.REMINDER_SPEAK, self._on_reminder_speak)
        self.eb.on(Events.SCREEN_STATE, self._on_screen_state)
        self.eb.on(Events.PROTOCOL_CONNECTED, self._on_connected)
        self.eb.on(Events.PROTOCOL_DISCONNECTED, self._on_disconnected)
        self.eb.on(Events.NETWORK_ERROR, self._on_network_error)
        log("bridge subscribed to real events")

    async def _on_state(self, data) -> None:
        d = data if isinstance(data, dict) else {}
        new_state = _state_value(d.get("new_state"))
        old_state = _state_value(d.get("old_state"))
        send("state_change", state=new_state, previous=old_state)

    async def _on_incoming_json(self, message) -> None:
        if not isinstance(message, dict):
            return
        msg_type = message.get("type")
        if msg_type in ("stt", "tts"):
            text = message.get("text")
            if text:
                send("subtitle", role=msg_type, text=str(text))
        elif msg_type == "llm":
            emotion = message.get("emotion")
            if emotion:
                send("emotion", emotion=str(emotion))

    async def _on_music_state(self, data) -> None:
        if data is None:
            return
        send(
            "music_update",
            state=getattr(data, "state", ""),
            song=getattr(data, "song", ""),
            position=getattr(data, "position", 0),
            duration=getattr(data, "duration", 0),
            pause_source=getattr(data, "pause_source", None),
            artist=getattr(data, "artist", "") or "",
            album=getattr(data, "album", "") or "",
            cover=getattr(data, "cover", "") or "",
        )

    async def _on_music_spectrum(self, data) -> None:
        bars = data.get("bars", []) if isinstance(data, dict) else []
        send("music_spectrum", bars=bars)

    async def _on_reminder_update(self, data) -> None:
        send("reminder_update", data=data if isinstance(data, dict) else {})

    async def _on_reminder_due(self, data) -> None:
        send("reminder_due", data=data if isinstance(data, dict) else {})

    async def _on_reminder_speak(self, data) -> None:
        """到点主动播报：直接走底层协议，先确保音频通道打开再发文本，
        绕过 ui_session 的 listen 状态机残留导致通道未开的竞态。"""
        text = (data or {}).get("text", "") if isinstance(data, dict) else ""
        if not text:
            return
        proto = self.container.protocol
        try:
            # 强制建立音频通道（底层 open_audio_channel，可靠）
            ok = await proto.connect()
            if not ok:
                log("reminder speak: audio channel connect failed")
                return
            # 通道就绪后发送 listen/detect，服务端会走 LLM + TTS 播报
            await proto.send_wake_word_detected(text)
            log(f"reminder speak sent: {text}")
        except Exception as e:
            log(f"reminder speak failed: {e}")

    async def _on_screen_state(self, data) -> None:
        send("screen_state", data=data if isinstance(data, dict) else {})

    async def _on_music_lyrics(self, data) -> None:
        if data is None:
            return
        send(
            "lyrics_update",
            text=getattr(data, "text", ""),
            time_sec=getattr(data, "time_sec", 0),
            song_id=getattr(data, "song_id", None),
        )

    async def _on_connected(self, _=None) -> None:
        send("connection", connected=True)

    async def _on_disconnected(self, _=None) -> None:
        send("connection", connected=False)

    async def _on_network_error(self, message=None) -> None:
        send("connection", connected=False, error=str(message) if message else "network error")


# ---------------------------------------------------------------------------
# 下行命令：MM -> py-xiaozhi
# ---------------------------------------------------------------------------
class CommandDispatcher:
    def __init__(self, container) -> None:
        self.container = container
        self.eb = container.event_bus

    async def dispatch(self, msg: dict) -> None:
        from src.core.event_bus import Events

        cmd = msg.get("type")
        try:
            if cmd == "send_text":
                text = (msg.get("text") or "").strip()
                if text:
                    await self.eb.emit(Events.UI_SEND_TEXT, {"text": text})

            elif cmd == "abort":
                await self.eb.emit(Events.UI_ABORT_REQUEST)

            elif cmd == "start_conversation":
                await self.eb.emit(Events.UI_AUTO_START)

            elif cmd == "stop_listening":
                await self.container.create_plugin_commands().stop_listening()

            elif cmd == "music":
                await self._music(msg)

            elif cmd == "quit":
                self.container.tasks.request_shutdown()

            else:
                log(f"unknown command: {cmd}")
        except Exception as e:
            log(f"dispatch {cmd} failed: {e}")
            traceback.print_exc(file=sys.stderr)

    async def _music(self, msg: dict) -> None:
        player = self.container.music_player
        if player is None:
            send("music_error", message="music player not ready")
            return
        action = msg.get("action")
        if action == "pause":
            await player.pause(source="manual")
        elif action == "resume":
            await player.resume()
        elif action == "stop":
            await player.stop()
        elif action == "seek":
            await player.seek(position=msg.get("position"), percent=msg.get("percent"))
        elif action == "status":
            status = await player.get_status()
            send("music_status", **status)
        else:
            log(f"unknown music action: {action}")


async def stdin_loop(dispatcher: CommandDispatcher) -> None:
    """在事件循环里异步读 stdin 行，解析后投递命令。"""
    loop = asyncio.get_running_loop()
    while True:
        line = await loop.run_in_executor(None, sys.stdin.readline)
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            log(f"non-json stdin: {line[:80]}")
            continue
        asyncio.create_task(dispatcher.dispatch(msg))


async def main() -> int:
    send("log", message="MMM-XiaoZhi launcher starting...")

    if not XIAOZHI_PATH:
        send("error", message="py-xiaozhi source not found")
        return 1

    from src.utils.config_manager import initialize_config
    try:
        initialize_config()
    except TypeError:
        for cp in (
            os.path.join(XIAOZHI_PATH, "userdata", "config", "config.json"),
            os.path.expanduser("~/.local/share/py-xiaozhi/config/config.json"),
            os.path.join(XIAOZHI_PATH, "config.json"),
        ):
            if os.path.exists(cp):
                initialize_config(cp)
                break

    # 性能：统一初始化日志系统，避免 loguru 默认 DEBUG 刷屏并重复写盘
    from src.logging import load_logging_config, setup_logging
    setup_logging(enable_console=False, config=load_logging_config())

    _patch_viewport()

    from src.bootstrap.container import ServiceContainer

    container = ServiceContainer()
    bridge = MirrorBridge(container)
    bridge.subscribe()
    dispatcher = CommandDispatcher(container)

    # 后台跑容器（cli 模式仅用于装配，视口已被替换为空实现）
    app_task = asyncio.create_task(container.run(mode="cli", protocol="websocket"))

    # 等核心插件起来
    await asyncio.sleep(3)
    send("ready", message="XiaoZhi bridge ready")

    # 启动手机网页控制端（WebPanel），后台常驻
    try:
        from src.webpanel.server import start_webpanel
        webpanel_task, webpanel_server = await start_webpanel(container)
        send("log", message="WebPanel started")
    except Exception as e:
        log(f"webpanel start failed: {e}")


    stdin_task = asyncio.create_task(stdin_loop(dispatcher))

    done, _ = await asyncio.wait({app_task, stdin_task}, return_when=asyncio.FIRST_COMPLETED)
    for t in done:
        if t is app_task and t.exception():
            send("error", message=f"container error: {t.exception()}")

    try:
        container.tasks.request_shutdown()
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    try:
        rc = asyncio.run(main())
        sys.exit(rc or 0)
    except Exception as e:
        send("error", message=str(e))
        traceback.print_exc(file=sys.stderr)
        sys.exit(1)
