"""
run_xiaozhi_for_mirror.py - py-xiaozhi + MagicMirror 桥接（headless 安全版）
"""
import sys
import os

# 项目根目录
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# ========== 在最顶部就把 GuiViewManager 替换掉 ==========
# 这样无论谁在什么时候 import，拿到的都是我们的 Dummy 类

class _HeadlessGuiViewManager:
    """替代 GuiViewManager 的空壳，所有方法都是空操作"""
    def __init__(self, *args, **kwargs):
        pass

    async def start(self):
        print("[MirrorBridge] ✅ GuiViewManager.start() 已跳过（headless）", flush=True)

    async def stop(self):
        pass

    def close(self):
        pass

    def __getattr__(self, name):
        return lambda *a, **kw: None


# 先确保模块还没被完整加载时就预注册
# 等真正 import 时，我们的类已经在模块里了
import types
_dummy_module = types.ModuleType("src.ui.gui.manager")
_dummy_module.GuiViewManager = _HeadlessGuiViewManager
# 同时把其他可能需要的属性也加上
_dummy_module.__file__ = "/dev/null"
sys.modules["src.ui.gui.manager"] = _dummy_module

# 补齐父级包（不覆盖真实目录，只确保 import 链不断）
for _pkg_name, _pkg_path in [
    ("src", os.path.join(os.path.dirname(os.path.abspath(__file__)), "src")),
    ("src.ui", os.path.join(os.path.dirname(os.path.abspath(__file__)), "src", "ui")),
    ("src.ui.gui", os.path.join(os.path.dirname(os.path.abspath(__file__)), "src", "ui", "gui")),
]:
    if _pkg_name not in sys.modules:
        _m = types.ModuleType(_pkg_name)
        _m.__path__ = [_pkg_path]
        sys.modules[_pkg_name] = _m

# ============================================================

import argparse
import asyncio
import json
import signal


def parse_args():
    parser = argparse.ArgumentParser(description="py-xiaozhi + MagicMirror 桥接启动器")
    parser.add_argument("--mode", choices=["gui", "cli", "tui", "gpio"], default="gui")
    parser.add_argument("--protocol", choices=["mqtt", "websocket"], default="websocket")
    parser.add_argument("--skip-activation", action="store_true")
    parser.add_argument("--mirror-host", default="127.0.0.1")
    parser.add_argument("--mirror-port", type=int, default=18765)
    return parser.parse_args()


class MirrorBridge:
    def __init__(self, host, port):
        self._host = host
        self._port = port
        self._server = None
        self._clients = set()
        self._queue = asyncio.Queue()
        self._pump_task = None

    async def start(self):
        self._server = await asyncio.start_server(self._on_connect, self._host, self._port)
        self._pump_task = asyncio.create_task(self._pump())
        print(f"[MirrorBridge] ✅ 监听 {self._host}:{self._port}", flush=True)

    async def stop(self):
        if self._pump_task:
            self._pump_task.cancel()
        for w in list(self._clients):
            try:
                w.close()
            except Exception:
                pass
        self._clients.clear()
        if self._server:
            self._server.close()
            await self._server.wait_closed()

    def emit(self, payload: dict):
        try:
            self._queue.put_nowait(json.dumps(payload, ensure_ascii=False))
        except Exception:
            pass

    async def _pump(self):
        while True:
            try:
                msg = await self._queue.get()
            except asyncio.CancelledError:
                break
            data = (msg + "\n").encode("utf-8")
            dead = []
            for w in list(self._clients):
                try:
                    w.write(data)
                    await w.drain()
                except Exception:
                    dead.append(w)
            for w in dead:
                self._clients.discard(w)
                try:
                    w.close()
                except Exception:
                    pass

    async def _on_connect(self, reader, writer):
        peer = writer.get_extra_info("peername")
        print(f"[MirrorBridge] MagicMirror 接入: {peer}", flush=True)
        self._clients.add(writer)
        try:
            writer.write(json.dumps({"type": "hello", "text": "connected"}).encode() + b"\n")
            await writer.drain()
            while True:
                line = await reader.readline()
                if not line:
                    break
        except Exception:
            pass
        finally:
            self._clients.discard(writer)
            try:
                writer.close()
            except Exception:
                pass


