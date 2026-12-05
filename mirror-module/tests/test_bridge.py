"""
test_bridge.py — 测试 MMM-XiaoZhi 桥接器核心逻辑

运行: cd MMM-XiaoZhi && python -m pytest tests/ -v
"""

import sys
import os
import io
import json
import asyncio
import pytest
from unittest.mock import MagicMock, AsyncMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from python_bridge import MirrorBridge, MirrorMCPExecutor, send_message, log, error


# ==================== Mock EventBus ====================

class MockEventBus:
    def __init__(self):
        self._subscribers = {}
        self.published_events = []

    def subscribe(self, event_type, handler):
        self._subscribers.setdefault(event_type, []).append(handler)

    async def publish(self, event_type, data):
        self.published_events.append((event_type, data))
        for h in self._subscribers.get(event_type, []):
            if asyncio.iscoroutinefunction(h):
                await h(data)
            else:
                h(data)


# ==================== CaptureStdout (sync + async) ====================

class CaptureStdout:
    """捕获 stdout，同时支持 sync 和 async 上下文管理"""

    def __init__(self):
        self.buffer = io.StringIO()
        self._old = None

    def __enter__(self):
        self._old = sys.stdout
        sys.stdout = self
        return self

    def __exit__(self, *a):
        sys.stdout = self._old

    async def __aenter__(self):
        return self.__enter__()

    async def __aexit__(self, *a):
        self.__exit__(*a)

    def write(self, s):
        self.buffer.write(s)

    def flush(self):
        pass

    def get_messages(self):
        self.buffer.seek(0)
        out = []
        for line in self.buffer.readlines():
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
        return out

    def clear(self):
        self.buffer = io.StringIO()


@pytest.fixture
def capture():
    cap = CaptureStdout()
    old = sys.stdout
    sys.stdout = cap
    yield cap
    sys.stdout = old


@pytest.fixture
def event_bus():
    return MockEventBus()


@pytest.fixture
def bridge():
    return MirrorBridge(app=None)


# ==================== MirrorBridge 测试 ====================

