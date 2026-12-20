from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime
from typing import Any, Awaitable, Callable

import httpx

import hub_store
from web_tools import fetch_webpage, web_search

logger = logging.getLogger("proactive_brain")

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_BRAIN_LOCK = asyncio.Lock()
_LAST_SLEEP_POLL_TS: float = 0.0

DEFAULT_CONFIG: dict[str, str] = {
    "enabled": "1",
    "user_profile": "",
    "sleep_watch_enabled": "1",
    "sleep_last_notified_date": "",
    "sleep_last_notified_meta": "",
    "heartbeat_slots": "10:30,15:30,21:00",
    "last_heartbeat_slot": "",
}

_LOW_NOISE_PATTERNS = re.compile(
    r"(退订|unsubscribe|验证码|verification\s*code|otp\b|促销|满减|双十一|618|优惠券|限时抢购|会员续费推广|newsletter|digest|marketing)",
    re.I,
)
_IMPORTANT_HINT_PATTERNS = re.compile(
    r"(学校|学院|研究生|导师|毕业|盲审|查重|答辩|学位|论文|图像采集|教务|offer|hr\b|入职|体检|签约|三方|录用|面试|校招|账单|发票|还款|逾期|提醒|通知|公告|合同|密码|异常登录|安全警告)",
    re.I,
)


