"""倒计时 / 闹钟 / 提醒事项 MCP 工具注册。"""

from __future__ import annotations

from collections.abc import Callable

from src.logging import get_logger
from src.mcp.tooling import McpTool, Property, PropertyList, PropertyType

from .service import ReminderService

logger = get_logger()


def register_reminder_tools(
    add_tool: Callable[[McpTool], None], service: ReminderService
) -> None:
    """向 McpServer 注册计时/闹钟工具。"""

    async def set_timer(args: dict) -> str:
        a = args or {}
        seconds = a.get("seconds", a.get("duration_seconds", 0))
        title = a.get("title", a.get("label", ""))
        ring_song = a.get("ring_song", a.get("song", ""))
        result = service.add_timer(seconds, title, ring_song)
        await service.push_update()
        return result["message"]

    async def set_alarm(args: dict) -> str:
        a = args or {}
        hour = a.get("hour", 0)
        minute = a.get("minute", 0)
        title = a.get("title", a.get("label", ""))
        day_offset = a.get("day_offset", a.get("day", 0))
        repeat = a.get("repeat", "none")
        weekdays = a.get("weekdays", a.get("weekday", None))
        ring_song = a.get("ring_song", a.get("song", ""))
        result = service.add_alarm(
            hour, minute, title, day_offset, repeat, weekdays, ring_song
        )
        await service.push_update()
        return result["message"]

    async def set_reminder(args: dict) -> str:
        a = args or {}
        content = a.get("content", a.get("title", ""))
        hour = a.get("hour", -1)
        minute = a.get("minute", 0)
        day_offset = a.get("day_offset", a.get("day", 0))
        seconds = a.get("seconds", 0)
        repeat = a.get("repeat", "none")
        weekdays = a.get("weekdays", a.get("weekday", None))
        ring_song = a.get("ring_song", a.get("song", ""))
        result = service.add_reminder(
            content, hour, minute, day_offset, seconds, repeat, weekdays, ring_song
        )
        await service.push_update()
        return result["message"]

    async def cancel_reminder(args: dict) -> str:
        a = args or {}
        identifier = a.get("id", a.get("title", ""))
        clear_all = a.get("all", False)
        if isinstance(clear_all, str):
            clear_all = clear_all.strip().lower() in (
                "1", "true", "yes", "on", "all", "全部", "是"
            )
        if clear_all:
            result = service.cancel_all()
        else:
            result = service.cancel(identifier)
        await service.push_update()
        return result["message"]

    async def stop_reminder_sound(args: dict) -> str:
        res = await service.acknowledge()
        res = res if isinstance(res, dict) else {}
        ended = int(res.get("ended", 0))
        nxt = int(res.get("rescheduled", 0))
        left = int(res.get("pending", 0))
        parts = []
        if ended:
            parts.append(f"结束 {ended} 个提醒事件")
        if nxt:
            parts.append(f"{nxt} 个重复闹钟已排到下一次")
        msg = "已停止提醒音"
        if parts:
            msg += "，" + "，".join(parts)
        if left:
            msg += f"；其它 {left} 个未到点的闹钟和提醒继续保留"
        return msg + "。"

    async def list_reminders(args: dict) -> str:
        return service.list_items()["message"]

    tools: list[McpTool] = [
        McpTool(
            "set_timer",
            (
                "设置倒计时/计时器（只计时，不带具体事项）。用户说'计时5分钟'、"
                "'倒计时10分钟'、'给我计时30秒'、'定个3分钟的计时器'时调用。"
                "参数 seconds 为秒数（分钟需×60），title 可选填计时名称。"
                "屏幕显示递减的倒计时数字；到点播放提示音并等待语音确认。"
                "带事项内容的提醒请改用 set_reminder。"
                "若用户指定铃声（如'铃声用本地音乐月亮代表我的心'），"
                "把歌名原样传给 ring_song，到点会播这首本地单曲、播完自动停；"
                "不传则用默认提示音。"
            ),
            PropertyList([
                Property("seconds", PropertyType.INTEGER, min_value=1, max_value=2592000),
                Property("title", PropertyType.STRING, default_value="倒计时"),
                Property("ring_song", PropertyType.STRING, default_value=""),
            ]),
            set_timer,
        ),
        McpTool(
            "set_alarm",
            (
                "设置定点闹钟（叫醒/固定时刻，不带复杂事项）。用户说'定明天7点的闹钟'、"
                "'早上8点叫我起床'、'设一个6点半的闹钟'时调用。"
                "参数 hour(0-23)、minute(0-59)、day_offset（0=今天/1=明天/2=后天）、title 可选。"
                "若要重复，必须传 repeat：'每天/天天/every day'→daily；'每个工作日/周一到周五'→workdays；'周末/节假日/休息日才响'→restdays；'每周一和周三'→weekdays 并把 weekdays 设为 [1,3]（1=周一…7=周日）。"
                "用户说'每天7点叫我'时必须传 repeat=daily，不要只设明天一天。"
                "屏幕显示如'每天 07:00'、'工作日 07:00'，不显示倒计时数字。"
                "若指定时间已过会自动顺延到下一次。带事项内容的提醒请改用 set_reminder。"
                "若用户指定铃声（如'闹钟音乐用本地音乐月亮代表我的心'），"
                "把歌名原样传给 ring_song，到点会播这首本地单曲、播完自动停；"
                "不传则用默认提示音。"
            ),
            PropertyList([
                Property("hour", PropertyType.INTEGER, min_value=0, max_value=23),
                Property("minute", PropertyType.INTEGER, default_value=0, min_value=0, max_value=59),
                Property("day_offset", PropertyType.INTEGER, default_value=0, min_value=0, max_value=30),
                Property("title", PropertyType.STRING, default_value="闹钟"),
                Property("ring_song", PropertyType.STRING, default_value=""),
                Property(
                    "repeat",
                    PropertyType.STRING,
                    default_value="none",
                ),
                Property(
                    "weekdays",
                    PropertyType.STRING,
                    default_value="",
                ),
            ]),
            set_alarm,
        ),
        McpTool(
            "set_reminder",
            (
                "添加带具体事项内容的提醒事件。用户说'提醒我下午3点开会'、"
                "'半小时后提醒我关火'、'提醒我晚上吃药'、'明天9点提醒取快递'、"
                "'3分钟后提醒我关火'、'每天8点提醒我吃药'时调用。content 必填为事项内容；"
                "时间二选一：hour(0-23)+minute+day_offset 指定时刻，或 seconds 指定多少秒后。"
                "屏幕以事项内容+目标时刻显示，不显示倒计时数字。"
                "纯计时用 set_timer，定点叫醒用 set_alarm。"
                "重复事项传 repeat（daily/workdays/restdays/weekdays）并给出 hour+minute；"
                "'每天8点提醒吃药'要传 repeat=daily，不要只设一天。"
                "若用户指定铃声（如'提醒音乐用月亮代表我的心'），把歌名传给 ring_song。"
            ),
            PropertyList([
                Property("content", PropertyType.STRING),
                Property("hour", PropertyType.INTEGER, default_value=-1, min_value=-1, max_value=23),
                Property("minute", PropertyType.INTEGER, default_value=0, min_value=0, max_value=59),
                Property("day_offset", PropertyType.INTEGER, default_value=0, min_value=0, max_value=30),
                Property("seconds", PropertyType.INTEGER, default_value=0, min_value=0, max_value=2592000),
                Property("ring_song", PropertyType.STRING, default_value=""),
                Property(
                    "repeat",
                    PropertyType.STRING,
                    default_value="none",
                ),
                Property(
                    "weekdays",
                    PropertyType.STRING,
                    default_value="",
                ),
            ]),
            set_reminder,
        ),
        McpTool(
            "cancel_reminder",
            (
                "删除用户事先设定、还没到点的倒计时/闹钟/提醒事项。用户明确说"
                "'取消明天7点的闹钟'、'删掉开会的提醒'、'取消那个计时'时调用，"
                "并用 id（来自 list_reminders）或标题说明删哪个。"
                "若用户只是说'停止提醒''别响了''知道了''关闭闹钟'（指正在响的这个），"
                "不要调用本工具，改用 stop_reminder_sound，否则会误删其它事件。"
                "只有用户明确说'取消全部提醒''清空所有闹钟'时才传 all=true。"
                "不传 id 且不传 all 时，只会停止正在响的提醒，不会删除其它事件。"
            ),
            PropertyList([
                Property("id", PropertyType.STRING, default_value=""),
                Property("all", PropertyType.BOOLEAN, default_value=False),
            ]),
            cancel_reminder,
        ),
        McpTool(
            "stop_reminder_sound",
            (
                "确认并停止当前正在循环播放的提醒音/闹钟声，同时把这一批到点事件从屏幕结束。"
                "用户说'停止提醒'、'停止提示音'、'别响了'、'关掉声音'、'知道了'、"
                "'收到'、'我看到了'、'确认提醒'、'关闭闹钟'时调用。"
                "只结束正在响的这一批，其它未到点的闹钟/提醒不会被删除。"
                "不影响 TTS 播报；不调用则提醒音会一直循环。"
            ),
            PropertyList(),
            stop_reminder_sound,
        ),
        McpTool(
            "list_reminders",
            (
                "按类别查询当前所有倒计时、闹钟、提醒事项及时间。用户说'有哪些提醒'、"
                "'计时还剩多久'、'我设了几个闹钟'时调用。"
            ),
            PropertyList(),
            list_reminders,
        ),
    ]

    for tool in tools:
        add_tool(tool)
    logger.info(f"已注册 {len(tools)} 个倒计时/闹钟/提醒事项 MCP 工具")