class TestMirrorBridge:

    async def test_subscribe_registers_all_handlers(self, bridge, event_bus):
        await bridge.subscribe(event_bus)
        expected = [
            "device_state_changed", "state_changed",
            "stt_result", "speech_recognized",
            "tts_text", "tts_chunk", "tts_complete",
            "music_state_changed", "music_playing", "music_stopped",
            "voice_level", "audio_level",
            "mcp_tool_call", "tool_call",
            "activation_required", "device_activated",
        ]
        for evt in expected:
            assert evt in event_bus._subscribers, f"未订阅: {evt}"

    async def test_state_change_emits_json(self, bridge, event_bus, capture):
        async with capture:
            await bridge.subscribe(event_bus)
            await event_bus.publish("device_state_changed",
                {"state": "listening", "previous": "idle"})
        m = capture.get_messages()
        sc = [x for x in m if x["type"] == "state_change"]
        assert len(sc) == 1 and sc[0]["state"] == "listening"

    async def test_stt_result_emits_text(self, bridge, event_bus, capture):
        async with capture:
            await bridge.subscribe(event_bus)
            await event_bus.publish("stt_result",
                {"text": "今天天气怎么样", "is_final": True})
        m = capture.get_messages()
        s = [x for x in m if x["type"] == "stt"]
        assert s and s[0]["text"] == "今天天气怎么样"

    async def test_tts_chunk_streaming(self, bridge, event_bus, capture):
        async with capture:
            await bridge.subscribe(event_bus)
            await event_bus.publish("tts_chunk", {"text": "今天"})
            await event_bus.publish("tts_chunk", {"text": "天气晴朗"})
            await event_bus.publish("tts_complete", {"full_text": "今天天气晴朗"})
        m = capture.get_messages()
        chunks = [x for x in m if x["type"] == "tts_chunk"]
        finals = [x for x in m if x["type"] == "tts_final"]
        assert len(chunks) == 2
        assert chunks[0]["text"] == "今天"
        assert len(finals) == 1

    async def test_music_update(self, bridge, event_bus, capture):
        async with capture:
            await bridge.subscribe(event_bus)
            await event_bus.publish("music_state_changed", {
                "title": "晴天", "artist": "周杰伦",
                "cover": "http://x.com/c.jpg", "progress": 35, "playing": True,
            })
        m = capture.get_messages()
        mu = [x for x in m if x["type"] == "music_update"]
        assert mu and mu[0]["music"]["title"] == "晴天" and mu[0]["playing"]

    async def test_music_stop(self, bridge, event_bus, capture):
        async with capture:
            await bridge.subscribe(event_bus)
            await event_bus.publish("music_stopped", {})
        m = capture.get_messages()
        assert any(x["type"] == "music_stop" for x in m)

    async def test_voice_level(self, bridge, event_bus, capture):
        async with capture:
            await bridge.subscribe(event_bus)
            await event_bus.publish("voice_level", {"level": 75})
        m = capture.get_messages()
        vl = [x for x in m if x["type"] == "voice_level"]
        assert vl and vl[0]["level"] == 75

    async def test_activation_required(self, bridge, event_bus, capture):
        async with capture:
            await bridge.subscribe(event_bus)
            await event_bus.publish("activation_required",
                {"code": "582341", "url": "https://x.com"})
        m = capture.get_messages()
        a = [x for x in m if x["type"] == "activation_required"]
        assert a and a[0]["code"] == "582341"

    async def test_mcp_tool_view_switch(self, bridge, event_bus, capture):
        async with capture:
            await bridge.subscribe(event_bus)
            await event_bus.publish("mcp_tool_call", {
                "name": "mirror_switch_view",
                "arguments": {"view": "weather"}})
        m = capture.get_messages()
        assert any(x["type"] == "view_switch" for x in m)

    async def test_mcp_tool_brightness(self, bridge, event_bus, capture):
        async with capture:
            await bridge.subscribe(event_bus)
            await event_bus.publish("mcp_tool_call", {
                "name": "mirror_set_brightness",
                "arguments": {"level": 30}})
        m = capture.get_messages()
        b = [x for x in m if x["type"] == "brightness"]
        assert b and b[0]["level"] == 30

    async def test_mcp_tool_show_message(self, bridge, event_bus, capture):
        async with capture:
            await bridge.subscribe(event_bus)
            await event_bus.publish("mcp_tool_call", {
                "name": "mirror_show_message",
                "arguments": {"message": "记得喝水", "duration": 3000}})
        m = capture.get_messages()
        sm = [x for x in m if x["type"] == "show_message"]
        assert sm and sm[0]["message"] == "记得喝水"

    async def test_unknown_mcp_tool_forwarded(self, bridge, event_bus, capture):
        async with capture:
            await bridge.subscribe(event_bus)
            capture.clear()
            await event_bus.publish("mcp_tool_call", {
                "name": "other_tool", "arguments": {"foo": "bar"}})
        m = capture.get_messages()
        mt = [x for x in m if x["type"] == "mcp_tool"]
        assert len(mt) == 1


# ==================== MirrorMCPExecutor 测试 ====================

class TestMirrorMCPExecutor:

    async def test_execute_switch_view(self, event_bus):
        ex = MirrorMCPExecutor(event_bus=event_bus, app=None)
        r = await ex.execute("mirror_switch_view", {"view": "music"})
        assert r["success"] and r["view"] == "music"

    async def test_execute_play_music(self, event_bus):
        ex = MirrorMCPExecutor(event_bus=event_bus, app=None)
        r = await ex.execute("mirror_play_music",
            {"query": "晴天", "title": "晴天", "artist": "周杰伦"})
        assert r["success"] and "晴天" in r["message"]

    async def test_execute_pause_music(self, event_bus):
        ex = MirrorMCPExecutor(event_bus=event_bus, app=None)
        r = await ex.execute("mirror_pause_music", {})
        assert r["success"]

    async def test_execute_show_message(self, event_bus):
        ex = MirrorMCPExecutor(event_bus=event_bus, app=None)
        r = await ex.execute("mirror_show_message",
            {"message": "下午3点开会", "duration": 8000})
        assert r["success"]

    async def test_execute_set_brightness(self, event_bus):
        ex = MirrorMCPExecutor(event_bus=event_bus, app=None)
        r = await ex.execute("mirror_set_brightness",
            {"level": 45, "auto_adjust": True})
        assert r["success"] and r["level"] == 45

    async def test_execute_show_weather(self, event_bus):
        ex = MirrorMCPExecutor(event_bus=event_bus, app=None)
        r = await ex.execute("mirror_show_weather",
            {"location": "西安", "days": 5})
        assert r["success"]

    async def test_execute_unknown_tool(self, event_bus):
        ex = MirrorMCPExecutor(event_bus=event_bus, app=None)
        r = await ex.execute("nonexistent_tool", {})
        assert not r["success"]

    async def test_execute_with_exception(self, event_bus):
        ex = MirrorMCPExecutor(event_bus=event_bus, app=None)
        with patch.object(ex, '_switch_view', side_effect=Exception("boom")):
            r = await ex.execute("mirror_switch_view", {"view": "home"})
        assert not r["success"] and "boom" in r["error"]


