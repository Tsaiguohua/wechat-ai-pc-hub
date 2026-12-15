"""网关本地持久化存储：定时任务、长期记忆、待办清单、极简记账与主动告警节流。"""

from __future__ import annotations

import os
import re
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

TZ_SH = timezone(timedelta(hours=8))

DEFAULT_BOT_DB = "/var/lib/muse-pc-gateway/wecom_bot.db"

_CATEGORY_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("餐饮", ("饭", "餐", "面", "粉", "粥", "奶茶", "咖啡", "星巴克", "瑞幸", "肯德基", "麦当劳", "外卖", "烧烤", "火锅", "早餐", "午饭", "午餐", "晚饭", "晚餐", "夜宵", "水果", "零食", "喝", "吃", "食堂", "面包")),
    ("交通", ("打车", "滴滴", "高德", "出租", "地铁", "公交", "高铁", "火车", "机票", "加油", "停车", "高速", "过路费", "单车", "骑行", "动车")),
    ("数码", ("耳机", "手机", "电脑", "键盘", "鼠标", "显示器", "硬盘", "内存", "充电", "数据线", "云服务", "域名", "服务器", "vps", "api", "deepseek", "会员", "icloud", "软件")),
    ("学习", ("书", "教材", "课程", "打印", "复印", "文具", "本子", "笔", "论文", "考试", "报名", "实验", "资料")),
    ("日用", ("超市", "便利店", "洗发", "沐浴", "牙膏", "纸巾", "水电", "电费", "水费", "话费", "网费", "房租", "日用", "快递", "买菜")),
    ("娱乐", ("电影", "游戏", "steam", "ktv", "门票", "旅游", "演出", "音乐", "视频")),
]


def get_db_path() -> Path:
    return Path(os.getenv("WECOM_BOT_DB", DEFAULT_BOT_DB))


def now_sh() -> datetime:
    return datetime.now(TZ_SH)


def _conn() -> sqlite3.Connection:
    db_path = get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path), timeout=10.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=5000")
    return con


