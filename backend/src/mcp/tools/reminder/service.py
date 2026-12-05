"""计时/闹钟/提醒事项后台服务.

维护三类事件（倒计时 timer / 定点闹钟 alarm / 提醒事项 reminder），
由 asyncio 后台任务每秒推进；事件变化时通过 EventBus 推送全量列表到
前端分类显示，到点时额外发出 REMINDER_DUE 事件驱动前端提示音与高亮。

事件持久化到 userdata/reminders.json（<py-xiaozhi>/userdata，可用 XIAOZHI_DATA_DIR 覆盖）：
重启后自动恢复；未确认的到点事件继续保留，直到用户语音确认/取消，
或超过保留上限（KEEP_MAX_S）才自然过期清除。

闹钟/提醒支持重复：每天(daily)、工作日(workdays)、休息日(restdays)、
自定义星期(weekdays)。重复事件确认后自动排到下一次，而不是删除；
法定节假日与调休上班日读 userdata/holidays.json（可选）。
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from pathlib import Path
from datetime import datetime, time as dtime, timedelta
from typing import Any

from src.logging import get_logger
from src.utils.resource_finder import get_user_data_dir

logger = get_logger()

# 事件名（同时登记到 Events 常量，避免 EventBus unknown warning）
EV_REMINDER_UPDATE = "reminder_update"
EV_REMINDER_DUE = "reminder_due"
# 主动播报：借 UI_SEND_TEXT 让小智 TTS 说出提醒内容
EV_SPEAK_REQUEST = "reminder_speak"
# 铃声起播延迟：先让小智把提醒内容播报完，再占用音频通道放歌
RING_DELAY_SEC = 0.5
# 设备状态变化：用于检测 TTS 播报结束（SPEAKING -> IDLE）
EV_DEVICE_STATE = "device_state_changed"


def _fmt_ts(ts: float) -> str:
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(ts)


# 三类事件在屏幕上的类别名
TYPE_LABEL = {"timer": "倒计时", "alarm": "闹钟", "reminder": "提醒事项"}

# ---------- 持久化 ----------
# 事件写盘位置：与 config/logs 同级，便于查看或手动清理
# 数据目录跟随 XIAOZHI_DATA_DIR（默认 <py-xiaozhi>/userdata），
# 这样整个项目只复制 MagicMirror + py-xiaozhi 两个文件夹就能带走提醒事件。
_DATA_DIR = get_user_data_dir()
STATE_FILE = _DATA_DIR / "reminders.json"
PERSIST_ENABLED = True
# 重启恢复时，到点未超过该时长的事件重新响铃并播报
# （避免半夜重启时，把白天早已过点的事件重新响起来）
RESUME_RING_MAX_S = 30 * 60
# 未确认事件最多保留时长，超过视为自然过期自动清除
KEEP_MAX_S = 24 * 3600



def _fmt_when(ts: float) -> str:
    """把时间戳格式化为「今天/明天/后天 HH:MM」，供闹钟/提醒事项显示目标时刻."""
    try:
        dt = datetime.fromtimestamp(ts)
        delta = (dt.date() - datetime.now().date()).days
        day_txt = {0: "今天", 1: "明天", 2: "后天"}.get(
            delta, dt.strftime("%m-%d")
        )
        return f"{day_txt} {dt.strftime('%H:%M')}"
    except Exception:
        return _fmt_ts(ts)


# ---------- 重复规则 ----------
REPEAT_KINDS = ("none", "daily", "workdays", "restdays", "weekdays")
WEEKDAY_NAMES = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

# 法定节假日表（可编辑）：不存在则只按周一~周五判断
HOLIDAY_FILE = _DATA_DIR / "holidays.json"
_holiday_cache: dict[str, Any] = {"mtime": None, "holidays": set(), "workdays": set()}


def _load_holiday_sets() -> tuple[set[str], set[str]]:
    """读取 holidays.json，返回 (法定放假日, 调休上班日) 的 ISO 日期集合。

    文件格式（可只写需要的年份，也可用顶层扁平数组临时补几天）：
        {"2027": {"holidays": ["2027-01-01"], "workdays": ["2027-02-20"]}}
    文件不存在时返回空集合，等同于「周六周日休息」。
    """
    if not HOLIDAY_FILE.exists():
        return set(), set()
    try:
        mtime = HOLIDAY_FILE.stat().st_mtime
        if _holiday_cache["mtime"] == mtime:
            return _holiday_cache["holidays"], _holiday_cache["workdays"]
        raw = json.loads(HOLIDAY_FILE.read_text(encoding="utf-8"))
        holidays: set[str] = set()
        workdays: set[str] = set()

        def _take(node) -> None:
            if not isinstance(node, dict):
                return
            for key, bucket in (("holidays", holidays), ("workdays", workdays)):
                for d in node.get(key) or []:
                    val = str(d).strip()
                    if len(val) == 10:
                        bucket.add(val)

        if isinstance(raw, dict):
            _take(raw)
            for node in raw.values():
                if isinstance(node, dict):
                    _take(node)
        _holiday_cache.update(mtime=mtime, holidays=holidays, workdays=workdays)
        logger.info(
            f"已加载节假日表：放假 {len(holidays)} 天，调休上班 {len(workdays)} 天"
        )
        return holidays, workdays
    except Exception as e:
        logger.warning(f"读取节假日表失败（按周一至周五处理）: {e}")
        return set(), set()


def _is_rest_day(day) -> bool:
    """是否休息日：调休上班日 优先于 法定放假日 优先于 周六周日。"""
    holidays, workdays = _load_holiday_sets()
    iso = day.isoformat()
    if iso in workdays:
        return False
    if iso in holidays:
        return True
    return day.weekday() >= 5


def _normalize_repeat(repeat: Any, weekdays: list[int]) -> str:
    rep = str(repeat or "").strip().lower()
    if rep in ("", "none", "once", "off", "不重复", "一次"):
        return "weekdays" if weekdays else "none"
    if rep in ("daily", "everyday", "every_day", "每天", "每日", "天天"):
        return "daily"
    if rep in ("workdays", "workday", "工作日", "每个工作日", "上班日"):
        return "workdays"
    if rep in (
        "restdays", "restday", "weekend", "weekends", "holiday", "holidays",
        "休息日", "周末", "节假日", "放假",
    ):
        return "restdays"
    if rep in ("weekdays", "custom", "weekly", "自定义", "每周"):
        return "weekdays"
    return "weekdays" if weekdays else "none"


def _normalize_weekdays(raw: Any) -> list[int]:
    """统一成 0=周一 … 6=周日；接受 1-7、0-6、"1,3,5"、["一","三"] 等写法。"""
    if not raw:
        return []
    aliases = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
    if isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        txt = str(raw)
        for sep in ("，", "、", "/", "|", " ", "；", ";"):
            txt = txt.replace(sep, ",")
        items = [p for p in txt.split(",") if str(p).strip()] or [raw]
    out: set[int] = set()
    nums: list[int] = []
    for item in items:
        if isinstance(item, str):
            key = item.strip()
            if not key:
                continue
            if key in aliases:
                out.add(aliases[key])
                continue
            if key.startswith("周") and key[1:] in aliases:
                out.add(aliases[key[1:]])
                continue
            try:
                item = int(key)
            except ValueError:
                continue
        try:
            nums.append(int(item))
        except (TypeError, ValueError):
            continue
    # 数字统一：全部 >=1 时按 1=周一 … 7=周日 解释，否则按 0=周一 … 6=周日
    if nums and all(x >= 1 for x in nums):
        out.update(6 if x == 7 else x - 1 for x in nums)
    else:
        out.update(x for x in nums if 0 <= x <= 6)
    return sorted(out)


def _match_day(day, repeat: str, weekdays: list[int]) -> bool:
    if repeat == "daily":
        return True
    if repeat == "workdays":
        return not _is_rest_day(day)
    if repeat == "restdays":
        return _is_rest_day(day)
    if repeat == "weekdays":
        return day.weekday() in weekdays
    return True


def _next_due(
    now: float, hour: int, minute: int, repeat: str, weekdays: list[int]
) -> float:
    """从 now 之后找回下一次满足重复规则的触发时间戳；一年内找不到返回 0。"""
    base = datetime.fromtimestamp(now)
    for i in range(0, 400):
        day = (base + timedelta(days=i)).date()
        if not _match_day(day, repeat, weekdays):
            continue
        cand = datetime.combine(day, dtime(hour=hour, minute=minute))
        if cand.timestamp() <= now:
            continue
        return cand.timestamp()
    return 0.0


def _repeat_text(it: dict) -> str:
    rep = it.get("repeat") or "none"
    if rep == "daily":
        return "每天"
    if rep == "workdays":
        return "工作日"
    if rep == "restdays":
        return "休息日"
    if rep == "weekdays":
        wd = it.get("weekdays") or []
        if not wd:
            return "每周"
        if len(wd) == 7:
            return "每天"
        return "每周" + "、".join(WEEKDAY_NAMES[i] for i in wd if 0 <= i <= 6)
    return ""


def _fmt_target(it: dict) -> str:
    """重复事件显示「每天 07:00」，一次性事件显示「明天 07:00」。"""
    rep = it.get("repeat") or "none"
    if rep != "none":
        try:
            return (
                f"{_repeat_text(it)} "
                f"{int(it.get('hour', 0)):02d}:{int(it.get('minute', 0)):02d}"
            )
        except (TypeError, ValueError):
            return _repeat_text(it)
    return _fmt_when(it["due_ts"])


class ReminderService:
    """单例式计时服务，由容器持有，MCP 工具闭包注入。"""

    def __init__(self, event_bus) -> None:
        self._eb = event_bus
        self._items: dict[str, dict[str, Any]] = {}
        self._task: asyncio.Task | None = None
        self._last_push_day = ""
        # 到点后正在 TTS 播报、等待播报结束的事件 id 集合
        self._speaking_ids: set[str] = set()
        # 本轮真正在响的事件 id：语音「停止提醒」只结束这一批，
        # 不碰用户设置好、尚未到点的闹钟/提醒
        self._ringing_ids: set[str] = set()
        self._state_subscribed = False
        # 可选音频插件：到点后经已绑定声卡播放本地提醒音
        self._audio_plugin = None
        # 可选音乐播放器：闹钟指定铃声时用它播本地单曲
        self._music_player = None
        # 当前是否正在用本地单曲当铃声
        self._ring_song_active = False
        self._ring_token = 0

    def set_audio_plugin(self, plugin) -> None:
        """注入音频插件，用于到点播放本地提醒音。"""
        self._audio_plugin = plugin

    def set_music_player(self, player) -> None:
        """注入音乐播放器，闹钟可指定本地歌曲当铃声。"""
        self._music_player = player

    def stop_sound(self) -> bool:
        """停止当前正在播放的提醒音/铃声，供 MCP 工具直接调用。"""
        stopped = False
        # 作废尚未起播/正在响的铃声任务
        self._ring_token += 1
        # 若正在用本地单曲当铃声，先停音乐
        if self._ring_song_active:
            self._ring_song_active = False
            mp = self._music_player
            if mp is not None:
                try:
                    asyncio.create_task(mp.stop())
                    stopped = True
                except Exception as e:
                    logger.debug(f"停止铃声音乐失败: {e}")
        if self._audio_plugin is None:
            return stopped
        try:
            return bool(self._audio_plugin.stop_reminder_sound()) or stopped
        except Exception:
            return stopped

    def _ringing_targets(self) -> list[str]:
        """本次「停止提醒」应当结束的事件 id。

        只结束当前这一轮真正在响的事件；如果响铃记录已丢失（例如刚重启、
        事件只保留在屏幕上），退化为「最近到点的那一批」。
        未到点（pending）的事件以及更早到点的事件一律不动。
        """
        due = [rid for rid, it in self._items.items() if it["state"] == "due"]
        if not due:
            return []
        ringing = [rid for rid in due if rid in self._ringing_ids]
        if ringing:
            return ringing
        latest = max(self._items[rid]["due_ts"] for rid in due)
        # 只在「刚刚到点」的宽限期内退化，避免把很久以前到点、
        # 只挂在屏幕上的旧事件也一起结束
        if time.time() - latest > 600:
            return []
        return [rid for rid in due if self._items[rid]["due_ts"] >= latest - 1.0]

    def _end_ringing(self) -> dict:
        """同步结束正在响的那一批事件；重复事件排到下一次而不是删除。"""
        ids = self._ringing_targets()
        ended = 0
        rescheduled = 0
        now = time.time()
        for rid in ids:
            it = self._items.get(rid)
            if not it:
                continue
            rep = it.get("repeat") or "none"
            if rep != "none":
                nxt = _next_due(
                    now,
                    int(it.get("hour", 0)),
                    int(it.get("minute", 0)),
                    rep,
                    it.get("weekdays") or [],
                )
                if nxt:
                    it["due_ts"] = nxt
                    it["state"] = "pending"
                    rescheduled += 1
                    continue
            self._items.pop(rid, None)
            ended += 1
        self._speaking_ids.clear()
        self._ringing_ids.clear()
        return {"ended": ended, "rescheduled": rescheduled, "ids": ids}

    def stats(self) -> dict:
        """返回 (未到点数量, 仍在到点状态数量)。"""
        pending = sum(1 for it in self._items.values() if it["state"] == "pending")
        due = sum(1 for it in self._items.values() if it["state"] == "due")
        return {"pending": pending, "due": due, "total": len(self._items)}

    async def acknowledge(self) -> dict:
        """用户确认/语音停止：只结束当前正在响的这一批事件。

        重复事件（每天/工作日/休息日/每周）确认后不删除，而是排到下一次；
        一次性事件直接移除。其它未到点的事件完全保留。
        返回 {ended, rescheduled, pending, due_left}。
        """
        self.stop_sound()
        res = self._end_ringing()
        st = self.stats()
        if res["ids"]:
            self._save()
            await self.push_update()
        logger.info(
            f"用户确认提醒：停止循环音频，结束 {res['ended']} 个事件，"
            f"{res['rescheduled']} 个重复事件已排下一次；"
            f"其余未到点事件 {st['pending']} 个保持不变"
        )
        return {
            "ended": res["ended"],
            "rescheduled": res["rescheduled"],
            "pending": st["pending"],
            "due_left": st["due"],
        }

    # ---------- 生命周期 ----------
    async def start(self) -> None:
        if not self._state_subscribed:
            try:
                self._eb.on(EV_DEVICE_STATE, self._on_device_state)
                self._state_subscribed = True
            except Exception as e:
                logger.debug(f"订阅设备状态事件失败: {e}")
        if self._task and not self._task.done():
            return
        # 先从磁盘恢复上次的事件（重启不丢）
        resumed = self._load()
        self._task = asyncio.create_task(self._loop(), name="reminder:tick")
        logger.info("ReminderService 已启动（事件已持久化，到点后音频循环直到用户语音停止）")
        # 无条件推送一次：重启后即使没有任何事件，也要让前端清掉旧显示
        await self.push_update()
        if resumed:
            asyncio.create_task(self._resume_due(resumed), name="reminder:resume")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        self._save()
        logger.info("ReminderService 已停止（事件已保存，下次启动恢复）")

    # ---------- 对外 API ----------
    def add_timer(self, seconds: int, title: str = "", ring_song: str = "") -> dict:
        """倒计时：seconds 秒后触发。"""
        try:
            seconds = int(seconds)
        except (TypeError, ValueError):
            return {"status": "error", "message": "秒数无效"}
        if seconds <= 0:
            return {"status": "error", "message": "秒数必须大于 0"}
        if seconds > 30 * 24 * 3600:
            return {"status": "error", "message": "倒计时不能超过 30 天"}
        now = time.time()
        rid = uuid.uuid4().hex[:8]
        label = (title or "").strip() or "倒计时"
        self._items[rid] = {
            "id": rid,
            "type": "timer",
            "title": label,
            "due_ts": now + seconds,
            "created_ts": now,
            "state": "pending",
            "ring_song": str(ring_song or "").strip(),
        }
        self._save()
        logger.info(f"设置倒计时: {label} {seconds}秒 -> {_fmt_ts(now + seconds)}")
        return {
            "status": "success",
            "message": f"已设置倒计时：{label}，{seconds} 秒后（{_fmt_ts(now + seconds)}）提醒",
        }

    def add_alarm(
        self,
        hour: int,
        minute: int = 0,
        title: str = "",
        day_offset: int = 0,
        repeat: str = "none",
        weekdays: list[int] | None = None,
        ring_song: str = "",
    ) -> dict:
        """定点闹钟：hour:minute。

        day_offset=0 今天/1 明天/2 后天（仅 repeat=none 时有效）。
        repeat: none / daily / workdays / restdays / weekdays
        weekdays: repeat=weekdays 时的星期列表，0=周一 … 6=周日
        """
        try:
            hour = int(hour)
            minute = int(minute)
            day_offset = int(day_offset)
        except (TypeError, ValueError):
            return {"status": "error", "message": "时间参数无效"}
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return {"status": "error", "message": "时间无效（小时 0-23，分钟 0-59）"}
        wd = _normalize_weekdays(weekdays)
        rep = _normalize_repeat(repeat, wd)
        if rep == "weekdays" and not wd:
            return {"status": "error", "message": "请指定星期几（例如周一到周五）"}

        now = time.time()
        rid = uuid.uuid4().hex[:8]
        label = (title or "").strip() or "闹钟"

        if rep != "none":
            due_ts = _next_due(now, hour, minute, rep, wd)
            if not due_ts:
                return {"status": "error", "message": "无法计算下一次触发时间"}
            self._items[rid] = {
                "id": rid,
                "type": "alarm",
                "title": label,
                "due_ts": due_ts,
                "created_ts": now,
                "state": "pending",
                "repeat": rep,
                "weekdays": wd,
                "hour": hour,
                "minute": minute,
                "ring_song": str(ring_song or "").strip(),
            }
            self._save()
            rep_txt = _repeat_text({"repeat": rep, "weekdays": wd})
            logger.info(
                f"设置重复闹钟: {label} {rep_txt} {hour:02d}:{minute:02d} "
                f"首次 {_fmt_ts(due_ts)}"
            )
            return {
                "status": "success",
                "message": (
                    f"已设置闹钟：{label}，{rep_txt} {hour:02d}:{minute:02d}"
                    f"（下次 {_fmt_when(due_ts)}）"
                ),
            }

        if day_offset < 0 or day_offset > 30:
            return {"status": "error", "message": "日期偏移无效"}
        now_dt = datetime.now()
        target = (now_dt + timedelta(days=day_offset)).replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        if target.timestamp() <= now:
            target += timedelta(days=1)
            day_offset += 1

        day_txt = {0: "今天", 1: "明天", 2: "后天"}.get(day_offset, f"{day_offset}天后")
        self._items[rid] = {
            "id": rid,
            "type": "alarm",
            "title": label,
            "due_ts": target.timestamp(),
            "created_ts": now,
            "state": "pending",
            "repeat": "none",
            "ring_song": str(ring_song or "").strip(),
        }
        self._save()
        logger.info(
            f"设置闹钟: {label} {day_txt} {hour:02d}:{minute:02d} "
            f"-> {_fmt_ts(target.timestamp())}"
        )
        return {
            "status": "success",
            "message": (
                f"已设置闹钟：{label}，{day_txt} {hour:02d}:{minute:02d}"
                f"（{_fmt_ts(target.timestamp())}）提醒"
            ),
        }

    def add_reminder(
        self,
        content: str,
        hour: int = -1,
        minute: int = 0,
        day_offset: int = 0,
        seconds: int = 0,
        repeat: str = "none",
        weekdays: list[int] | None = None,
        ring_song: str = "",
    ) -> dict:
        """提醒事项：带具体事项内容，按定点时刻或相对时长触发。

        与倒计时/闹钟的区别：显示以事项内容为主、右侧给出目标时刻，
        不显示递减的倒计时数字。
        """
        content = (content or "").strip()
        if not content:
            return {"status": "error", "message": "请说明要提醒的事项内容"}
        try:
            hour = int(hour)
            minute = int(minute)
            day_offset = int(day_offset)
            seconds = int(seconds)
        except (TypeError, ValueError):
            return {"status": "error", "message": "时间参数无效"}

        now = time.time()
        wd = _normalize_weekdays(weekdays)
        rep = _normalize_repeat(repeat, wd)
        if rep == "weekdays" and not wd:
            return {"status": "error", "message": "请指定星期几（例如周一到周五）"}
        if rep != "none" and hour < 0:
            return {"status": "error", "message": "重复提醒需要指定具体时刻（几点几分）"}
        if hour >= 0:
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                return {"status": "error", "message": "时间无效（小时 0-23，分钟 0-59）"}
            if day_offset < 0 or day_offset > 30:
                return {"status": "error", "message": "日期偏移无效"}
            if rep != "none":
                due_ts = _next_due(now, hour, minute, rep, wd)
                if not due_ts:
                    return {"status": "error", "message": "无法计算下一次触发时间"}
            else:
                target = (datetime.now() + timedelta(days=day_offset)).replace(
                    hour=hour, minute=minute, second=0, microsecond=0
                )
                if target.timestamp() <= now:
                    target += timedelta(days=1)
                due_ts = target.timestamp()
        elif seconds > 0:
            if seconds > 30 * 24 * 3600:
                return {"status": "error", "message": "提醒时间不能超过 30 天"}
            due_ts = now + seconds
        else:
            return {
                "status": "error",
                "message": "请提供提醒时间（几点，或多少秒后）",
            }

        rid = uuid.uuid4().hex[:8]
        item = {
            "id": rid,
            "type": "reminder",
            "title": content,
            "due_ts": due_ts,
            "created_ts": now,
            "state": "pending",
            "repeat": rep,
            "ring_song": str(ring_song or "").strip(),
        }
        if rep != "none":
            item["weekdays"] = wd
            item["hour"] = hour
            item["minute"] = minute
        self._items[rid] = item
        self._save()
        when_txt = _fmt_target(item)
        logger.info(f"设置提醒事项: {content} -> {when_txt}")
        return {
            "status": "success",
            "message": f"已添加提醒事项：{content}，{when_txt}提醒",
        }

    def _maybe_stop_sound(self) -> None:
        """仅当已无到点事件时才停循环音频，避免其它仍在响的提醒变哑。"""
        if not any(it["state"] == "due" for it in self._items.values()):
            self.stop_sound()

    def cancel(self, identifier: str = "") -> dict:
        """按 id 取消；identifier 为空时取消全部。"""
        identifier = (identifier or "").strip()
        if not identifier:
            # 语音说「停止提醒」时很容易走到这里：只结束正在响的事件，
            # 绝不批量删除用户已经设好的闹钟/提醒。
            self.stop_sound()
            res = self._end_ringing()
            st = self.stats()
            if res["ids"]:
                self._save()
                return {
                    "status": "success",
                    "message": (
                        f"已停止正在响的提醒（结束 {res['ended']} 个，"
                        f"{res['rescheduled']} 个重复事件已排下一次）；"
                        f"其余 {st['pending']} 个事件保持不变"
                    ),
                }
            return {
                "status": "error",
                "message": "当前没有正在响的提醒。要删除某个闹钟或提醒，请说明名称或编号",
            }
        if identifier in self._items:
            item = self._items.pop(identifier)
            self._save()
            self._maybe_stop_sound()
            return {"status": "success", "message": f"已取消：{item['title']}"}
        # 按标题模糊匹配
        hits = [k for k, v in self._items.items() if identifier in v["title"]]
        if hits:
            for k in hits:
                self._items.pop(k, None)
            self._save()
            self._maybe_stop_sound()
            return {"status": "success", "message": f"已取消 {len(hits)} 个匹配「{identifier}」的计时事件"}
        return {"status": "error", "message": f"未找到计时事件：{identifier}"}

    def cancel_all(self) -> dict:
        """显式清空所有事件（仅在用户明确说「取消全部提醒」时调用）。"""
        n = len(self._items)
        self._items.clear()
        self._ringing_ids.clear()
        self._save()
        self.stop_sound()
        return {"status": "success", "message": f"已清除全部 {n} 个计时事件"}

    def list_items(self) -> dict:
        if not self._items:
            return {"status": "success", "message": "当前没有提醒事件", "count": 0}
        groups: dict[str, list[dict]] = {}
        for it in self._sorted():
            groups.setdefault(it.get("type", "timer"), []).append(it)
        lines = []
        for typ in ("timer", "alarm", "reminder"):
            bucket = groups.get(typ) or []
            if not bucket:
                continue
            lines.append(f"【{TYPE_LABEL.get(typ, '提醒')}】")
            for it in bucket:
                left = max(0, int(it["due_ts"] - time.time()))
                if it["state"] == "due":
                    lines.append(f"  [{it['id']}] {it['title']} —— 已到点")
                elif typ == "timer":
                    lines.append(f"  [{it['id']}] {it['title']} —— 还剩 {_fmt_left(left)}")
                else:
                    lines.append(
                        f"  [{it['id']}] {it['title']} —— {_fmt_target(it)}"
                        f"（还有 {_fmt_left(left)}）"
                    )
        return {
            "status": "success",
            "message": "当前提醒事件：\n" + "\n".join(lines),
            "count": len(self._items),
        }

    # ---------- 内部 ----------
    def _sorted(self) -> list[dict]:
        return sorted(self._items.values(), key=lambda x: x["due_ts"])

    def snapshot(self) -> dict:
        """推送给前端的完整快照。"""
        now = time.time()
        items = []
        for it in self._sorted():
            items.append({
                "id": it["id"],
                "type": it["type"],
                "type_label": TYPE_LABEL.get(it["type"], "提醒"),
                "title": it["title"],
                "target_text": _fmt_target(it),
                "repeat": it.get("repeat") or "none",
                "repeat_text": _repeat_text(it),
                "due_ts": round(it["due_ts"], 3),
                "created_ts": round(it["created_ts"], 3),
                "state": it["state"],
                "remaining": max(0, int(it["due_ts"] - now)),
            })
        return {"items": items, "count": len(items), "server_ts": round(now, 3)}

    async def _on_device_state(self, data) -> None:
        """提醒事件不再随 TTS 播报结束而移除。

        到点后音频会一直循环、屏幕事件一直保留，只有用户语音停止/取消
        时才由 acknowledge()/cancel() 一并结束。这里保留订阅但不自动移除。
        """
        return

    async def _request_speak(self, item: dict) -> None:
        """请求小智 TTS 播报提醒内容。"""
        title = item.get("title") or "提醒"
        typ = item.get("type", "timer")
        if typ == "alarm":
            text = f"闹钟时间到，{title}。"
        elif typ == "reminder":
            text = f"提醒时间到，{title}。"
        else:
            text = f"倒计时时间到，{title}。"
        try:
            await self._eb.emit(EV_SPEAK_REQUEST, {"text": text})
            logger.info(f"请求 TTS 播报: {text}")
        except Exception as e:
            logger.warning(f"请求 TTS 播报失败: {e}")

    async def push_update(self) -> None:
        try:
            await self._eb.emit(EV_REMINDER_UPDATE, self.snapshot())
        except Exception as e:
            logger.debug(f"推送计时事件失败: {e}")

    async def _loop(self) -> None:
        try:
            while True:
                now = time.time()
                changed = False
                due_now = []
                for it in list(self._items.values()):
                    if it["state"] == "pending" and now >= it["due_ts"]:
                        it["state"] = "due"
                        due_now.append(dict(it))
                        changed = True
                        logger.info(f"计时到点: {it['title']}")
                for e in due_now:
                    await self._fire(e)
                if changed:
                    self._save()
                    await self.push_update()
                await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"计时循环异常: {e}", exc_info=True)

    async def _play_ring_song(self, item: dict) -> bool:
        """到点时按事件里的 ring_song 播放本地单曲。成功返回 True。"""
        song = str(item.get("ring_song") or "").strip()
        mp = self._music_player
        if not song or mp is None:
            return False
        try:
            found = await mp.search_local_music(song)
            results = (found or {}).get("results") or []
            if not results:
                logger.warning(f"铃声未在本地找到: {song}，改用默认提醒音")
                return False
            file_id = results[0].get("file_id")
            if not file_id:
                return False

            async def _on_done():
                await self._finish_ring_song(item)

            played = await mp.play_local_song_once(file_id, on_finished=_on_done)
            if played.get("status") != "success":
                logger.warning(f"铃声播放失败: {played.get('message')}")
                return False
            self._ring_song_active = True
            logger.info(f"闹钟铃声开始播放: {played.get('song')}（播完自动结束）")
            return True
        except Exception as e:
            logger.error(f"播放闹钟铃声异常: {e}", exc_info=True)
            return False

    async def _delayed_ring(self, item: dict, token: int) -> None:
        """等 TTS 播报结束后再起播铃声；期间若被停止则作废。"""
        try:
            await asyncio.sleep(RING_DELAY_SEC)
        except asyncio.CancelledError:
            return
        if token != self._ring_token:
            return
        ok = await self._play_ring_song(item)
        if ok:
            return
        if token != self._ring_token:
            return
        if self._audio_plugin is not None:
            try:
                await self._audio_plugin.play_reminder_sound(item.get("type", "timer"))
            except Exception as exc:
                logger.debug(f"播放提醒音失败: {exc}")

    async def _finish_ring_song(self, item: dict) -> None:
        """铃声整首播完：结束这一轮响铃（重复事件排下一次）。"""
        self._ring_song_active = False
        logger.info("铃声播放完毕，自动结束响铃")
        try:
            await self._request_speak(item)
        except Exception as exc:
            logger.debug(f"铃声后播报失败: {exc}")
        res = self._end_ringing()
        if res.get("ids"):
            self._save()
            await self.push_update()

    async def _fire(self, item: dict) -> None:
        """触发一个已到点事件：前端高亮 + 循环音频 + TTS 播报。"""
        if item.get("id"):
            self._ringing_ids.add(item["id"])
        try:
            await self._eb.emit(EV_REMINDER_DUE, item)
        except Exception as exc:
            logger.debug(f"发出到点事件失败: {exc}")
        # 指定了铃声：独占音频通道放整首歌，不再请求 TTS 播报
        # （TTS 一旦开始会彻底 stop 音乐，把歌切断；且其时机不可控）
        ring_song = str(item.get("ring_song") or "").strip()
        if ring_song and self._music_player is not None:
            self._ring_token += 1
            token = self._ring_token
            asyncio.create_task(self._delayed_ring(item, token))
            return
        # 没指定铃声：原有流程——提醒音 + TTS 播报
        await self._request_speak(item)
        if self._audio_plugin is not None:
            try:
                await self._audio_plugin.play_reminder_sound(item.get("type", "timer"))
            except Exception as exc:
                logger.debug(f"播放提醒音失败: {exc}")

    # ---------- 持久化 ----------
    def _save(self) -> None:
        """把当前事件原子写入磁盘（临时文件 + rename），供重启后恢复。"""
        if not PERSIST_ENABLED:
            return
        try:
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": 1,
                "saved_ts": round(time.time(), 3),
                "items": [
                    {
                        "id": it["id"],
                        "type": it["type"],
                        "title": it["title"],
                        "due_ts": round(float(it["due_ts"]), 3),
                        "created_ts": round(float(it["created_ts"]), 3),
                        "state": it["state"],
                        "repeat": it.get("repeat") or "none",
                        "weekdays": it.get("weekdays") or [],
                        "hour": it.get("hour", -1),
                        "minute": it.get("minute", 0),
                    }
                    for it in self._items.values()
                ],
            }
            tmp = STATE_FILE.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
            )
            os.replace(tmp, STATE_FILE)
        except Exception as e:
            logger.warning(f"保存提醒事件失败: {e}")

    def _load(self) -> list[dict]:
        """从磁盘恢复事件；返回需要在启动后补响的到点事件列表。"""
        if not PERSIST_ENABLED or not STATE_FILE.exists():
            return []
        try:
            raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception as e:
            logger.warning(f"读取提醒事件失败（已忽略）: {e}")
            try:
                STATE_FILE.replace(STATE_FILE.with_suffix(".json.corrupt"))
            except Exception:
                pass
            return []

        now = time.time()
        resumed: list[dict] = []
        dropped = 0
        for rec in raw.get("items") or []:
            if not isinstance(rec, dict):
                continue
            rid = str(rec.get("id") or "")
            typ = rec.get("type")
            if not rid or typ not in TYPE_LABEL:
                continue
            try:
                due_ts = float(rec["due_ts"])
                created_ts = float(rec.get("created_ts") or now)
            except (TypeError, ValueError, KeyError):
                continue
            title = str(rec.get("title") or TYPE_LABEL[typ])
            rep = str(rec.get("repeat") or "none")
            if rep not in REPEAT_KINDS:
                rep = "none"
            wd = _normalize_weekdays(rec.get("weekdays"))
            hh, mm = rec.get("hour", -1), rec.get("minute", 0)
            try:
                hh = int(hh)
                mm = int(mm)
            except (TypeError, ValueError):
                hh, mm = -1, 0
            if rep != "none" and not (0 <= hh <= 23 and 0 <= mm <= 59):
                rep = "none"
            # 超过保留上限：视为自然过期（重复事件不受此限制）
            if rep == "none" and now - due_ts > KEEP_MAX_S:
                dropped += 1
                logger.info(f"提醒已超过保留上限，自动清除: {title}")
                continue
            # 关机期间已到点的，恢复为 due；未到点的继续 pending
            state = "due" if (rec.get("state") == "due" or due_ts <= now) else "pending"
            if rep != "none" and state == "due" and (now - due_ts) > RESUME_RING_MAX_S:
                # 重复事件过点太久：不补响，直接排到下一次
                nxt = _next_due(now, hh, mm, rep, wd)
                if nxt:
                    logger.info(
                        f"重复事件已过点，直接排到下一次: {title} "
                        f"-> {_fmt_ts(nxt)}"
                    )
                    due_ts = nxt
                    state = "pending"
            item = {
                "id": rid,
                "type": typ,
                "title": title,
                "due_ts": due_ts,
                "created_ts": created_ts,
                "state": state,
                "repeat": rep,
                "weekdays": wd,
                "hour": hh,
                "minute": mm,
            }
            self._items[rid] = item
            if state == "due":
                resumed.append(dict(item))
        if self._items or dropped:
            logger.info(
                f"已恢复 {len(self._items)} 个提醒事件"
                f"（其中到点 {len(resumed)} 个，清除过期 {dropped} 个）"
            )
        if dropped:
            self._save()
        return resumed

    async def _resume_due(self, items: list[dict]) -> None:
        """重启后补响最近到点的事件；太久远的只保留在屏幕上，等用户取消。"""
        now = time.time()
        for it in items:
            if self._items.get(it["id"], {}).get("state") != "due":
                continue
            overdue = now - it["due_ts"]
            if overdue > RESUME_RING_MAX_S:
                logger.info(
                    f"重启恢复：{it['title']} 已过点 {int(overdue)}s，仅保留显示不重响"
                )
                continue
            logger.info(f"重启恢复：补响到点事件 {it['title']}")
            await self._fire(dict(it))


def _fmt_left(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} 秒"
    if seconds < 3600:
        return f"{seconds // 60} 分 {seconds % 60} 秒"
    h = seconds // 3600
    m = (seconds % 3600) // 60
    return f"{h} 小时 {m} 分" if m else f"{h} 小时"