# ==================== 工具定义测试 ====================

class TestToolDefinitions:

    def test_count(self):
        from python_bridge.mirror_mcp_tools import MIRROR_TOOLS
        assert len(MIRROR_TOOLS) == 8

    def test_required_fields(self):
        from python_bridge.mirror_mcp_tools import MIRROR_TOOLS
        for t in MIRROR_TOOLS:
            assert "name" in t and "description" in t and "parameters" in t

    def test_unique_names(self):
        from python_bridge.mirror_mcp_tools import MIRROR_TOOLS
        names = [t["name"] for t in MIRROR_TOOLS]
        assert len(names) == len(set(names))

    def test_expected_tools(self):
        from python_bridge.mirror_mcp_tools import MIRROR_TOOLS
        names = {t["name"] for t in MIRROR_TOOLS}
        expected = {
            "mirror_switch_view", "mirror_play_music", "mirror_pause_music",
            "mirror_show_message", "mirror_set_brightness",
            "mirror_show_weather", "mirror_take_screenshot", "mirror_voice_feedback",
        }
        assert names == expected


# ==================== send_message 测试 ====================

class TestSendMessage:

    def test_json_format(self, capture):
        with capture:
            send_message("test_event", foo="bar", num=42)
        m = capture.get_messages()
        assert len(m) == 1 and m[0]["type"] == "test_event"
        assert m[0]["foo"] == "bar" and m[0]["num"] == 42

    def test_chinese_utf8(self, capture):
        with capture:
            send_message("chat", text="你好世界")
        m = capture.get_messages()
        assert m[0]["text"] == "你好世界"

    def test_multiple(self, capture):
        with capture:
            send_message("a", val=1)
            send_message("b", val=2)
            send_message("c", val=3)
        m = capture.get_messages()
        assert len(m) == 3


# ==================== Stdin 指令测试 ====================

class TestStdinHandler:

    async def test_config_command(self):
        from python_bridge.launcher import _handle_command
        _handle_command({"type": "config", "config": {"wake_word": "小智"}}, None, None)

    async def test_shutdown_command(self):
        from python_bridge.launcher import _handle_command
        with patch("sys.exit") as me:
            _handle_command({"type": "shutdown"}, None, None)
            me.assert_called_with(0)

    async def test_text_input(self):
        from python_bridge.launcher import _handle_command
        app = MagicMock()
        app.loop = asyncio.new_event_loop()
        app.handle_text_input = AsyncMock()
        with patch("asyncio.run_coroutine_threadsafe") as mr:
            _handle_command({"type": "text_input", "text": "你好"}, None, app)
            mr.assert_called_once()

    async def test_unknown_command(self):
        from python_bridge.launcher import _handle_command
        _handle_command({"type": "weird_cmd"}, None, None)


# ==================== 集成测试 ====================

class TestIntegration:

    async def test_full_flow(self, bridge, event_bus, capture):
        async with capture:
            await bridge.subscribe(event_bus)
            await event_bus.publish("device_state_changed",
                {"state": "listening", "previous": "idle"})
            await event_bus.publish("stt_result",
                {"text": "播放音乐", "is_final": True})
            await event_bus.publish("device_state_changed",
                {"state": "speaking", "previous": "listening"})
            await event_bus.publish("tts_chunk", {"text": "好的，正在播放"})
            await event_bus.publish("tts_chunk", {"text": "音乐"})
            await event_bus.publish("tts_complete",
                {"full_text": "好的，正在播放音乐"})
            await event_bus.publish("music_state_changed", {
                "title": "晴天", "artist": "周杰伦",
                "playing": True, "progress": 0})
            await event_bus.publish("mcp_tool_call", {
                "name": "mirror_switch_view",
                "arguments": {"view": "music"}})

        m = capture.get_messages()
        types = [x["type"] for x in m]
        for required in ["state_change", "stt", "tts_chunk",
                         "tts_final", "music_update", "view_switch"]:
            assert required in types, f"缺少: {required}"

        music = [x for x in m if x["type"] == "music_update"]
        assert music[-1]["music"]["title"] == "晴天"