def init_hub_db() -> None:
    with _conn() as con:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS scheduled_jobs (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                title TEXT NOT NULL,
                schedule_type TEXT NOT NULL,
                action_type TEXT NOT NULL,
                payload TEXT NOT NULL,
                time_of_day TEXT NOT NULL DEFAULT '',
                weekdays TEXT NOT NULL DEFAULT '',
                next_run_ts REAL NOT NULL,
                last_run_ts REAL NOT NULL DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_jobs_due
                ON scheduled_jobs (enabled, next_run_ts);

            CREATE TABLE IF NOT EXISTS user_memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'general',
                content TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_memories_user
                ON user_memories (user_id, id DESC);

            CREATE TABLE IF NOT EXISTS todos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                content TEXT NOT NULL,
                due_hint TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'open',
                created_at TEXT NOT NULL,
                done_at TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_todos_user_status
                ON todos (user_id, status, id DESC);

            CREATE TABLE IF NOT EXISTS expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                amount REAL NOT NULL,
                category TEXT NOT NULL,
                note TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_expenses_user_time
                ON expenses (user_id, created_at DESC);

            CREATE TABLE IF NOT EXISTS alert_throttle (
                alert_key TEXT PRIMARY KEY,
                last_sent_ts REAL NOT NULL,
                last_summary TEXT NOT NULL DEFAULT ''
            );
            """
        )


# -------------------- 定时任务与倒计时 --------------------


def _parse_hhmm(time_of_day: str) -> tuple[int, int]:
    m = re.fullmatch(r"\s*(\d{1,2})[:：](\d{2})\s*", (time_of_day or "").strip())
    if not m:
        raise ValueError(f"时间格式无效，需要 HH:MM（例如 09:30 或 22:00），收到: {time_of_day!r}")
    hour, minute = int(m.group(1)), int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"时间超出有效范围: {hour:02d}:{minute:02d}")
    return hour, minute


def _parse_weekdays(weekdays: str) -> list[int]:
    if not weekdays or not weekdays.strip():
        return [1, 2, 3, 4, 5]
    parts = [p.strip() for p in re.split(r"[,，\s]+", weekdays.strip()) if p.strip()]
    days: list[int] = []
    for p in parts:
        val = int(p)
        if not 1 <= val <= 7:
            raise ValueError(f"星期数值必须为 1-7（1=周一..7=周日），收到: {val}")
        if val not in days:
            days.append(val)
    return sorted(days) if days else [1, 2, 3, 4, 5]


def _next_daily_ts(hour: int, minute: int, after_dt: Optional[datetime] = None) -> float:
    base = after_dt or now_sh()
    candidate = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= base:
        candidate += timedelta(days=1)
    return candidate.timestamp()


def _next_weekly_ts(hour: int, minute: int, weekdays: list[int], after_dt: Optional[datetime] = None) -> float:
    base = after_dt or now_sh()
    for offset in range(0, 8):
        day_dt = base + timedelta(days=offset)
        if day_dt.isoweekday() not in weekdays:
            continue
        candidate = day_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate > base:
            return candidate.timestamp()
    return (base + timedelta(days=7)).timestamp()


def _format_ts_sh(ts: float) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts, TZ_SH).strftime("%Y-%m-%d %H:%M:%S")


def add_scheduled_job(
    user_id: str,
    title: str,
    schedule_type: str,
    action_type: str,
    payload: str,
    delay_seconds: float = 0,
    run_at: str = "",
    time_of_day: str = "",
    weekdays: str = "",
) -> dict[str, Any]:
    init_hub_db()
    if schedule_type not in {"once", "daily", "weekly"}:
        raise ValueError(f"不支持的调度类型: {schedule_type}")
    if action_type not in {"reminder", "fast_cmd", "ai_prompt"}:
        raise ValueError(f"不支持的任务动作类型: {action_type}")

    now_dt = now_sh()
    norm_time = ""
    norm_days = ""

    if schedule_type == "once":
        if delay_seconds and delay_seconds > 0:
            next_ts = time.time() + float(delay_seconds)
        elif run_at and run_at.strip():
            raw = run_at.strip().replace("/", "-")
            parsed: Optional[datetime] = None
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%H:%M"):
                try:
                    dt = datetime.strptime(raw, fmt)
                    if fmt == "%H:%M":
                        dt = now_dt.replace(hour=dt.hour, minute=dt.minute, second=0, microsecond=0)
                        if dt <= now_dt:
                            dt += timedelta(days=1)
                    else:
                        dt = dt.replace(tzinfo=TZ_SH)
                    parsed = dt
                    break
                except ValueError:
                    continue
            if parsed is None:
                raise ValueError(f"无法解析执行时间: {run_at!r}，支持 'YYYY-MM-DD HH:MM' 或 'HH:MM'")
            next_ts = parsed.timestamp()
        else:
            raise ValueError("一次性任务必须提供 delay_seconds 或 run_at")
    elif schedule_type == "daily":
        hour, minute = _parse_hhmm(time_of_day)
        norm_time = f"{hour:02d}:{minute:02d}"
        next_ts = _next_daily_ts(hour, minute, now_dt)
    else:
        hour, minute = _parse_hhmm(time_of_day)
        days = _parse_weekdays(weekdays)
        norm_time = f"{hour:02d}:{minute:02d}"
        norm_days = ",".join(str(d) for d in days)
        next_ts = _next_weekly_ts(hour, minute, days, now_dt)

    job_id = f"JOB-{uuid.uuid4().hex[:6].upper()}"
    created_at = now_dt.isoformat(timespec="seconds")
    with _conn() as con:
        con.execute(
            """
            INSERT INTO scheduled_jobs
            (id, user_id, title, schedule_type, action_type, payload, time_of_day, weekdays, next_run_ts, last_run_ts, enabled, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 1, ?)
            """,
            (
                job_id,
                user_id,
                (title or payload).strip()[:80],
                schedule_type,
                action_type,
                payload.strip(),
                norm_time,
                norm_days,
                float(next_ts),
                created_at,
            ),
        )

    return {
        "id": job_id,
        "title": (title or payload).strip()[:80],
        "schedule_type": schedule_type,
        "action_type": action_type,
        "payload": payload.strip(),
        "time_of_day": norm_time,
        "weekdays": norm_days,
        "next_run_at": _format_ts_sh(next_ts),
        "enabled": True,
    }


def list_scheduled_jobs(user_id: str, include_disabled: bool = False) -> list[dict[str, Any]]:
    init_hub_db()
    sql = """
        SELECT id, title, schedule_type, action_type, payload, time_of_day, weekdays, next_run_ts, last_run_ts, enabled, created_at
        FROM scheduled_jobs
        WHERE user_id = ?
    """
    if not include_disabled:
        sql += " AND enabled = 1"
    sql += " ORDER BY enabled DESC, next_run_ts ASC LIMIT 50"

    with _conn() as con:
        rows = con.execute(sql, (user_id,)).fetchall()
    return [
        {
            "id": r["id"],
            "title": r["title"],
            "schedule_type": r["schedule_type"],
            "action_type": r["action_type"],
            "payload": r["payload"],
            "time_of_day": r["time_of_day"],
            "weekdays": r["weekdays"],
            "next_run_at": _format_ts_sh(r["next_run_ts"]) if r["enabled"] else "已停用",
            "last_run_at": _format_ts_sh(r["last_run_ts"]),
            "enabled": bool(r["enabled"]),
        }
        for r in rows
    ]


def update_scheduled_job(user_id: str, job_id: str, mode: str = "delete") -> dict[str, Any]:
    init_hub_db()
    clean_id = job_id.strip().upper()
    with _conn() as con:
        row = con.execute(
            "SELECT * FROM scheduled_jobs WHERE user_id = ? AND UPPER(id) = ?",
            (user_id, clean_id),
        ).fetchone()
        if not row:
            return {"ok": False, "reason": f"未找到任务 {job_id}"}

        if mode == "delete":
            con.execute("DELETE FROM scheduled_jobs WHERE id = ?", (row["id"],))
            return {"ok": True, "id": row["id"], "mode": "deleted", "title": row["title"]}
        if mode == "pause":
            con.execute("UPDATE scheduled_jobs SET enabled = 0 WHERE id = ?", (row["id"],))
            return {"ok": True, "id": row["id"], "mode": "paused", "title": row["title"]}
        if mode == "resume":
            next_ts = row["next_run_ts"]
            now_dt = now_sh()
            if row["schedule_type"] == "daily":
                h, m = _parse_hhmm(row["time_of_day"])
                next_ts = _next_daily_ts(h, m, now_dt)
            elif row["schedule_type"] == "weekly":
                h, m = _parse_hhmm(row["time_of_day"])
                next_ts = _next_weekly_ts(h, m, _parse_weekdays(row["weekdays"]), now_dt)
            elif next_ts <= time.time():
                next_ts = time.time() + 60
            con.execute(
                "UPDATE scheduled_jobs SET enabled = 1, next_run_ts = ? WHERE id = ?",
                (next_ts, row["id"]),
            )
            return {
                "ok": True,
                "id": row["id"],
                "mode": "resumed",
                "title": row["title"],
                "next_run_at": _format_ts_sh(next_ts),
            }
    return {"ok": False, "reason": f"未知操作: {mode}"}


def claim_due_jobs(now_ts: Optional[float] = None) -> list[dict[str, Any]]:
    init_hub_db()
    ts_now = time.time() if now_ts is None else float(now_ts)
    dt_now = datetime.fromtimestamp(ts_now, TZ_SH)
    claimed: list[dict[str, Any]] = []

    with _conn() as con:
        con.execute("BEGIN IMMEDIATE")
        rows = con.execute(
            """
            SELECT * FROM scheduled_jobs
            WHERE enabled = 1 AND next_run_ts <= ?
            ORDER BY next_run_ts ASC
            LIMIT 20
            """,
            (ts_now,),
        ).fetchall()

        for r in rows:
            if r["schedule_type"] == "once":
                con.execute(
                    "UPDATE scheduled_jobs SET enabled = 0, last_run_ts = ? WHERE id = ?",
                    (ts_now, r["id"]),
                )
            elif r["schedule_type"] == "daily":
                h, m = _parse_hhmm(r["time_of_day"])
                nxt = _next_daily_ts(h, m, dt_now)
                con.execute(
                    "UPDATE scheduled_jobs SET next_run_ts = ?, last_run_ts = ? WHERE id = ?",
                    (nxt, ts_now, r["id"]),
                )
            elif r["schedule_type"] == "weekly":
                h, m = _parse_hhmm(r["time_of_day"])
                nxt = _next_weekly_ts(h, m, _parse_weekdays(r["weekdays"]), dt_now)
                con.execute(
                    "UPDATE scheduled_jobs SET next_run_ts = ?, last_run_ts = ? WHERE id = ?",
                    (nxt, ts_now, r["id"]),
                )
            claimed.append(dict(r))
    return claimed


# -------------------- 长期个人记忆本 --------------------


def add_memory(user_id: str, content: str, category: str = "general") -> dict[str, Any]:
    init_hub_db()
    clean = re.sub(r"\s+", " ", (content or "").strip())
    if not clean:
        raise ValueError("记忆内容不能为空")
    cat = (category or "general").strip()[:24] or "general"
    now_iso = now_sh().isoformat(timespec="seconds")

    with _conn() as con:
        existing = con.execute(
            "SELECT id, content FROM user_memories WHERE user_id = ? AND content = ?",
            (user_id, clean),
        ).fetchone()
        if existing:
            con.execute(
                "UPDATE user_memories SET category = ?, updated_at = ? WHERE id = ?",
                (cat, now_iso, existing["id"]),
            )
            return {"id": existing["id"], "category": cat, "content": clean, "updated": True}

        cur = con.execute(
            """
            INSERT INTO user_memories (user_id, category, content, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (user_id, cat, clean[:200], now_iso, now_iso),
        )
        new_id = cur.lastrowid
        # 上限保留最近 30 条，避免长期膨胀破坏 DeepSeek 缓存预算
        con.execute(
            """
            DELETE FROM user_memories
            WHERE user_id = ? AND id NOT IN (
                SELECT id FROM user_memories WHERE user_id = ? ORDER BY updated_at DESC, id DESC LIMIT 30
            )
            """,
            (user_id, user_id),
        )
    return {"id": new_id, "category": cat, "content": clean[:200], "updated": False}


def list_memories(user_id: str, limit: int = 30) -> list[dict[str, Any]]:
    init_hub_db()
    with _conn() as con:
        rows = con.execute(
            """
            SELECT id, category, content, updated_at
            FROM user_memories
            WHERE user_id = ?
            ORDER BY updated_at DESC, id DESC
            LIMIT ?
            """,
            (user_id, max(1, min(int(limit), 50))),
        ).fetchall()
    return [dict(r) for r in rows]


def delete_memory(user_id: str, mem_id: Optional[int] = None, keyword: Optional[str] = None) -> dict[str, Any]:
    init_hub_db()
    with _conn() as con:
        if mem_id is not None:
            cur = con.execute("DELETE FROM user_memories WHERE user_id = ? AND id = ?", (user_id, int(mem_id)))
            return {"deleted": cur.rowcount, "mem_id": mem_id}
        if keyword and keyword.strip():
            kw = f"%{keyword.strip()}%"
            cur = con.execute(
                "DELETE FROM user_memories WHERE user_id = ? AND content LIKE ?",
                (user_id, kw),
            )
            return {"deleted": cur.rowcount, "keyword": keyword.strip()}
    return {"deleted": 0}


def get_compact_memory_summary(user_id: str, max_chars: int = 450) -> str:
    rows = list_memories(user_id, limit=30)
    if not rows:
        return ""
    parts: list[str] = []
    total = 0
    for r in rows:
        item = f"#{r['id']} {r['content']}"
        if total + len(item) + 2 > max_chars:
            break
        parts.append(item)
        total += len(item) + 2
    return "；".join(parts)


# -------------------- 0-Token 待办清单 --------------------


def add_todo(user_id: str, content: str, due_hint: str = "") -> dict[str, Any]:
    init_hub_db()
    clean = re.sub(r"\s+", " ", (content or "").strip())
    if not clean:
        raise ValueError("待办内容不能为空")
    now_iso = now_sh().isoformat(timespec="seconds")
    with _conn() as con:
        cur = con.execute(
            "INSERT INTO todos (user_id, content, due_hint, status, created_at) VALUES (?, ?, ?, 'open', ?)",
            (user_id, clean[:160], (due_hint or "").strip()[:40], now_iso),
        )
        return {"id": cur.lastrowid, "content": clean[:160], "due_hint": (due_hint or "").strip()[:40], "status": "open"}


def list_todos(user_id: str, include_done: bool = False) -> list[dict[str, Any]]:
    init_hub_db()
    sql = "SELECT id, content, due_hint, status, created_at, done_at FROM todos WHERE user_id = ?"
    if not include_done:
        sql += " AND status = 'open'"
    sql += " ORDER BY CASE WHEN status = 'open' THEN 0 ELSE 1 END, id DESC LIMIT 40"
    with _conn() as con:
        rows = con.execute(sql, (user_id,)).fetchall()
    return [dict(r) for r in rows]


def complete_todo(user_id: str, todo_id: Optional[int] = None, keyword: Optional[str] = None) -> dict[str, Any]:
    init_hub_db()
    now_iso = now_sh().isoformat(timespec="seconds")
    with _conn() as con:
        if todo_id is not None:
            cur = con.execute(
                "UPDATE todos SET status = 'done', done_at = ? WHERE user_id = ? AND id = ? AND status = 'open'",
                (now_iso, user_id, int(todo_id)),
            )
            return {"completed": cur.rowcount, "todo_id": todo_id}
        if keyword and keyword.strip():
            row = con.execute(
                "SELECT id, content FROM todos WHERE user_id = ? AND status = 'open' AND content LIKE ? ORDER BY id DESC LIMIT 1",
                (user_id, f"%{keyword.strip()}%"),
            ).fetchone()
            if row:
                con.execute("UPDATE todos SET status = 'done', done_at = ? WHERE id = ?", (now_iso, row["id"]))
                return {"completed": 1, "todo_id": row["id"], "content": row["content"]}
    return {"completed": 0}


def delete_todo(user_id: str, todo_id: int) -> dict[str, Any]:
    init_hub_db()
    with _conn() as con:
        cur = con.execute("DELETE FROM todos WHERE user_id = ? AND id = ?", (user_id, int(todo_id)))
    return {"deleted": cur.rowcount, "todo_id": todo_id}


# -------------------- 0-Token 极简记账 --------------------


def auto_categorize_expense(note: str) -> str:
    low = (note or "").lower()
    for cat, keywords in _CATEGORY_RULES:
        if any(k in low for k in keywords):
            return cat
    return "其他"


def add_expense(user_id: str, amount: float, note: str, category: str = "") -> dict[str, Any]:
    init_hub_db()
    val = round(float(amount), 2)
    if val <= 0:
        raise ValueError("记账金额必须大于 0")
    clean_note = re.sub(r"\s+", " ", (note or "").strip()) or "日常消费"
    cat = (category or "").strip() or auto_categorize_expense(clean_note)
    now_iso = now_sh().isoformat(timespec="seconds")
    with _conn() as con:
        cur = con.execute(
            "INSERT INTO expenses (user_id, amount, category, note, created_at) VALUES (?, ?, ?, ?, ?)",
            (user_id, val, cat, clean_note[:100], now_iso),
        )
        return {
            "id": cur.lastrowid,
            "amount": val,
            "category": cat,
            "note": clean_note[:100],
            "created_at": now_iso,
        }


def get_expense_summary(user_id: str, period: str = "month") -> dict[str, Any]:
    init_hub_db()
    now_dt = now_sh()
    if period == "today":
        since_dt = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        label = "今日"
    elif period == "week":
        since_dt = (now_dt - timedelta(days=now_dt.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        label = "本周"
    elif period == "all":
        since_dt = datetime(2000, 1, 1, tzinfo=TZ_SH)
        label = "全部"
    else:
        since_dt = now_dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        label = "本月"

    since_iso = since_dt.isoformat(timespec="seconds")
    with _conn() as con:
        rows = con.execute(
            """
            SELECT id, amount, category, note, created_at
            FROM expenses
            WHERE user_id = ? AND created_at >= ?
            ORDER BY created_at DESC, id DESC
            """,
            (user_id, since_iso),
        ).fetchall()

    total = round(sum(float(r["amount"]) for r in rows), 2)
    by_cat: dict[str, float] = {}
    for r in rows:
        c = r["category"]
        by_cat[c] = round(by_cat.get(c, 0.0) + float(r["amount"]), 2)
    by_cat_sorted = dict(sorted(by_cat.items(), key=lambda kv: kv[1], reverse=True))
    recent = [dict(r) for r in rows[:8]]
    return {
        "period": period,
        "label": label,
        "count": len(rows),
        "total": total,
        "by_category": by_cat_sorted,
        "recent": recent,
    }


def delete_expense(user_id: str, expense_id: int) -> dict[str, Any]:
    init_hub_db()
    with _conn() as con:
        cur = con.execute("DELETE FROM expenses WHERE user_id = ? AND id = ?", (user_id, int(expense_id)))
    return {"deleted": cur.rowcount, "expense_id": expense_id}


# -------------------- 主动巡检告警节流 --------------------


def should_send_alert(alert_key: str, cooldown_seconds: int = 21600) -> bool:
    init_hub_db()
    with _conn() as con:
        row = con.execute("SELECT last_sent_ts FROM alert_throttle WHERE alert_key = ?", (alert_key,)).fetchone()
    if not row:
        return True
    return (time.time() - float(row["last_sent_ts"])) >= cooldown_seconds


def mark_alert_sent(alert_key: str, summary: str = "") -> None:
    init_hub_db()
    with _conn() as con:
        con.execute(
            """
            INSERT INTO alert_throttle (alert_key, last_sent_ts, last_summary)
            VALUES (?, ?, ?)
            ON CONFLICT(alert_key) DO UPDATE SET last_sent_ts = excluded.last_sent_ts, last_summary = excluded.last_summary
            """,
            (alert_key, time.time(), (summary or "")[:200]),
        )


def clear_alert_throttle(alert_key: str) -> None:
    init_hub_db()
    with _conn() as con:
        con.execute("DELETE FROM alert_throttle WHERE alert_key = ?", (alert_key,))