def install_ui_presenter_patch(bridge: MirrorBridge):
    """只 patch UiPresenter（你的原始逻辑）"""
    from src.plugins.ui_presenter import UiPresenter

    orig = {
        "set_status": UiPresenter.set_status,
        "set_emotion": UiPresenter.set_emotion,
        "set_chat_text": UiPresenter.set_chat_text,
        "set_music_line": UiPresenter.set_music_line,
        "set_button_text": UiPresenter.set_button_text,
        "set_auto_mode": UiPresenter.set_auto_mode,
    }

    def make_patched(name, orig_fn):
        def patched(self, *args, **kwargs):
            try:
                result = orig_fn(self, *args, **kwargs)
            except Exception:
                result = None
            try:
                if name == "set_chat_text":
                    bridge.emit({"type": "chat", "text": args[0] if args else ""})
                elif name == "set_emotion":
                    bridge.emit({"type": "emotion", "emotion": args[0] if args else "neutral"})
                elif name == "set_status":
                    bridge.emit({"type": "status", "connected": args[1] if len(args) > 1 else True, "text": args[0] if args else ""})
                elif name == "set_music_line":
                    bridge.emit({"type": "music_line", "text": args[0] if args else ""})
                elif name == "set_button_text":
                    bridge.emit({"type": "button", "text": args[0] if args else ""})
                elif name == "set_auto_mode":
                    bridge.emit({"type": "auto_mode", "auto": bool(args[0] if args else True)})
            except Exception:
                pass
            return result
        return patched

    for name, fn in orig.items():
        setattr(UiPresenter, name, make_patched(name, fn))

    print("[MirrorBridge] ✅ UiPresenter 已打补丁", flush=True)


async def main_async(args):
    bridge = MirrorBridge(args.mirror_host, args.mirror_port)
    await bridge.start()

    # 验证 GuiViewManager 是否已经被替换
    import src.ui.gui.manager as _gm
    if hasattr(_gm, "GuiViewManager"):
        actual = _gm.GuiViewManager
        if actual is _HeadlessGuiViewManager:
            print("[MirrorBridge] ✅ GuiViewManager 确认已替换为 Headless 版本", flush=True)
        else:
            # 如果小智已经覆盖了我们的版本，再强制换回来
            print(f"[MirrorBridge] ⚠️ GuiViewManager 被覆盖为 {actual}，强制重新替换", flush=True)
            _gm.GuiViewManager = _HeadlessGuiViewManager

    install_ui_presenter_patch(bridge)

    import main as xz_main
    exit_code = 1
    try:
        exit_code = await xz_main.start_app(args.mode, args.protocol, args.skip_activation)
    finally:
        await bridge.stop()
    return exit_code


def main():
    args = parse_args()

    from src.utils.config_manager import initialize_config
    initialize_config()
    from src.logging import load_logging_config, setup_logging
    setup_logging(enable_console=(args.mode not in ("cli", "tui")), config=load_logging_config())
    from src.logging import get_logger
    logger = get_logger()

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    shutdown_flag = {"requested": False}

    def _sigint(*_):
        if shutdown_flag["requested"]:
            os._exit(130)
        shutdown_flag["requested"] = True
        logger.info("收到 SIGINT，正在退出…")

    signal.signal(signal.SIGINT, _sigint)

    try:
        exit_code = loop.run_until_complete(main_async(args))
    except KeyboardInterrupt:
        exit_code = 0
    except Exception as e:
        logger.error(f"异常退出: {e}", exc_info=True)
        exit_code = 1
    finally:
        loop.close()
    sys.exit(exit_code)


if __name__ == "__main__":
    main()