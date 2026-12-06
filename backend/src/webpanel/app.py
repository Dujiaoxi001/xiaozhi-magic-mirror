"""FastAPI 应用工厂：持有 ServiceContainer 引用，桥接音乐 / 对话 / HA。"""
from __future__ import annotations

import asyncio
import logging
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse

logger = logging.getLogger("webpanel")

STATIC_DIR = Path(__file__).parent / "static"


def _lan_ip() -> str:
    """取本机出口局域网 IPv4（不真正发包），供二维码生成手机可访问的地址."""
    import socket

    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("223.5.5.5", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return ""

# 对话消息去重缓存：窗口内相同 role+text 只广播一次
_recent_chat: List[Dict[str, Any]] = []


def _is_dup_chat(role: str, text: str, window: float = 8.0) -> bool:
    now = time.monotonic()
    global _recent_chat
    _recent_chat = [x for x in _recent_chat if now - x["ts"] < window]
    for x in _recent_chat:
        if x["role"] == role and x["text"] == text:
            return True
    _recent_chat.append({"role": role, "text": text, "ts": now})
    return False


# ---------------------------------------------------------------------------
# WebSocket 连接管理器
# ---------------------------------------------------------------------------
class ConnManager:
    def __init__(self) -> None:
        self.active: List[WebSocket] = []

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.active.append(ws)

    def disconnect(self, ws: WebSocket) -> None:
        if ws in self.active:
            self.active.remove(ws)

    async def broadcast(self, message: Dict[str, Any]) -> None:
        dead: List[WebSocket] = []
        for ws in self.active:
            try:
                await ws.send_json(message)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)


def _split_display(display: str) -> tuple[str, str]:
    """'标题 - 歌手' -> (标题, 歌手)；找不到分隔则整体作为标题。"""
    if not display:
        return "", ""
    if " - " in display:
        title, artist = display.split(" - ", 1)
        return title.strip(), artist.strip()
    return display.strip(), ""


