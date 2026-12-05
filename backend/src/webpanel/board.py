"""待办清单 + 生日/纪念日备忘服务（WebPanel 层，本地 JSON 持久化）。

- 待办 todos：手机端录入，镜面轮播卡只读展示，可勾选完成 / 删除。
- 纪念日 anniversaries：生日 / 纪念日，按月日每年循环，自动算距今天数。

数据写 userdata/board.json（目录跟随 XIAOZHI_DATA_DIR），结构：
{
  "version": 1,
  "todos": [{"id", "text", "done", "created_ts"}],
  "anniversaries": [{"id", "name", "date", "kind", "created_ts"}]
}
"""
from __future__ import annotations

import json
import os
import time
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.utils.resource_finder import get_user_data_dir

_DATA_DIR = get_user_data_dir()
BOARD_FILE = _DATA_DIR / "board.json"


def _empty() -> Dict[str, Any]:
    return {"version": 1, "todos": [], "anniversaries": []}


def _load() -> Dict[str, Any]:
    if not BOARD_FILE.exists():
        return _empty()
    try:
        raw = json.loads(BOARD_FILE.read_text(encoding="utf-8"))
        data = _empty()
        data["todos"] = raw.get("todos") or []
        data["anniversaries"] = raw.get("anniversaries") or []
        return data
    except Exception:
        return _empty()


def _save(data: Dict[str, Any]) -> None:
    try:
        BOARD_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = BOARD_FILE.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        os.replace(tmp, BOARD_FILE)
    except Exception:
        pass


def _parse_md(date_str: str) -> Optional[tuple[int, int]]:
    """从 'MM-DD' 或 'YYYY-MM-DD' 提取 (月, 日)；非法返回 None。"""
    parts = (date_str or "").strip().split("-")
    try:
        if len(parts) == 3:
            month, day = int(parts[1]), int(parts[2])
        elif len(parts) == 2:
            month, day = int(parts[0]), int(parts[1])
        else:
            return None
    except ValueError:
        return None
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    try:
        date(datetime.now().year, month, day)
    except ValueError:
        return None
    return month, day


def _anniv_meta(date_str: str) -> Dict[str, Any]:
    """计算纪念日下一次日期与倒计时。"""
    md = _parse_md(date_str)
    if not md:
        return {"days": None, "label": "日期未知", "next": ""}
    month, day = md
    today = datetime.now().date()
    try:
        this_year = date(today.year, month, day)
        nxt = this_year if this_year >= today else date(today.year + 1, month, day)
    except ValueError:
        return {"days": None, "label": "日期无效", "next": ""}
    days = (nxt - today).days
    if days == 0:
        label = "就是今天"
    elif days == 1:
        label = "明天"
    else:
        label = f"{days} 天后"
    return {"days": days, "label": label, "next": nxt.strftime("%m-%d")}


def get_board() -> Dict[str, Any]:
    data = _load()
    todos = [t for t in data["todos"] if isinstance(t, dict)]
    annivs: List[Dict[str, Any]] = []
    for a in data["anniversaries"]:
        if not isinstance(a, dict) or not a.get("name"):
            continue
        meta = _anniv_meta(str(a.get("date") or ""))
        item = dict(a)
        item.update(meta)
        annivs.append(item)
    # 纪念日按最近排序
    annivs.sort(key=lambda x: (x["days"] is None, x["days"] if x["days"] is not None else 9999))
    # 待办：未完成在前，按创建时间倒序
    todos.sort(key=lambda x: (bool(x.get("done")), -(x.get("created_ts") or 0)))
    return {"todos": todos, "anniversaries": annivs, "updated": round(time.time(), 3)}


def add_todo(text: str) -> Dict[str, Any]:
    text = (text or "").strip()
    if not text:
        raise ValueError("待办内容不能为空")
    data = _load()
    item = {
        "id": uuid.uuid4().hex[:10],
        "text": text,
        "done": False,
        "created_ts": round(time.time(), 3),
    }
    data["todos"].append(item)
    _save(data)
    return item


def toggle_todo(tid: str) -> Dict[str, Any]:
    data = _load()
    for t in data["todos"]:
        if t.get("id") == tid:
            t["done"] = not t.get("done", False)
            _save(data)
            return t
    raise KeyError("待办不存在")


def remove_todo(tid: str) -> None:
    data = _load()
    data["todos"] = [t for t in data["todos"] if t.get("id") != tid]
    _save(data)


def add_anniv(name: str, date: str, kind: str = "birthday") -> Dict[str, Any]:
    name = (name or "").strip()
    date = (date or "").strip()
    if not name:
        raise ValueError("名称不能为空")
    if not _parse_md(date):
        raise ValueError("日期格式应为 MM-DD 或 YYYY-MM-DD")
    data = _load()
    item = {
        "id": uuid.uuid4().hex[:10],
        "name": name,
        "date": date,
        "kind": kind if kind in ("birthday", "anniversary") else "birthday",
        "created_ts": round(time.time(), 3),
    }
    data["anniversaries"].append(item)
    _save(data)
    return item


def remove_anniv(aid: str) -> None:
    data = _load()
    data["anniversaries"] = [a for a in data["anniversaries"] if a.get("id") != aid]
    _save(data)