def init_proactive_db() -> None:
    with hub_store._conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS proactive_config (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS proactive_watchlist (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                category TEXT NOT NULL,
                query TEXT NOT NULL,
                target_url TEXT NOT NULL DEFAULT '',
                frequency TEXT NOT NULL DEFAULT 'daily',
                enabled INTEGER NOT NULL DEFAULT 1,
                last_checked_date TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS mail_inbox (
                msg_id TEXT PRIMARY KEY,
                thread_id TEXT NOT NULL DEFAULT '',
                sender TEXT NOT NULL,
                subject TEXT NOT NULL,
                snippet TEXT NOT NULL,
                body_preview TEXT NOT NULL DEFAULT '',
                received_at TEXT NOT NULL,
                labels TEXT NOT NULL DEFAULT '',
                importance TEXT NOT NULL DEFAULT 'unknown',
                ai_summary TEXT NOT NULL DEFAULT '',
                notified INTEGER NOT NULL DEFAULT 0,
                created_ts INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_mail_created ON mail_inbox(created_ts DESC);
            CREATE TABLE IF NOT EXISTS proactive_events (
                event_key TEXT PRIMARY KEY,
                category TEXT NOT NULL,
                summary TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        for k, v in DEFAULT_CONFIG.items():
            conn.execute(
                "INSERT OR IGNORE INTO proactive_config (key, value) VALUES (?, ?)",
                (k, v),
            )


def get_config() -> dict[str, str]:
    init_proactive_db()
    cfg = dict(DEFAULT_CONFIG)
    with hub_store._conn() as conn:
        rows = conn.execute("SELECT key, value FROM proactive_config").fetchall()
    for r in rows:
        cfg[r["key"]] = r["value"]
    return cfg


def _set_cfg(key: str, value: str) -> None:
    with hub_store._conn() as conn:
        conn.execute(
            """
            INSERT INTO proactive_config (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )


def set_config(updates: dict[str, Any]) -> dict[str, Any]:
    init_proactive_db()
    applied: dict[str, str] = {}
    errors: list[str] = []

    for bkey in ("enabled", "sleep_watch_enabled"):
        if bkey in updates and updates[bkey] is not None:
            raw = str(updates[bkey]).strip().lower()
            val = "1" if raw in {"1", "true", "yes", "on", "开启", "启用"} else "0"
            _set_cfg(bkey, val)
            applied[bkey] = val

    if "heartbeat_slots" in updates and updates["heartbeat_slots"] is not None:
        raw_slots = str(updates["heartbeat_slots"]).strip()
        parts = [p.strip() for p in re.split(r"[,，\s]+", raw_slots) if p.strip()]
        bad = [p for p in parts if not _TIME_RE.match(p)]
        if not parts or bad:
            errors.append(f"heartbeat_slots 格式须为 HH:MM 逗号分隔，非法项：{bad}")
        else:
            norm = ",".join(sorted(set(parts)))
            _set_cfg("heartbeat_slots", norm)
            applied["heartbeat_slots"] = norm

    if "sleep_last_notified_date" in updates and updates["sleep_last_notified_date"] is not None:
        val = str(updates["sleep_last_notified_date"]).strip()
        if val != "" and not _DATE_RE.match(val):
            errors.append("sleep_last_notified_date 格式须为 YYYY-MM-DD 或空")
        else:
            _set_cfg("sleep_last_notified_date", val)
            applied["sleep_last_notified_date"] = val

    if "user_profile" in updates and updates["user_profile"] is not None:
        val = str(updates["user_profile"]).strip()[:2000]
        _set_cfg("user_profile", val)
        applied["user_profile"] = f"{len(val)} chars"

    if errors and not applied:
        return {"status": "error", "detail": "; ".join(errors)}
    res: dict[str, Any] = {"status": "ok", "updated": applied, "config": get_config()}
    if errors:
        res["warnings"] = errors
    return res


def get_profile() -> str:
    return get_config().get("user_profile", "").strip()


def set_profile(text: str) -> dict[str, Any]:
    init_proactive_db()
    clean = (text or "").strip()[:2000]
    _set_cfg("user_profile", clean)
    return {"status": "ok", "length": len(clean)}


def list_watchlist(include_disabled: bool = True) -> list[dict[str, Any]]:
    init_proactive_db()
    sql = "SELECT * FROM proactive_watchlist"
    if not include_disabled:
        sql += " WHERE enabled = 1"
    sql += " ORDER BY category ASC, created_at ASC"
    with hub_store._conn() as conn:
        rows = conn.execute(sql).fetchall()
    return [dict(r) for r in rows]


def add_watch_item(
    title: str,
    category: str,
    query: str,
    target_url: str = "",
    notes: str = "",
    item_id: str | None = None,
    frequency: str = "daily",
) -> dict[str, Any]:
    init_proactive_db()
    clean_title = (title or "").strip()[:120]
    clean_cat = (category or "general").strip().lower()[:32]
    clean_query = (query or "").strip()[:260]
    if not clean_title or not clean_query:
        return {"status": "error", "detail": "title 和 query 不能为空"}
    wid = (item_id or f"WATCH-{uuid.uuid4().hex[:6].upper()}").strip()[:48]
    now_iso = hub_store.now_sh().isoformat(timespec="seconds")
    with hub_store._conn() as conn:
        conn.execute(
            """
            INSERT INTO proactive_watchlist
                (id, title, category, query, target_url, frequency, enabled, last_checked_date, notes, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 1, '', ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                title = excluded.title,
                category = excluded.category,
                query = excluded.query,
                target_url = excluded.target_url,
                frequency = excluded.frequency,
                notes = excluded.notes
            """,
            (
                wid,
                clean_title,
                clean_cat,
                clean_query,
                (target_url or "").strip()[:300],
                (frequency or "daily").strip()[:20],
                (notes or "").strip()[:300],
                now_iso,
            ),
        )
        row = conn.execute("SELECT * FROM proactive_watchlist WHERE id = ?", (wid,)).fetchone()
    return {"status": "ok", "item": dict(row)}


def delete_watch_item(item_id: str) -> dict[str, Any]:
    init_proactive_db()
    with hub_store._conn() as conn:
        cur = conn.execute("DELETE FROM proactive_watchlist WHERE id = ?", ((item_id or "").strip(),))
    return {"status": "ok" if cur.rowcount else "not_found", "deleted": cur.rowcount}


def toggle_watch_item(item_id: str, enabled: bool) -> dict[str, Any]:
    init_proactive_db()
    with hub_store._conn() as conn:
        cur = conn.execute(
            "UPDATE proactive_watchlist SET enabled = ? WHERE id = ?",
            (1 if enabled else 0, (item_id or "").strip()),
        )
    return {"status": "ok" if cur.rowcount else "not_found", "updated": cur.rowcount, "enabled": bool(enabled)}


def is_event_sent(event_key: str) -> bool:
    init_proactive_db()
    with hub_store._conn() as conn:
        row = conn.execute("SELECT 1 FROM proactive_events WHERE event_key = ? LIMIT 1", (event_key,)).fetchone()
    return row is not None


def record_event(event_key: str, category: str, summary: str) -> None:
    init_proactive_db()
    now_iso = hub_store.now_sh().isoformat(timespec="seconds")
    with hub_store._conn() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO proactive_events (event_key, category, summary, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (event_key[:240], (category or "general")[:40], (summary or "")[:300], now_iso),
        )


def list_recent_events(limit: int = 12) -> list[dict[str, Any]]:
    init_proactive_db()
    lim = max(1, min(50, int(limit or 12)))
    with hub_store._conn() as conn:
        rows = conn.execute(
            "SELECT * FROM proactive_events ORDER BY created_at DESC LIMIT ?",
            (lim,),
        ).fetchall()
    return [dict(r) for r in rows]


def list_recent_emails(limit: int = 8, keyword: str = "", important_only: bool = False) -> list[dict[str, Any]]:
    init_proactive_db()
    lim = max(1, min(30, int(limit or 8)))
    clauses: list[str] = []
    params: list[Any] = []
    if important_only:
        clauses.append("importance IN ('high', 'medium')")
    kw = (keyword or "").strip()
    if kw:
        like = f"%{kw}%"
        clauses.append("(subject LIKE ? OR sender LIKE ? OR snippet LIKE ? OR ai_summary LIKE ?)")
        params.extend([like, like, like, like])
    where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(lim)
    with hub_store._conn() as conn:
        rows = conn.execute(
            f"SELECT msg_id, sender, subject, snippet, received_at, importance, ai_summary, notified "
            f"FROM mail_inbox{where_sql} ORDER BY created_ts DESC LIMIT ?",
            params,
        ).fetchall()
    return [dict(r) for r in rows]


def format_recent_emails_text(limit: int = 8, keyword: str = "", important_only: bool = False) -> str:
    items = list_recent_emails(limit=limit, keyword=keyword, important_only=important_only)
    if not items:
        return (
            "📭 邮箱收件箱暂未收到同步邮件（0 Token）。\n"
            "完成 Google Apps Script 推送桥配置后，新邮件会自动同步到云端，重要邮件会立刻推送提醒。"
        )
    level_badge = {"high": "🔴重要", "medium": "🟡留意", "low": "⚪普通", "unknown": "⚪待判"}
    lines = [f"📬 最近邮件（{len(items)} 封，0 Token）："]
    for idx, m in enumerate(items, 1):
        badge = level_badge.get(m.get("importance") or "unknown", "⚪普通")
        dt = (m.get("received_at") or "")[:16].replace("T", " ")
        summary = (m.get("ai_summary") or m.get("snippet") or "").strip()
        if len(summary) > 90:
            summary = summary[:88] + "…"
        lines.append(
            f"{idx}. [{badge}] {m.get('subject') or '(无主题)'}\n"
            f"   发件人：{m.get('sender') or '-'}｜{dt}\n"
            f"   摘要：{summary}"
        )
    return "\n\n".join(lines)


def format_radar_status_text() -> str:
    cfg = get_config()
    profile = cfg.get("user_profile", "").strip()
    items = list_watchlist(include_disabled=True)
    status_txt = "已开启" if cfg.get("enabled", "1") == "1" else "已暂停"
    sleep_txt = "已开启" if cfg.get("sleep_watch_enabled", "1") == "1" else "已暂停"

    lines = [
        f"🧠 主动思考器状态（0 Token）",
        f"• 自主心跳：{status_txt}（时段：{cfg.get('heartbeat_slots', '10:30,15:30,21:00')}）",
        f"• 睡眠到达感知：{sleep_txt}（上次推送：{cfg.get('sleep_last_notified_date') or '暂无'}）",
    ]
    if profile:
        p_disp = profile if len(profile) <= 520 else (profile[:518] + "…")
        lines.append(f"\n👤 当前个人画像：\n{p_disp}")
    else:
        lines.append("\n👤 当前个人画像：（尚未设置）")

    lines.append(f"\n📡 关注雷达（{len(items)} 项）：")
    if not items:
        lines.append("（暂无雷达项）")
    else:
        for it in items:
            en = "✅" if it.get("enabled") else "⏸️"
            last_d = it.get("last_checked_date") or "未查"
            lines.append(f"{en} [{it['id']}] ({it['category']}) {it['title']}｜上次检查：{last_d}")
    lines.append("\n💡 可直接说「把 XX 官网/方向加进关注雷达」或发「邮件」「暂停主动巡检」。")
    return "\n".join(lines)


def _extract_json_obj(raw: str) -> dict[str, Any] | None:
    if not raw:
        return None
    s = raw.strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, re.S | re.I)
    if m:
        s = m.group(1).strip()
    else:
        start = s.find("{")
        end = s.rfind("}")
        if start != -1 and end > start:
            s = s[start : end + 1]
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


async def _call_deepseek_text(system_prompt: str, user_prompt: str, max_tokens: int = 600, temperature: float = 0.25) -> str:
    api_key = os.getenv("DEEPSEEK_API_KEY", "").strip()
    if not api_key:
        return ""
    base_url = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
    model = os.getenv("DEEPSEEK_MODEL", "deepseek-chat").strip() or "deepseek-chat"
    try:
        async with httpx.AsyncClient(timeout=45.0) as client:
            r = await client.post(
                f"{base_url}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    "max_tokens": max_tokens,
                    "temperature": temperature,
                },
            )
        if r.status_code != 200:
            logger.warning("DeepSeek proactive status=%s body=%s", r.status_code, r.text[:200])
            return ""
        return ((r.json().get("choices") or [{}])[0].get("message") or {}).get("content", "").strip()
    except Exception as exc:
        logger.warning("DeepSeek proactive call failed: %s", exc)
        return ""


def _rule_screen_email(sender: str, subject: str, snippet: str) -> str:
    blob = f"{sender} {subject} {snippet}"
    if _IMPORTANT_HINT_PATTERNS.search(blob):
        return "candidate"
    if _LOW_NOISE_PATTERNS.search(blob):
        return "noise"
    return "candidate"


async def ingest_emails(
    emails: list[dict[str, Any]],
    send_notify_fn: Callable[..., Any] | None = None,
    notify_live: bool = True,
) -> dict[str, Any]:
    init_proactive_db()
    inserted: list[dict[str, Any]] = []
    skipped_dup = 0
    now_ts = int(time.time())

    with hub_store._conn() as conn:
        for raw in emails or []:
            if not isinstance(raw, dict):
                continue
            msg_id = str(raw.get("msg_id") or "").strip()[:160]
            if not msg_id:
                continue
            sender = str(raw.get("sender") or "").strip()[:240]
            subject = str(raw.get("subject") or "").strip()[:300]
            snippet = str(raw.get("snippet") or "").strip()[:600]
            body_preview = str(raw.get("body_preview") or "").strip()[:2000]
            received_at = str(raw.get("received_at") or hub_store.now_sh().isoformat(timespec="seconds")).strip()[:64]
            labels_raw = raw.get("labels")
            if isinstance(labels_raw, list):
                labels = ",".join(str(x) for x in labels_raw)[:240]
            else:
                labels = str(labels_raw or "")[:240]
            thread_id = str(raw.get("thread_id") or "").strip()[:160]

            cur = conn.execute(
                """
                INSERT OR IGNORE INTO mail_inbox
                    (msg_id, thread_id, sender, subject, snippet, body_preview, received_at, labels, importance, ai_summary, notified, created_ts)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'unknown', '', 0, ?)
                """,
                (msg_id, thread_id, sender, subject, snippet, body_preview, received_at, labels, now_ts),
            )
            if cur.rowcount == 1:
                inserted.append(
                    {
                        "msg_id": msg_id,
                        "sender": sender,
                        "subject": subject,
                        "snippet": snippet,
                        "body_preview": body_preview,
                        "received_at": received_at,
                        "labels": labels,
                    }
                )
            else:
                skipped_dup += 1

    notified_count = 0
    evaluated_count = 0
    profile = get_profile()

    for item in inserted:
        mid = item["msg_id"]
        pre = _rule_screen_email(item["sender"], item["subject"], item["snippet"])
        if pre == "noise":
            with hub_store._conn() as conn:
                conn.execute(
                    "UPDATE mail_inbox SET importance = 'low', ai_summary = ?, notified = 1 WHERE msg_id = ?",
                    ("系统/促销/验证码类常规邮件，已自动跳过", mid),
                )
            continue

        evaluated_count += 1
        sys_p = (
            "你是克制严谨的私人助理，负责判断一封新邮件对用户的重要性。"
            "严格只输出一段合法 JSON，格式："
            '{"important": true/false, "level": "high"|"medium"|"low", "ai_summary": "一句话中文摘要(<=60字)", "wechat_msg": "若level为high，写一段自然简短的微信提醒(含发件人、核心事项与截止时间/行动建议)；否则留空"}'
            "\n评判原则：学校/学院/导师/毕业/答辩/论文/入职/HR/Offer/体检/签约/面试/真实人工邮件/大额账单/安全异常为 high；一般资讯或可能相关的社区/技术动态为 medium；广告、推广、普通订阅、无关自动通知为 low。"
        )
        usr_p = (
            f"用户画像：\n{profile or '（未填写）'}\n\n"
            f"新邮件：\n"
            f"发件人：{item['sender']}\n"
            f"主题：{item['subject']}\n"
            f"时间：{item['received_at']}\n"
            f"摘要：{item['snippet']}\n"
            f"正文预览：{item['body_preview'][:1200]}"
        )
        raw_reply = await _call_deepseek_text(sys_p, usr_p, max_tokens=400, temperature=0.15)
        parsed = _extract_json_obj(raw_reply)
        if not parsed:
            level = "medium" if _IMPORTANT_HINT_PATTERNS.search(f"{item['subject']} {item['snippet']}") else "low"
            ai_sum = (item["snippet"] or item["subject"])[:60]
            wmsg = ""
        else:
            level = str(parsed.get("level") or "low").lower()
            if level not in {"high", "medium", "low"}:
                level = "low"
            ai_sum = str(parsed.get("ai_summary") or item["snippet"][:60]).strip()[:120]
            wmsg = str(parsed.get("wechat_msg") or "").strip()[:500]

        should_push = (
            level == "high"
            and bool(notify_live)
            and send_notify_fn is not None
            and not is_event_sent(f"mail:{mid}")
        )
        if should_push:
            push_body = wmsg or f"发件人：{item['sender']}\n主题：{item['subject']}\n摘要：{ai_sum}"
            try:
                await asyncio.to_thread(send_notify_fn, "📧 重要新邮件提醒", push_body)
                record_event(f"mail:{mid}", "email", f"{item['subject']} | {ai_sum}")
                notified_count += 1
                with hub_store._conn() as conn:
                    conn.execute(
                        "UPDATE mail_inbox SET importance = ?, ai_summary = ?, notified = 1 WHERE msg_id = ?",
                        (level, ai_sum, mid),
                    )
                continue
            except Exception as exc:
                logger.exception("Email notify send failed for %s: %s", mid, exc)

        with hub_store._conn() as conn:
            conn.execute(
                "UPDATE mail_inbox SET importance = ?, ai_summary = ?, notified = ? WHERE msg_id = ?",
                (level, ai_sum, 1 if level == "low" else 0, mid),
            )

    return {
        "status": "ok",
        "received": len(emails or []),
        "inserted": len(inserted),
        "skipped_dup": skipped_dup,
        "evaluated": evaluated_count,
        "notified": notified_count,
    }


def _fmt_hm(minutes: Any) -> str:
    if minutes is None:
        return "-"
    try:
        m = int(round(float(minutes)))
    except Exception:
        return "-"
    return f"{m // 60}小时{m % 60}分"


def _parse_sleep_meta(raw: str) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _evaluate_sleep_readiness(
    now_dt: datetime,
    actual_min: float,
    end_ms: int | None,
    steps_after_wake: int | None,
) -> tuple[bool, str]:
    """判断睡眠记录是否已稳定且用户大概率已彻底起床，避免半截睡眠/回笼觉误推。"""
    if steps_after_wake is not None and steps_after_wake >= 150:
        return True, "steps_after_wake"

    mins_since_end: float | None = None
    if end_ms is not None:
        end_dt = datetime.fromtimestamp(float(end_ms) / 1000.0, tz=hub_store.TZ_SH)
        mins_since_end = max(0.0, (now_dt - end_dt).total_seconds() / 60.0)

    if actual_min >= 330 and mins_since_end is not None and mins_since_end >= 45:
        return True, "duration_stable"

    if mins_since_end is not None and mins_since_end >= 90 and (now_dt.hour > 9 or (now_dt.hour == 9 and now_dt.minute >= 30)):
        return True, "time_stable_after_0930"

    if now_dt.hour > 11 or (now_dt.hour == 11 and now_dt.minute >= 30):
        return True, "fallback_after_1130"

    return False, "waiting_wakeup_confirm"


def _is_back_to_sleep_update_due(
    meta: dict[str, Any],
    today_str: str,
    actual_min: float,
    end_ms: int | None,
    now_dt: datetime,
    steps_after_wake: int | None,
) -> bool:
    if meta.get("date") != today_str:
        return False
    if int(meta.get("updates") or 0) >= 1:
        return False
    prev_actual = float(meta.get("actual_min") or 0)
    prev_end_ms = meta.get("end_ms")
    delta_min = actual_min - prev_actual
    end_shift_min = (float(end_ms) - float(prev_end_ms)) / 60000.0 if (end_ms is not None and prev_end_ms is not None) else 0.0
    significant = (delta_min >= 40) or (end_shift_min >= 45 and delta_min >= 30)
    if not significant:
        return False
    ready, _ = _evaluate_sleep_readiness(now_dt, actual_min, end_ms, steps_after_wake)
    mins_since_end = max(0.0, (now_dt - datetime.fromtimestamp(float(end_ms) / 1000.0, tz=hub_store.TZ_SH)).total_seconds() / 60.0) if end_ms is not None else 999.0
    return ready or mins_since_end >= 30


async def check_sleep_arrival(
    fetch_health_fn: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
    send_notify_fn: Callable[..., Any] | None = None,
    force_preview: bool = False,
) -> dict[str, Any]:
    global _LAST_SLEEP_POLL_TS
    init_proactive_db()
    cfg = get_config()
    if not force_preview and cfg.get("sleep_watch_enabled", "1") != "1":
        return {"status": "paused"}

    now_dt = hub_store.now_sh()
    today_str = now_dt.strftime("%Y-%m-%d")
    meta = _parse_sleep_meta(cfg.get("sleep_last_notified_meta", ""))
    already_today = (cfg.get("sleep_last_notified_date") == today_str) or (meta.get("date") == today_str)

    if not force_preview:
        if already_today and meta.get("date") == today_str and int(meta.get("updates") or 0) >= 1:
            return {"status": "already_notified", "date": today_str}
        if already_today and meta.get("date") != today_str:
            return {"status": "already_notified", "date": today_str}
        if not (6 <= now_dt.hour < 22):
            return {"status": "outside_window"}
        now_mono = time.monotonic()
        if _LAST_SLEEP_POLL_TS > 0 and (now_mono - _LAST_SLEEP_POLL_TS) < 300.0:
            return {"status": "throttled"}
        _LAST_SLEEP_POLL_TS = now_mono

    h_data = await fetch_health_fn({"days": 5})
    if not isinstance(h_data, dict) or h_data.get("status") == "error":
        return {"status": "health_error"}

    rows = h_data.get("daily_summaries") or h_data.get("summaries") or []
    if not isinstance(rows, list):
        return {"status": "empty"}

    today_row = next((r for r in rows if isinstance(r, dict) and (r.get("local_date") or r.get("date")) == today_str), None)
    if not today_row:
        return {"status": "not_synced_yet", "date": today_str}

    detail = today_row.get("sleep_detail") if isinstance(today_row.get("sleep_detail"), dict) else {}
    actual_min = detail.get("actual_sleep_min")
    if actual_min is None:
        actual_min = today_row.get("sleep_total_min")
    if actual_min is None or float(actual_min) < 60:
        return {"status": "not_synced_yet", "date": today_str}

    actual_min_f = float(actual_min)
    raw_end_ms = detail.get("end_time_ms")
    end_ms_i = int(raw_end_ms) if raw_end_ms is not None else None
    raw_saw = detail.get("steps_after_wake")
    saw_i = int(raw_saw) if raw_saw is not None else None

    is_back_to_sleep_update = False
    ready_reason = "preview"
    if not force_preview:
        if already_today:
            if not _is_back_to_sleep_update_due(meta, today_str, actual_min_f, end_ms_i, now_dt, saw_i):
                return {"status": "already_notified", "date": today_str}
            is_back_to_sleep_update = True
            ready_reason = "back_to_sleep_update"
        else:
            ready, ready_reason = _evaluate_sleep_readiness(now_dt, actual_min_f, end_ms_i, saw_i)
            if not ready:
                return {
                    "status": "waiting_wakeup_confirm",
                    "date": today_str,
                    "actual_min": int(round(actual_min_f)),
                    "steps_after_wake": saw_i,
                    "reason": ready_reason,
                }

    prev_lines: list[str] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        ld = r.get("local_date") or r.get("date")
        if ld == today_str:
            continue
        pd = r.get("sleep_detail") if isinstance(r.get("sleep_detail"), dict) else {}
        p_act = pd.get("actual_sleep_min") if pd.get("actual_sleep_min") is not None else r.get("sleep_total_min")
        p_score = pd.get("sleep_score")
        p_deep = pd.get("deep_min") if pd.get("deep_min") is not None else r.get("sleep_deep_min")
        if p_act is not None:
            prev_lines.append(
                f"- {ld}: 睡着 {_fmt_hm(p_act)} | 评分 {p_score if p_score is not None else '-'} | 深睡 {p_deep if p_deep is not None else '-'} 分钟"
            )

    bed_range = (
        f"{detail.get('bed_start')}–{detail.get('bed_end')}"
        if detail.get("bed_start") and detail.get("bed_end")
        else "暂无起止时间"
    )
    sess_min = detail.get("session_duration_min") or today_row.get("sleep_session_min")
    score = detail.get("sleep_score")
    deep_m = detail.get("deep_min") if detail.get("deep_min") is not None else today_row.get("sleep_deep_min")
    light_m = detail.get("light_min") if detail.get("light_min") is not None else today_row.get("sleep_light_min")
    rem_m = detail.get("rem_min") if detail.get("rem_min") is not None else today_row.get("sleep_rem_min")
    awake_m = detail.get("awake_min") if detail.get("awake_min") is not None else today_row.get("sleep_awake_min")
    rec_cnt = detail.get("record_count", 1)

    weekday_cn = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"][now_dt.weekday()]
    late_hint = "（当前已过上午 11:00，属于午后/晚起同步到达）" if now_dt.hour >= 11 else ""
    saw_line = f"（醒后步数 {saw_i} 步）" if saw_i is not None else ""
    profile_brief = get_profile()
    profile_ctx = f"用户画像与目标背景（仅用于自然贴合地提一句作息与减脂/增肌相关性，不必逐项复述）：\n{profile_brief[:600]}\n\n" if profile_brief else ""
    update_ctx = (
        f"【重要】今早先前曾推送过半截睡眠（当时实际睡着 {_fmt_hm(meta.get('actual_min'))}），现手表已合并回笼觉并更新为最新完整数据。\n"
        if is_back_to_sleep_update
        else ""
    )
    facts = (
        f"{profile_ctx}{update_ctx}"
        f"今天：{today_str}（{weekday_cn}），当前北京时间 {now_dt.strftime('%H:%M')} {late_hint}{saw_line}\n"
        f"原始睡眠条目核对：共 {rec_cnt} 条\n"
        f"- 在床：{bed_range}（约 {_fmt_hm(sess_min)}）\n"
        f"- 实际睡着：{_fmt_hm(actual_min_f)}（{int(round(actual_min_f))} 分钟）\n"
        f"- 评分：{score if score is not None else '暂无'}\n"
        f"- 阶段：深睡 {deep_m or 0} 分钟 / 浅睡 {light_m or 0} 分钟 / REM {rem_m or 0} 分钟 / 清醒 {awake_m or 0} 分钟\n\n"
        f"近几晚对比：\n" + ("\n".join(prev_lines[:4]) if prev_lines else "（暂无前几晚数据）")
    )

    if is_back_to_sleep_update:
        sys_prompt = (
            "你是用户的贴心私人助理，检测到用户早上醒来后又睡了回笼觉，手表已把睡眠记录合并更新。"
            "请像朋友发微信一样写一段简短自然的「回笼觉更新」（90~150字左右，列出合并后的在床起止、实际睡着、评分和各阶段分钟数，并点出相比今早初版多了多少分钟）。"
        )
        notify_title = "🌙 回笼觉睡眠更新"
    else:
        sys_prompt = (
            "你是用户的贴心私人助理，刚检测到手机端把昨晚睡眠记录同步到云端。"
            "请像朋友发微信一样写一段简洁自然、有人情味且数据精确的睡眠复盘（120~200字左右，列出在床起止、实际睡着、评分、各阶段分钟数，并点出一句与前几晚的对比亮点，不废话、不用表格）。"
        )
        notify_title = "🌙 昨晚睡眠同步复盘"

    msg = await _call_deepseek_text(sys_prompt, facts, max_tokens=360, temperature=0.35)
    if not msg:
        prefix = "回笼觉合并更新" if is_back_to_sleep_update else "昨晚睡眠记录刚刚同步到了"
        msg = (
            f"{prefix}（{today_str}，共 {rec_cnt} 条）：\n"
            f"- 在床：{bed_range}，约 {_fmt_hm(sess_min)}\n"
            f"- 实际睡着：{_fmt_hm(actual_min_f)}" + (f"，评分 {score}" if score is not None else "") + "\n"
            f"- 深睡 {deep_m or 0} 分 / 浅睡 {light_m or 0} 分 / REM {rem_m or 0} 分 / 清醒 {awake_m or 0} 分"
        )

    if force_preview:
        return {"status": "preview", "date": today_str, "message": msg, "facts": facts}

    new_meta = {
        "date": today_str,
        "end_ms": end_ms_i,
        "actual_min": int(round(actual_min_f)),
        "updates": 1 if is_back_to_sleep_update else 0,
    }
    _set_cfg("sleep_last_notified_date", today_str)
    _set_cfg("sleep_last_notified_meta", json.dumps(new_meta, ensure_ascii=False))
    if send_notify_fn is not None:
        await asyncio.to_thread(send_notify_fn, notify_title, msg)
    ev_key = f"sleep:{today_str}:upd1" if is_back_to_sleep_update else f"sleep:{today_str}"
    record_event(ev_key, "sleep", f"{bed_range} | 实际{_fmt_hm(actual_min_f)} | 评分{score}")
    return {
        "status": "updated" if is_back_to_sleep_update else "notified",
        "date": today_str,
        "reason": ready_reason,
        "message": msg,
    }


def _hhmm_to_minutes(hhmm: str) -> int | None:
    if not _TIME_RE.match(hhmm or ""):
        return None
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _fetch_open_todos_safe(get_todos_fn: Callable[[], Any] | None = None) -> list[dict[str, Any]]:
    if get_todos_fn is not None:
        try:
            res = get_todos_fn()
            if isinstance(res, list):
                return res
        except Exception:
            pass
    try:
        with hub_store._conn() as conn:
            rows = conn.execute(
                "SELECT id, content, due_hint FROM todos WHERE done = 0 ORDER BY id DESC LIMIT 15"
            ).fetchall()
            return [dict(r) for r in rows]
    except Exception:
        return []


def _pick_due_watch_items(now_dt: datetime, force_all: bool = False) -> list[dict[str, Any]]:
    today_str = now_dt.strftime("%Y-%m-%d")
    items = [it for it in list_watchlist(include_disabled=False) if force_all or it.get("last_checked_date") != today_str]
    if force_all or not items:
        return items[:4]
    hour = now_dt.hour
    if hour < 13:
        preferred = [it for it in items if it.get("category") == "school"]
    elif hour < 18:
        preferred = [it for it in items if it.get("category") in {"career", "tech"}]
    else:
        preferred = [it for it in items if it.get("category") == "health"] + [it for it in items if it.get("category") != "health"]
    return (preferred or items)[:2]


async def _gather_radar_signals(
    items: list[dict[str, Any]],
    today_str: str,
    fetch_health_fn: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    signals: list[dict[str, Any]] = []
    for it in items:
        wid = it["id"]
        category = str(it.get("category") or "").lower()
        query = str(it.get("query") or "")
        target_url = (it.get("target_url") or "").strip()

        if category == "health" or query.startswith("local:shealth"):
            ekey = f"health_daily:{today_str}"
            if fetch_health_fn is not None and not is_event_sent(ekey):
                try:
                    h_data = await fetch_health_fn({"days": 7})
                    raw_rows = (
                        h_data.get("daily_summaries")
                        or h_data.get("summaries")
                        or h_data.get("days")
                        if isinstance(h_data, dict)
                        else []
                    )
                    daily_7d: list[dict[str, Any]] = []
                    if isinstance(raw_rows, list):
                        for r in raw_rows[:7]:
                            if not isinstance(r, dict):
                                continue
                            sd = r.get("sleep_detail") if isinstance(r.get("sleep_detail"), dict) else {}
                            daily_7d.append(
                                {
                                    "local_date": r.get("local_date") or r.get("date"),
                                    "steps_total": r.get("steps_total"),
                                    "active_calories": r.get("active_calories"),
                                    "hr_avg": r.get("hr_avg"),
                                    "hr_min": r.get("hr_min"),
                                    "hr_max": r.get("hr_max"),
                                    "spo2_avg": r.get("spo2_avg"),
                                    "spo2_min": r.get("spo2_min"),
                                    "weight_kg": r.get("weight_kg"),
                                    "body_fat_pct": r.get("body_fat_pct"),
                                    "skeletal_muscle_kg": r.get("skeletal_muscle_kg"),
                                    "bed_start": sd.get("bed_start"),
                                    "bed_end": sd.get("bed_end"),
                                    "actual_sleep_min": sd.get("actual_sleep_min") if sd.get("actual_sleep_min") is not None else r.get("sleep_total_min"),
                                    "sleep_score": sd.get("sleep_score"),
                                    "deep_min": sd.get("deep_min") if sd.get("deep_min") is not None else r.get("sleep_deep_min"),
                                    "awake_min": sd.get("awake_min") if sd.get("awake_min") is not None else r.get("sleep_awake_min"),
                                }
                            )
                    ex_list = h_data.get("exercise_records") if isinstance(h_data, dict) and isinstance(h_data.get("exercise_records"), list) else []
                    signals.append(
                        {
                            "id": wid,
                            "title": it["title"],
                            "category": "health",
                            "event_key": ekey,
                            "daily_7d": daily_7d,
                            "exercise_recent": ex_list[:8],
                        }
                    )
                except Exception as exc:
                    logger.warning("Health radar fetch failed for %s: %s", wid, exc)
            with hub_store._conn() as conn:
                conn.execute("UPDATE proactive_watchlist SET last_checked_date = ? WHERE id = ?", (today_str, wid))
            continue

        hits: list[dict[str, str]] = []
        try:
            sr = await web_search({"query": query, "max_results": 4, "topic": "general", "days": 7})
            raw_list = sr.get("results") if isinstance(sr, dict) else []
            for r in (raw_list or [])[:4]:
                if not isinstance(r, dict):
                    continue
                url = str(r.get("url") or "").strip()
                if not url:
                    continue
                ekey = f"watch:{wid}:{url[:160]}"
                if is_event_sent(ekey):
                    continue
                hits.append(
                    {
                        "event_key": ekey,
                        "title": str(r.get("title") or "").strip()[:120],
                        "url": url,
                        "snippet": str(r.get("snippet") or "").strip()[:260],
                    }
                )
        except Exception as exc:
            logger.warning("Radar web_search failed for %s: %s", wid, exc)

        page_excerpt = ""
        if target_url:
            try:
                pg = await asyncio.wait_for(fetch_webpage({"url": target_url, "max_chars": 1800}), timeout=12.0)
                if isinstance(pg, dict) and pg.get("status") == "ok":
                    page_excerpt = str(pg.get("content") or "").strip()[:1200]
            except Exception as exc:
                logger.info("Radar target_url fetch skipped for %s: %s", target_url, exc)

        with hub_store._conn() as conn:
            conn.execute("UPDATE proactive_watchlist SET last_checked_date = ? WHERE id = ?", (today_str, wid))

        if hits or page_excerpt:
            signals.append(
                {
                    "id": wid,
                    "title": it["title"],
                    "category": it["category"],
                    "target_url": target_url,
                    "hits": hits,
                    "page_excerpt": page_excerpt,
                }
            )
    return signals


async def _evaluate_heartbeat(
    send_notify_fn: Callable[..., Any] | None,
    radar_signals: list[dict[str, Any]],
    todos: list[dict[str, Any]],
    notify_live: bool = True,
) -> dict[str, Any]:
    with hub_store._conn() as conn:
        pending_mails = [
            dict(r)
            for r in conn.execute(
                "SELECT msg_id, sender, subject, ai_summary, snippet, received_at, importance "
                "FROM mail_inbox WHERE notified = 0 AND importance IN ('high', 'medium') "
                "ORDER BY created_ts DESC LIMIT 6"
            ).fetchall()
        ]

    if not radar_signals and not pending_mails and not todos:
        return {"status": "silent", "reason": "no_signals"}

    profile = get_profile()
    now_str = hub_store.now_sh().strftime("%Y-%m-%d %H:%M")
    payload_desc = {
        "now": now_str,
        "pending_emails": pending_mails,
        "radar_signals": radar_signals,
        "open_todos": todos[:10],
    }
    sys_p = (
        "你是用户的主动思考型私人微信助理。你在后台刚醒来巡检了一圈用户的学校/职场/技术/身体健康关注雷达、新邮件与未完成待办。\n"
        "【核心铁律：宁缺毋滥】\n"
        "- 网页/邮件信号：只有真正新鲜、与用户画像强相关、有明确时效或实用价值（如学校毕业/图像采集/盲审/答辩新通知、签约公司/入职动态、高价值技术动态、未提醒的重要邮件或临期待办）才提醒。\n"
        "- 身体健康信号（category=health）：结合用户画像里的身体基线与目标（体重/体脂/内脏脂肪/肌肉控制等），重点盯连续晚睡或睡眠不足、步数与运动消耗偏低或达标进步、静息心率或夜间最低血氧异常波动（如<90%）、以及新同步的体重/体脂/肌肉变化。若有明显异常、不良趋势或值得鼓励的进步就自然提醒并给 1 句具体可执行建议；若全天平稳无新变化也可静默。\n"
        "- 如果都是泛泛旧新闻、广告、营销软文、或没有值得打扰的新进展，**必须返回 should_notify=false 保持静默**！\n"
        "- 严格只输出合法 JSON：\n"
        '{"should_notify": true/false, "event_keys": ["已采纳信号对应的event_key"], "title": "精简标题(<=16字)", "message": "像朋友发微信一样的自然提醒正文(带来源链接如有，<=380字)"}'
    )
    usr_p = f"用户画像：\n{profile or '（未填写）'}\n\n本次巡检新信号：\n{json.dumps(payload_desc, ensure_ascii=False)[:6000]}"
    raw = await _call_deepseek_text(sys_p, usr_p, max_tokens=550, temperature=0.2)
    parsed = _extract_json_obj(raw)
    if not parsed or not parsed.get("should_notify"):
        return {"status": "silent", "reason": "model_declined", "radar_count": len(radar_signals), "mail_count": len(pending_mails)}

    title = str(parsed.get("title") or "💡 主动提醒").strip()[:40]
    message = str(parsed.get("message") or "").strip()[:1000]
    keys = [str(k).strip() for k in (parsed.get("event_keys") or []) if str(k).strip()]
    if not message:
        return {"status": "silent", "reason": "empty_message"}

    if notify_live and send_notify_fn is not None:
        await asyncio.to_thread(send_notify_fn, title, message)
        for k in keys:
            record_event(k, "radar", title)
        if pending_mails:
            mids = [m["msg_id"] for m in pending_mails]
            with hub_store._conn() as conn:
                conn.executemany("UPDATE mail_inbox SET notified = 1 WHERE msg_id = ?", [(x,) for x in mids])
        return {"status": "notified", "title": title, "message": message, "event_keys": keys}

    return {"status": "preview", "title": title, "message": message, "event_keys": keys}


async def run_radar_now(
    send_notify_fn: Callable[..., Any] | None = None,
    fetch_health_fn: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
    get_todos_fn: Callable[[], Any] | None = None,
    notify_live: bool = False,
) -> dict[str, Any]:
    init_proactive_db()
    now_dt = hub_store.now_sh()
    today_str = now_dt.strftime("%Y-%m-%d")
    items = _pick_due_watch_items(now_dt, force_all=True)
    signals = await _gather_radar_signals(items, today_str, fetch_health_fn=fetch_health_fn)
    todos = _fetch_open_todos_safe(get_todos_fn)
    decision = await _evaluate_heartbeat(send_notify_fn, signals, todos, notify_live=notify_live)
    return {
        "status": "ok",
        "checked_items": [it["id"] for it in items],
        "signals_found": len(signals),
        "decision": decision,
    }


async def tick_proactive_brain(
    send_notify_fn: Callable[..., Any],
    fetch_health_fn: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
    get_todos_fn: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    async with _BRAIN_LOCK:
        init_proactive_db()
        cfg = get_config()
        if cfg.get("enabled", "1") != "1":
            return {"status": "paused"}

        out: dict[str, Any] = {}
        try:
            out["sleep"] = await check_sleep_arrival(fetch_health_fn, send_notify_fn, force_preview=False)
        except Exception as exc:
            logger.exception("check_sleep_arrival failed: %s", exc)
            out["sleep"] = {"status": "error", "detail": str(exc)}

        now_dt = hub_store.now_sh()
        today_str = now_dt.strftime("%Y-%m-%d")
        now_mins = now_dt.hour * 60 + now_dt.minute
        slots = [s.strip() for s in (cfg.get("heartbeat_slots") or "").split(",") if s.strip()]
        due_slot = ""
        for s in slots:
            sm = _hhmm_to_minutes(s)
            if sm is not None and 0 <= (now_mins - sm) < 25:
                marker = f"{today_str} {s}"
                if cfg.get("last_heartbeat_slot") != marker:
                    due_slot = marker
                    break

        if not due_slot:
            return {"status": "ok", **out, "heartbeat": "not_due"}

        _set_cfg("last_heartbeat_slot", due_slot)
        try:
            watch_items = _pick_due_watch_items(now_dt, force_all=False)
            signals = await _gather_radar_signals(watch_items, today_str, fetch_health_fn=fetch_health_fn) if watch_items else []
            todos = _fetch_open_todos_safe(get_todos_fn)
            out["heartbeat"] = await _evaluate_heartbeat(send_notify_fn, signals, todos, notify_live=True)
            out["checked_items"] = [it["id"] for it in watch_items]
        except Exception as exc:
            logger.exception("heartbeat failed: %s", exc)
            out["heartbeat"] = {"status": "error", "detail": str(exc)}
        return {"status": "ok", **out}