def build_app(container: Any, cfg: Dict[str, Any]) -> FastAPI:
    from src.core.event_bus import Events

    app = FastAPI(title="Mirror WebPanel", docs_url=None, redoc_url=None)
    app.state.cfg = cfg
    mgr = ConnManager()

    # ----- 鉴权 -----
    def _check_code(request: Request, code: Optional[str] = None) -> None:
        if not cfg["access_code"]:
            return
        sent = (code or request.headers.get("X-Access-Code", "")).strip()
        if sent != cfg["access_code"]:
            raise HTTPException(status_code=401, detail="访问码错误")

    # ----- 音乐辅助 -----
    def _player():
        return getattr(container, "music_player", None)

    def _bt():
        return getattr(container, "bluetooth_service", None)

    async def _music_status() -> Dict[str, Any]:
        player = _player()
        if player is None:
            return {"state": "unavailable", "song": "", "position": 0, "duration": 0}
        eng = player._engine
        try:
            position = await eng.get_position()
            progress = await eng.get_progress()
        except Exception:
            position, progress = 0, 0
        if eng.is_playing:
            state = "playing"
        elif eng.paused:
            state = "paused"
        else:
            state = "idle"
        return {
            "state": state,
            "song": eng.current_song or "",
            "song_id": getattr(eng, "song_id", "") or "",
            "position": int(position or 0),
            "duration": int(eng.total_duration or 0),
            "progress": progress,
            "is_playing": player.is_playing,
            "paused": player.paused,
        }

    # ----- 系统音量：跟随 Pulse/PipeWire 默认输出设备（蓝牙/板载自动切换） -----
    # amixer card3 PCM 仅作最后兜底；蓝牙音箱等外接 sink 走 wpctl/pactl 默认 sink。
    _VOLUME_CARD = "3"
    _VOLUME_CONTROL = "PCM"

    def _volume_tool_available(cmd: str) -> bool:
        import shutil

        return shutil.which(cmd) is not None

    def _read_volume() -> Optional[int]:
        # 1) wpctl 默认音频 sink（PipeWire/WirePlumber 首选）
        if _volume_tool_available("wpctl"):
            try:
                r = subprocess.run(
                    ["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"],
                    capture_output=True, text=True, timeout=2,
                )
                if r.returncode == 0:
                    m = re.search(r"Volume:\s*([0-9.]+)", r.stdout)
                    if m:
                        return int(round(float(m.group(1)) * 100))
            except Exception as e:
                logger.warning("wpctl 读取音量失败: %s", e)

        # 2) pactl 默认 sink：先取默认 sink 名，再解析其音量段
        if _volume_tool_available("pactl"):
            try:
                d = subprocess.run(
                    ["pactl", "get-default-sink"],
                    capture_output=True, text=True, timeout=2,
                )
                sink = d.stdout.strip() if d.returncode == 0 else ""
                if sink:
                    l = subprocess.run(
                        ["pactl", "list", "sinks"],
                        capture_output=True, text=True, timeout=2,
                    )
                    if l.returncode == 0:
                        block = l.stdout.split("Name: " + sink)
                        if len(block) > 1:
                            m = re.search(r"Volume:.*?(\d+)%", block[1])
                            if m:
                                return int(m.group(1))
            except Exception as e:
                logger.warning("pactl 读取音量失败: %s", e)

        # 3) 兜底 amixer card3 PCM
        try:
            r = subprocess.run(
                ["amixer", "-c", _VOLUME_CARD, "sget", _VOLUME_CONTROL],
                capture_output=True, text=True, timeout=2,
            )
            if r.returncode == 0:
                m = re.search(r"\[(\d+)%\]", r.stdout)
                return int(m.group(1)) if m else None
        except Exception as e:
            logger.warning("amixer 读取音量失败: %s", e)
        return None

    def _write_volume(pct: int) -> bool:
        pct = max(0, min(100, int(pct)))

        # 1) wpctl 默认音频 sink
        if _volume_tool_available("wpctl"):
            try:
                r = subprocess.run(
                    ["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", f"{pct / 100:.2f}"],
                    capture_output=True, text=True, timeout=2,
                )
                if r.returncode == 0:
                    return True
            except Exception as e:
                logger.warning("wpctl 设置音量失败: %s", e)

        # 2) pactl 默认 sink
        if _volume_tool_available("pactl"):
            try:
                r = subprocess.run(
                    ["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{pct}%"],
                    capture_output=True, text=True, timeout=2,
                )
                if r.returncode == 0:
                    return True
            except Exception as e:
                logger.warning("pactl 设置音量失败: %s", e)

        # 3) 兜底 amixer card3 PCM
        try:
            r = subprocess.run(
                ["amixer", "-c", _VOLUME_CARD, "sset", _VOLUME_CONTROL, f"{pct}%"],
                capture_output=True, text=True, timeout=2,
            )
            return r.returncode == 0
        except Exception as e:
            logger.warning("amixer 设置音量失败: %s", e)
            return False

    # ----- 事件总线 -> WebSocket 广播 -----
    async def _on_incoming_json(message: Any) -> None:
        if not isinstance(message, dict):
            return
        msg_type = message.get("type")
        text = message.get("text")
        if not text:
            return
        if msg_type == "tts":
            if not _is_dup_chat("assistant", str(text)):
                await mgr.broadcast({"type": "chat", "role": "assistant", "text": str(text)})
        elif msg_type == "stt":
            if not _is_dup_chat("user", str(text)):
                await mgr.broadcast({"type": "chat", "role": "user", "text": str(text)})

    async def _on_music_state(data: Any) -> None:
        status = await _music_status()
        await mgr.broadcast({"type": "music_state", "data": status})

    try:
        container.event_bus.on(Events.INCOMING_JSON, _on_incoming_json)
        container.event_bus.on(Events.MUSIC_STATE_CHANGED, _on_music_state)
    except Exception as e:
        logger.warning("event bus subscribe failed: %s", e)

    # ----- 静态页面 -----
    @app.get("/")
    async def index():
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/health")
    async def health(request: Request):
        _check_code(request)
        return {"ok": True, "port": cfg["port"], "ha_configured": bool(cfg["ha_base_url"] and cfg["ha_token"]), "ha_external_url": cfg.get("ha_external_url", "")}

    # ===================== 音乐 =====================
    @app.get("/api/music/search")
    async def music_search(request: Request, q: str = Query("", description="歌曲关键词")):
        _check_code(request)
        player = _player()
        if player is None:
            raise HTTPException(503, "音乐播放器未就绪")
        query = (q or "").strip()
        if not query:
            return {"results": []}

        results: List[Dict[str, Any]] = []
        # 在线候选（酷我 + 酷狗聚合）
        try:
            from src.mcp.tools.music.online_search import search_all

            hits = await search_all(query, player.config)

            # 前置预检：剔除明确付费/无音源曲；风控/超时/预检异常归为不确定，保留不误杀
            downloader = getattr(player, "_downloader", None)
            if downloader is not None and hits:
                sem = asyncio.Semaphore(4)

                async def _probe(h: Any) -> tuple[Any, bool]:
                    async with sem:
                        try:
                            ok, _ = await downloader.probe_hit(h)
                        except Exception:
                            ok = True
                    return h, ok

                checked = await asyncio.gather(*[_probe(h) for h in hits[:10]])
                hits = [h for h, ok in checked if ok]

            for h in hits[:10]:
                title, artist = _split_display(h.display_name)
                results.append(
                    {
                        "id": h.song_id,
                        "source": "online",
                        "channel": getattr(h, "source", "kw") or "kw",
                        "raw_id": getattr(h, "raw_id", "") or h.song_id,
                        "album_id": getattr(h, "album_id", "") or "",
                        "audio_id": getattr(h, "audio_id", "") or "",
                        "title": title,
                        "artist": artist,
                        "display_name": h.display_name,
                        "duration": h.duration,
                        "api_url": h.api_url,
                        "album": getattr(h, "album", "") or "",
                        "cover": getattr(h, "cover", "") or "",
                    }
                )
        except Exception as e:
            logger.warning("online search failed: %s", e)

        # 本地候选
        try:
            loc = await player.search_local_music(query)
            for r in loc.get("results", [])[:10]:
                results.append(
                    {
                        "id": r.get("file_id"),
                        "source": "local",
                        "title": r.get("song_info", ""),
                        "artist": "",
                        "display_name": r.get("song_info", ""),
                        "duration": r.get("duration", ""),
                        "file_id": r.get("file_id"),
                    }
                )
        except Exception as e:
            logger.warning("local search failed: %s", e)

        return {"results": results}

    @app.post("/api/music/play")
    async def music_play(request: Request):
        _check_code(request)
        player = _player()
        if player is None:
            raise HTTPException(503, "音乐播放器未就绪")
        body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}

        if body.get("source") == "online":
            res = await player.play_online_by_hit(body)
            # 选中首不可用（付费/无音源/解析失败）时，按标题自动兜底搜索
            if res.get("status") != "success":
                fallback = body.get("title") or body.get("display_name") or ""
                if fallback:
                    res = await player.play_online_then_local(fallback)
        elif body.get("source") == "local" or body.get("file_id"):
            res = await player.play_local_song_by_id(body.get("file_id"))
        elif body.get("name"):
            res = await player.play_online_then_local(body["name"])
        else:
            raise HTTPException(400, "缺少播放参数（source/id/file_id/name）")
        return res

    @app.post("/api/music/next")
    async def music_next(request: Request):
        _check_code(request)
        player = _player()
        if player is None:
            raise HTTPException(503, "音乐播放器未就绪")
        return await player.play_next()

    @app.post("/api/music/prev")
    async def music_prev(request: Request):
        _check_code(request)
        player = _player()
        if player is None:
            raise HTTPException(503, "音乐播放器未就绪")
        return await player.play_prev()

    @app.post("/api/music/pause")
    async def music_pause(request: Request):
        _check_code(request)
        player = _player()
        if player is None:
            raise HTTPException(503, "音乐播放器未就绪")
        return await player.pause(source="manual")

    @app.post("/api/music/resume")
    async def music_resume(request: Request):
        _check_code(request)
        player = _player()
        if player is None:
            raise HTTPException(503, "音乐播放器未就绪")
        return await player.resume()

    @app.post("/api/music/stop")
    async def music_stop(request: Request):
        _check_code(request)
        player = _player()
        if player is None:
            raise HTTPException(503, "音乐播放器未就绪")
        return await player.stop()

    @app.post("/api/music/seek")
    async def music_seek(request: Request):
        _check_code(request)
        player = _player()
        if player is None:
            raise HTTPException(503, "音乐播放器未就绪")
        body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
        kwargs: Dict[str, Any] = {}
        if body.get("position") is not None:
            kwargs["position"] = body["position"]
        elif body.get("percent") is not None:
            kwargs["percent"] = body["percent"]
        else:
            raise HTTPException(400, "缺少 position 或 percent")
        return await player.seek(**kwargs)

    @app.get("/api/music/status")
    async def music_status(request: Request):
        _check_code(request)
        return await _music_status()

    # ===================== 音乐登录凭证（扫码回填） =====================
    @app.get("/api/music/auth/status")
    async def music_auth_status(request: Request):
        _check_code(request)
        from src.utils.config_manager import get_config
        cm = get_config()
        out: Dict[str, Any] = {}
        for src in ("kw", "kg"):
            ck = str(cm.get_config(f"MUSIC.CREDENTIALS.{src}.cookie", "") or "")
            out[src] = {"has_cookie": bool(ck), "cookie_len": len(ck)}
        return {"channels": out}

    @app.post("/api/music/auth/save")
    async def music_auth_save(request: Request):
        _check_code(request)
        player = _player()
        body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
        src = str(body.get("source") or "").strip()
        if src not in ("kw", "kg"):
            raise HTTPException(400, "source 仅支持 kw / kg")
        cookie = str(body.get("cookie") or "").strip()
        from src.utils.config_manager import get_config
        cm = get_config()
        cm.update_config(f"MUSIC.CREDENTIALS.{src}.cookie", cookie)
        if player is not None and hasattr(player, "reload_config"):
            player.reload_config()
        logger.info(f"音乐凭证已保存: source={src} len={len(cookie)}")
        return {"status": "ok", "source": src, "has_cookie": bool(cookie)}

    @app.get("/api/music/auth/qrcode")
    async def music_auth_qrcode(request: Request, src: str = Query("kg")):
        _check_code(request)
        if src not in ("kw", "kg"):
            raise HTTPException(400, "source 仅支持 kw / kg")
        host = (
            request.headers.get("x-public-host")
            or request.headers.get("x-forwarded-host")
            or request.headers.get("host", "")
        )
        # 本机回环地址手机不可达；回退为本机局域网 IP，保证扫码后同网段可打开回填页
        if not host or "127.0.0.1" in host or "localhost" in host:
            lan = _lan_ip()
            host = f"{lan}:{cfg['port']}" if lan else f"127.0.0.1:{cfg['port']}"
        scheme = "https" if request.url.scheme == "https" else "http"
        page_url = f"{scheme}://{host}/music-auth?src={src}"
        import io, base64
        import qrcode
        img = qrcode.make(page_url)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        data_url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
        return {"source": src, "url": page_url, "qrcode": data_url}

    @app.get("/music-auth")
    async def music_auth_page():
        return FileResponse(STATIC_DIR / "index.html")

    # ===================== 音量 =====================
    @app.get("/api/volume")
    async def volume_get(request: Request):
        _check_code(request)
        vol = _read_volume()
        if vol is None:
            raise HTTPException(503, "音量控制不可用")
        return {"volume": vol}

    @app.post("/api/volume")
    async def volume_set(request: Request):
        _check_code(request)
        body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
        if body.get("volume") is None:
            raise HTTPException(400, "缺少 volume")
        try:
            pct = int(body["volume"])
        except (TypeError, ValueError):
            raise HTTPException(400, "volume 必须是 0-100 整数")
        pct = max(0, min(100, pct))
        if not _write_volume(pct):
            raise HTTPException(503, "设置音量失败")
        return {"volume": pct}

    # ===================== 对话 =====================
    @app.post("/api/chat")
    async def chat(request: Request):
        _check_code(request)
        body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
        text = (body.get("text") or "").strip()
        if not text:
            raise HTTPException(400, "text 不能为空")
        try:
            await container.event_bus.emit(Events.UI_SEND_TEXT, {"text": text})
        except Exception as e:
            raise HTTPException(500, f"发送失败: {e}")
        return {"status": "ok"}

    # ===================== Home Assistant（阶段 5 占位） =====================
    @app.get("/api/ha/entities")
    async def ha_entities(request: Request):
        _check_code(request)
        if not (cfg["ha_base_url"] and cfg["ha_token"]):
            return {"configured": False, "entities": [], "message": "HA 尚未配置（WEBPANEL.HA_BASE_URL / HA_TOKEN）"}
        # 阶段 5 实现：GET {base}/api/states，分组返回
        from .ha_client import list_entities

        return await list_entities(cfg["ha_base_url"], cfg["ha_token"])

    @app.post("/api/ha/service")
    async def ha_service(request: Request):
        _check_code(request)
        if not (cfg["ha_base_url"] and cfg["ha_token"]):
            return {"configured": False, "message": "HA 尚未配置"}
        body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
        from .ha_client import call_service

        return await call_service(cfg["ha_base_url"], cfg["ha_token"], body)

    # ===================== 天气补充（日出日落/月相/紫外线/生活指数） =====================
    @app.get("/api/weather/extra")
    async def weather_extra(request: Request):
        _check_code(request)
        from .weather_extra import fetch_extra

        return await fetch_extra()

    # ===================== 新闻聚合（科技 / 国际局势 / 民生政策） =====================
    @app.get("/api/news")
    async def news(request: Request):
        _check_code(request)
        from .news_feed import fetch_news

        data = await fetch_news()
        return {"items": data["items"], "updated": data["updated"]}

    # ===================== 蓝牙音频设备 =====================
    @app.get("/api/bluetooth")
    async def bluetooth_status(request: Request):
        _check_code(request)
        svc = _bt()
        if svc is None:
            return {"state": "unavailable", "message": "蓝牙服务未初始化", "devices": []}
        return await svc.status()

    # ===================== 待办 / 生日纪念日备忘 =====================
    @app.get("/api/board")
    async def board_get(request: Request):
        _check_code(request)
        from . import board
        return board.get_board()

    @app.post("/api/board/todo")
    async def board_add_todo(request: Request):
        _check_code(request)
        body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
        from . import board
        try:
            return board.add_todo(body.get("text", ""))
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.post("/api/board/todo/{tid}/toggle")
    async def board_toggle_todo(request: Request, tid: str):
        _check_code(request)
        from . import board
        try:
            return board.toggle_todo(tid)
        except KeyError:
            raise HTTPException(404, "待办不存在")

    @app.delete("/api/board/todo/{tid}")
    async def board_remove_todo(request: Request, tid: str):
        _check_code(request)
        from . import board
        board.remove_todo(tid)
        return {"status": "ok"}

    @app.post("/api/board/anniv")
    async def board_add_anniv(request: Request):
        _check_code(request)
        body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
        from . import board
        try:
            return board.add_anniv(body.get("name", ""), body.get("date", ""), body.get("kind", "birthday"))
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.delete("/api/board/anniv/{aid}")
    async def board_remove_anniv(request: Request, aid: str):
        _check_code(request)
        from . import board
        board.remove_anniv(aid)
        return {"status": "ok"}

    # ===================== WebSocket =====================
    @app.websocket("/ws")
    async def ws(websocket: WebSocket, code: Optional[str] = Query(None)):
        if cfg["access_code"] and (code or "") != cfg["access_code"]:
            await websocket.close(code=4401)
            return
        await mgr.connect(websocket)
        try:
            # 连上即推一次当前音乐状态
            await websocket.send_json({"type": "music_state", "data": await _music_status()})
            while True:
                # 保持连接；客户端消息目前仅用于心跳
                await websocket.receive_text()
        except WebSocketDisconnect:
            mgr.disconnect(websocket)
        except Exception:
            mgr.disconnect(websocket)

    return app
