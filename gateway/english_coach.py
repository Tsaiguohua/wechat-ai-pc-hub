from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable

import httpx

import hub_store
from web_tools import fetch_webpage, web_search

logger = logging.getLogger("english_coach")

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_TICK_LOCK = asyncio.Lock()

DEFAULT_CONFIG: dict[str, str] = {
    "enabled": "1",
    "start_date": "2026-12-16",
    "stage_override": "",
    "review_time": "13:30",
    "news_time": "18:30",
    "remind_time": "23:00",
    "last_review_date": "",
    "last_news_date": "",
    "last_remind_date": "",
    "cached_news_date": "",
    "cached_news_text": "",
}

WEEKLY_THEMES: dict[int, dict[str, Any]] = {
    0: {
        "key": "tech",
        "name": "科技 / AI / 数码",
        "show_tip": "YouTube 科技/数码开箱短视频（如 MKBHD、Dave2D 选 1 分钟片段）或《硅谷 Silicon Valley》生活对话片段",
        "queries": {
            1: "News in Levels artificial intelligence technology",
            2: "TechCrunch The Verge artificial intelligence gadget news",
            3: "Hacker News Reddit technology AI discussion",
        },
    },
    1: {
        "key": "comedy",
        "name": "生活喜剧 / 幽默日常",
        "show_tip": "《摩登家庭 Modern Family》或《老友记 Friends》或《咱们裸熊 We Bare Bears》（15 分钟英文字幕 + 1 分钟影子跟读）",
        "queries": {
            1: "News in Levels funny family everyday life story",
            2: "The Guardian lifestyle humor everyday life",
            3: "Reddit casual conversation funny life story",
        },
    },
    2: {
        "key": "business",
        "name": "商业 / 职场 / 效率",
        "show_tip": "职场高频对话片段（如《The Office》生活场景 / 效率博主 productivity vlog）",
        "queries": {
            1: "BBC Learning English 6 Minute English workplace time management",
            2: "BBC News business workplace productivity remote work",
            3: "Fast Company Harvard Business Review workplace career",
        },
    },
    3: {
        "key": "travel",
        "name": "旅行 / 美食 / 文化",
        "show_tip": "YouTube 旅行与街头美食 Vlog（如 Mark Wiens、Kara and Nate 选 1 分钟日常点餐/聊天跟读）",
        "queries": {
            1: "News in Levels travel food festival culture",
            2: "The Guardian travel food city guide culture",
            3: "Reddit travel food local experience tips",
        },
    },
    4: {
        "key": "anime",
        "name": "动漫 / 影视 / 流行文化",
        "show_tip": "英文配音日常番 / 动画电影（《咱们裸熊》《蜘蛛侠：纵横宇宙》或 YouTube 动漫解说 Vlog）",
        "queries": {
            1: "News in Levels movie animation festival culture",
            2: "IGN Polygon anime movie animation review",
            3: "Reddit anime movies popular series discussion",
        },
    },
    5: {
        "key": "freeplay",
        "name": "自由畅玩日",
        "show_tip": "自选喜欢的英文脱口秀 / 游戏实况 / 趣味播客（不设压力，看 15 分钟就算赢）",
        "queries": {
            1: "News in Levels science animals interesting story",
            2: "BBC Future The Verge interesting science story",
            3: "Reddit todayilearned interesting fact discussion",
        },
    },
    6: {
        "key": "sunday_review",
        "name": "周复盘日",
        "show_tip": "不看新剧！打开 Muse 用英文口语把本周学到的 2~3 个主题连贯复述 10 分钟",
        "queries": {},
    },
}

STAGE_INFO: dict[int, dict[str, str]] = {
    1: {
        "name": "第一阶段 · 破冰激活期（Day 1–60）",
        "focus": "分级短新闻（BBC Learning English / News in Levels）+ 不断链习惯 + 开口说 1~2 分钟",
    },
    2: {
        "name": "第二阶段 · 升级提速期（Day 61–120）",
        "focus": "真实简化媒体（BBC News / The Guardian / TechCrunch / The Verge）+ 观点表达",
    },
    3: {
        "name": "第三阶段 · 流利固化期（Day 121–180）",
        "focus": "原生英文媒体与社区（Reddit / 真实长文与播客）+ 英文日常化",
    },
}

STARTER_PHRASES: list[tuple[str, str]] = [
    ("keep the streak going", "保持连续不断链｜I just want to keep the streak going even on busy days."),
    ("take a quick breather", "稍微喘口气/休息一下｜Let's take a quick breather before diving back into the thesis."),
    ("ring a bell", "听起来耳熟｜That phrase rings a bell, let me try to use it in a sentence."),
    ("get the hang of it", "摸到门道/上手｜Shadowing feels tricky at first, but you'll get the hang of it soon."),
]


def init_english_db() -> None:
    with hub_store._conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS english_checkins (
                user_id TEXT NOT NULL,
                checkin_date TEXT NOT NULL,
                mode TEXT NOT NULL,
                minutes INTEGER NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (user_id, checkin_date)
            );
            CREATE INDEX IF NOT EXISTS idx_eng_chk_user_date
                ON english_checkins(user_id, checkin_date DESC);

            CREATE TABLE IF NOT EXISTS english_config (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        for k, v in DEFAULT_CONFIG.items():
            conn.execute(
                "INSERT OR IGNORE INTO english_config (key, value) VALUES (?, ?)",
                (k, v),
            )


def get_config() -> dict[str, str]:
    init_english_db()
    cfg = dict(DEFAULT_CONFIG)
    with hub_store._conn() as conn:
        rows = conn.execute("SELECT key, value FROM english_config").fetchall()
    for r in rows:
        cfg[r["key"]] = r["value"]
    return cfg


def _set_cfg_value(key: str, value: str) -> None:
    with hub_store._conn() as conn:
        conn.execute(
            """
            INSERT INTO english_config (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )


def set_config(updates: dict[str, Any]) -> dict[str, Any]:
    init_english_db()
    applied: dict[str, str] = {}
    errors: list[str] = []

    for key in ("review_time", "news_time", "remind_time"):
        if key in updates and updates[key] is not None:
            val = str(updates[key]).strip()
            if not _TIME_RE.match(val):
                errors.append(f"{key} 格式须为 HH:MM（24小时制，如 23:00）")
            else:
                _set_cfg_value(key, val)
                applied[key] = val

    if "enabled" in updates and updates["enabled"] is not None:
        raw_en = str(updates["enabled"]).strip().lower()
        val = "1" if raw_en in {"1", "true", "yes", "on", "开启", "启用"} else "0"
        _set_cfg_value("enabled", val)
        applied["enabled"] = val

    if "stage_override" in updates and updates["stage_override"] is not None:
        val = str(updates["stage_override"]).strip()
        if val in {"", "auto", "0", "自动"}:
            val = ""
        if val not in {"", "1", "2", "3"}:
            errors.append("stage_override 仅支持 auto/空 或 1/2/3")
        else:
            _set_cfg_value("stage_override", val)
            applied["stage_override"] = val

    if "start_date" in updates and updates["start_date"] is not None:
        val = str(updates["start_date"]).strip()
        if not _DATE_RE.match(val):
            errors.append("start_date 格式须为 YYYY-MM-DD")
        else:
            _set_cfg_value("start_date", val)
            applied["start_date"] = val

    if errors and not applied:
        return {"status": "error", "detail": "; ".join(errors)}
    res: dict[str, Any] = {"status": "ok", "updated": applied, "config": get_config()}
    if errors:
        res["warnings"] = errors
    return res


def get_day_and_stage(dt: datetime | None = None) -> tuple[int, int, str, str]:
    cfg = get_config()
    now_dt = dt or hub_store.now_sh()
    start_str = cfg.get("start_date", "2026-12-16")
    try:
        start_d = datetime.strptime(start_str, "%Y-%m-%d").date()
    except ValueError:
        start_d = now_dt.date()
    day_num = max(1, (now_dt.date() - start_d).days + 1)

    override = (cfg.get("stage_override") or "").strip()
    if override in {"1", "2", "3"}:
        stage = int(override)
    elif day_num <= 60:
        stage = 1
    elif day_num <= 120:
        stage = 2
    else:
        stage = 3

    info = STAGE_INFO[stage]
    return day_num, stage, info["name"], info["focus"]


def _calc_streak(dates_desc: list[str], today_d) -> int:
    if not dates_desc:
        return 0
    date_set = set(dates_desc)
    cur = today_d if today_d.strftime("%Y-%m-%d") in date_set else (today_d - timedelta(days=1))
    streak = 0
    while cur.strftime("%Y-%m-%d") in date_set:
        streak += 1
        cur -= timedelta(days=1)
    return streak


def record_checkin(
    user_id: str,
    mode: str = "full",
    minutes: int | None = None,
    note: str = "",
    checkin_date: str | None = None,
) -> dict[str, Any]:
    init_english_db()
    now_dt = hub_store.now_sh()
    cdate = (checkin_date or now_dt.strftime("%Y-%m-%d")).strip()
    uid = (user_id or "").strip() or "default"

    clean_mode = (mode or "full").strip().lower()
    if clean_mode not in {"full", "fallback", "custom"}:
        clean_mode = "custom"

    if minutes is None:
        mins = 70 if clean_mode == "full" else (15 if clean_mode == "fallback" else 30)
    else:
        mins = max(1, min(600, int(minutes)))

    if clean_mode == "custom" and mins >= 60:
        clean_mode = "full"

    now_ts = int(time.time())
    upgraded = False
    clean_note = (note or "").strip()[:300]

    with hub_store._conn() as conn:
        existing = conn.execute(
            "SELECT mode, minutes, note FROM english_checkins WHERE user_id = ? AND checkin_date = ?",
            (uid, cdate),
        ).fetchone()
        if existing:
            old_mode = existing["mode"]
            old_mins = int(existing["minutes"])
            old_note = existing["note"] or ""
            final_mins = max(old_mins, mins)
            if old_mode == "full":
                final_mode = "full"
            elif clean_mode == "full":
                final_mode = "full"
                upgraded = True
            elif old_mode == "fallback" and clean_mode == "custom" and final_mins >= 60:
                final_mode = "full"
                upgraded = True
            elif old_mode == "fallback" and clean_mode == "custom":
                final_mode = "custom"
            else:
                final_mode = old_mode if old_mins >= mins else clean_mode
            merged_note = clean_note or old_note
            conn.execute(
                """
                UPDATE english_checkins
                SET mode = ?, minutes = ?, note = ?, updated_at = ?
                WHERE user_id = ? AND checkin_date = ?
                """,
                (final_mode, final_mins, merged_note, now_ts, uid, cdate),
            )
            saved_mode, saved_mins = final_mode, final_mins
        else:
            conn.execute(
                """
                INSERT INTO english_checkins (user_id, checkin_date, mode, minutes, note, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (uid, cdate, clean_mode, mins, clean_note, now_ts),
            )
            saved_mode, saved_mins = clean_mode, mins

        rows = conn.execute(
            "SELECT checkin_date, mode, minutes FROM english_checkins WHERE user_id = ? ORDER BY checkin_date DESC",
            (uid,),
        ).fetchall()

    dates = [r["checkin_date"] for r in rows]
    streak = _calc_streak(dates, now_dt.date())
    total_mins = sum(int(r["minutes"]) for r in rows)
    day_num, stage, stage_name, _ = get_day_and_stage(now_dt)

    return {
        "status": "ok",
        "checkin_date": cdate,
        "mode": saved_mode,
        "minutes": saved_mins,
        "upgraded": upgraded,
        "already_checked": existing is not None,
        "streak": streak,
        "total_days": len(rows),
        "total_hours": round(total_mins / 60.0, 1),
        "day_num": day_num,
        "stage": stage,
        "stage_name": stage_name,
    }


def has_checkin_on_date(checkin_date: str, user_id: str | None = None) -> bool:
    init_english_db()
    with hub_store._conn() as conn:
        if user_id:
            row = conn.execute(
                "SELECT 1 FROM english_checkins WHERE checkin_date = ? AND user_id = ? LIMIT 1",
                (checkin_date, user_id),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT 1 FROM english_checkins WHERE checkin_date = ? LIMIT 1",
                (checkin_date,),
            ).fetchone()
    return row is not None


def get_progress_report(user_id: str) -> dict[str, Any]:
    init_english_db()
    now_dt = hub_store.now_sh()
    today_str = now_dt.strftime("%Y-%m-%d")
    uid = (user_id or "").strip() or "default"

    with hub_store._conn() as conn:
        rows = conn.execute(
            "SELECT checkin_date, mode, minutes, note FROM english_checkins WHERE user_id = ? ORDER BY checkin_date DESC",
            (uid,),
        ).fetchall()

    dates = [r["checkin_date"] for r in rows]
    streak = _calc_streak(dates, now_dt.date())
    total_days = len(rows)
    full_days = sum(1 for r in rows if r["mode"] == "full")
    fallback_days = sum(1 for r in rows if r["mode"] == "fallback")
    total_mins = sum(int(r["minutes"]) for r in rows)
    total_hours = round(total_mins / 60.0, 1)
    today_row = next((r for r in rows if r["checkin_date"] == today_str), None)

    day_num, stage, stage_name, stage_focus = get_day_and_stage(now_dt)
    cfg = get_config()
    theme = WEEKLY_THEMES[now_dt.weekday()]["name"]

    today_status = (
        f"已完成（{'完整版' if today_row['mode'] == 'full' else ('保底版' if today_row['mode'] == 'fallback' else '自定义')} {today_row['minutes']} 分钟）"
        if today_row
        else "未打卡（回复「英语打卡」70分钟 或「英语保底」15分钟）"
    )
    enabled_txt = "已开启" if cfg.get("enabled", "1") == "1" else "已暂停"

    summary_text = (
        f"【180 天英语计划 · 进度总览】\n"
        f"• 当前进度：第 {min(day_num, 180)} / 180 天（{stage_name}）\n"
        f"• 今日主题：{theme}\n"
        f"• 今日状态：{today_status}\n"
        f"• 连续不断链：{streak} 天｜累计打卡：{total_days} 天（完整 {full_days} / 保底 {fallback_days}）\n"
        f"• 累计输入输出：{total_hours} / 200 小时（{total_mins} 分钟）\n"
        f"• 阶段重心：{stage_focus}\n"
        f"• 自动推送：{enabled_txt}（{cfg['review_time']} 艾宾浩斯复习｜{cfg['news_time']} 每日语料｜{cfg['remind_time']} 断链提醒）"
    )

    return {
        "status": "ok",
        "day_num": day_num,
        "stage": stage,
        "stage_name": stage_name,
        "today_checked": today_row is not None,
        "today_mode": today_row["mode"] if today_row else "",
        "streak": streak,
        "total_days": total_days,
        "full_days": full_days,
        "fallback_days": fallback_days,
        "total_minutes": total_mins,
        "total_hours": total_hours,
        "config": {
            "enabled": cfg.get("enabled", "1"),
            "start_date": cfg.get("start_date", "2026-12-16"),
            "stage_override": cfg.get("stage_override", ""),
            "review_time": cfg.get("review_time", "13:30"),
            "news_time": cfg.get("news_time", "18:30"),
            "remind_time": cfg.get("remind_time", "23:00"),
        },
        "summary_text": summary_text,
    }


def _extract_memo_list(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [x for x in raw if isinstance(x, dict)]
    if isinstance(raw, dict):
        for key in ("items", "memos", "data"):
            val = raw.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


def _parse_memo_date(item: dict[str, Any], now_dt: datetime):
    for field in ("created_at", "createdAt", "updated_at", "date"):
        val = item.get(field)
        if not val:
            continue
        if isinstance(val, (int, float)):
            try:
                return datetime.fromtimestamp(float(val), tz=hub_store.TZ_SH).date()
            except Exception:
                continue
        s = str(val).strip()
        m = re.match(r"^(\d{4}-\d{2}-\d{2})", s)
        if m:
            try:
                return datetime.strptime(m.group(1), "%Y-%m-%d").date()
            except ValueError:
                pass
    return now_dt.date()


def _is_english_memo(item: dict[str, Any]) -> bool:
    tags = item.get("tags") or []
    if isinstance(tags, list):
        for t in tags:
            clean_t = str(t).strip().lstrip("#").lower()
            if clean_t in {"英语", "english", "口语"}:
                return True
    content = str(item.get("content") or "").lower()
    return "#英语" in content or "#english" in content


async def _fetch_english_memos(
    call_blog_kb_fn: Callable[..., Awaitable[dict[str, Any]]],
) -> list[dict[str, Any]]:
    try:
        resp = await call_blog_kb_fn("GET", "/api/kb/memos", write=False, params={"status": "all", "limit": 100})
    except Exception as exc:
        logger.warning("Fetch english memos failed: %s", exc)
        return []
    return [m for m in _extract_memo_list(resp) if _is_english_memo(m)]


async def build_ebbinghaus_review(
    call_blog_kb_fn: Callable[..., Awaitable[dict[str, Any]]],
    dt: datetime | None = None,
) -> dict[str, Any]:
    now_dt = dt or hub_store.now_sh()
    today_d = now_dt.date()
    day_num, stage, stage_name, _ = get_day_and_stage(now_dt)
    memos = await _fetch_english_memos(call_blog_kb_fn)

    milestones = [1, 3, 7, 15, 30]
    if not memos:
        starter_lines = "\n".join(f"{idx}. **{p}**\n   {desc}" for idx, (p, desc) in enumerate(STARTER_PHRASES[:3], 1))
        text = (
            f"☀️ 13:30 艾宾浩斯复习卡（Day {day_num}/180｜{stage_name}）\n\n"
            f"你的知识库 /memos/ 里还没有 `#英语` 词条，今天先用这 3 个高频开口热身表达起步：\n\n"
            f"{starter_lines}\n\n"
            f"💡 晚上和 Muse 口语对练或看新闻攒到地道表达后，微信直接发：\n"
            f"「随手记 #英语 刚才用到的句型或纠错」\n"
            f"系统就会按 1 / 3 / 7 / 15 / 30 天间隔自动抓回来帮你温习！"
        )
        return {"status": "ok", "source": "starter", "count": 0, "text": text}

    scored: list[tuple[int, int, dict[str, Any]]] = []
    for m in memos:
        md = _parse_memo_date(m, now_dt)
        age = max(0, (today_d - md).days)
        exact = age in milestones
        nearest_dist = min(abs(age - ms) for ms in milestones)
        priority = 0 if exact else (1 + nearest_dist)
        scored.append((priority, -age, m))

    scored.sort(key=lambda x: (x[0], x[1]))
    picked = scored[:3]

    lines: list[str] = []
    for idx, (_prio, neg_age, m) in enumerate(picked, 1):
        age = -neg_age
        badge = f"正好第 {age} 天" if age in milestones else f"{age} 天前"
        body = re.sub(r"\s+", " ", str(m.get("content") or "")).strip()
        if len(body) > 150:
            body = body[:148] + "…"
        lines.append(f"{idx}. [{badge}] {body}")

    text = (
        f"☀️ 13:30 艾宾浩斯复习卡（Day {day_num}/180｜共沉淀 {len(memos)} 条 `#英语` 笔记）\n\n"
        + "\n\n".join(lines)
        + "\n\n🗣️ 30 秒激活：选上面 1 句大声念两遍并临场造一个今天能用的句子，晚上直接拿去跟 Muse 对话！"
    )
    return {"status": "ok", "source": "memos", "count": len(picked), "total_memos": len(memos), "text": text}


async def _call_deepseek_plain(prompt: str, max_tokens: int = 900, temperature: float = 0.4) -> str:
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
                        {
                            "role": "system",
                            "content": "你是严谨贴心的个人英语教练，专为微信纯文字阅读输出排版清爽、克制实用、地道口语化的学习卡片。不要输出多余寒暄或 Markdown 表格。",
                        },
                        {"role": "user", "content": prompt},
                    ],
                    "max_tokens": max_tokens,
                    "temperature": temperature,
                },
            )
        if r.status_code != 200:
            logger.warning("DeepSeek english_coach status=%s body=%s", r.status_code, r.text[:200])
            return ""
        return ((r.json().get("choices") or [{}])[0].get("message") or {}).get("content", "").strip()
    except Exception as exc:
        logger.warning("DeepSeek english_coach call failed: %s", exc)
        return ""


async def build_daily_news_pack(
    call_blog_kb_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    dt: datetime | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    init_english_db()
    now_dt = dt or hub_store.now_sh()
    today_str = now_dt.strftime("%Y-%m-%d")
    cfg = get_config()

    if not force_refresh and cfg.get("cached_news_date") == today_str and cfg.get("cached_news_text"):
        return {"status": "ok", "cached": True, "date": today_str, "text": cfg["cached_news_text"]}

    day_num, stage, stage_name, stage_focus = get_day_and_stage(now_dt)
    wd = now_dt.weekday()
    theme = WEEKLY_THEMES[wd]

    if wd == 6:
        memos = await _fetch_english_memos(call_blog_kb_fn) if call_blog_kb_fn else []
        recent_items = [re.sub(r"\s+", " ", str(m.get("content") or ""))[:140] for m in memos[:8]]
        memos_block = "\n".join(f"- {x}" for x in recent_items) if recent_items else "（本周暂未写入 `#英语` 笔记，可根据本周六大主题自由发挥）"
        prompt = (
            f"今天是 180 天英语计划第 {day_num} 天（{stage_name}），星期日【周复盘日】。\n"
            f"用户最近在知识库保存的 `#英语` 笔记如下：\n{memos_block}\n\n"
            f"请生成今日微信卡片（纯文本分段，不要表格）：\n"
            f"1. 用简短一句话鼓励不断链进入周末复盘；\n"
            f"2. 为今晚 **Muse 语音口语复盘** 整理 3 个连贯讨论话题（覆盖科技/AI、生活趣事、职场或文化，每个给 1 个英文开场问句）；\n"
            f"3. 挑 4 个本周高复现口语词组（附中文释义 + 1 句自然例句）；\n"
            f"4. 给出 15 分钟保底方案（只选 1 个话题跟 Muse 聊 10 分钟 + 发「英语保底」打卡）。"
        )
        generated = await _call_deepseek_plain(prompt, max_tokens=850, temperature=0.45)
        if not generated:
            generated = (
                f"• 今晚 Muse 复盘 3 话题：\n"
                f"  1) What tech gadget or AI feature actually saved you time this week?\n"
                f"  2) Tell a small funny moment from your thesis or daily routine.\n"
                f"  3) Recommend one dish, show, or anime scene as if talking to a friend.\n"
                f"• 高频口语热身词组：keep the streak going / get the hang of it / ring a bell / wrap up the week\n"
                f"• 15 分钟保底：只聊第 1 个话题 10 分钟，说完发「英语保底」。"
            )
        pack_text = (
            f"🌆 {cfg.get('news_time', '18:30')} 每日英语任务卡（Day {day_num}/180｜周日·{theme['name']}）\n"
            f"📌 {stage_name}\n\n{generated}\n\n"
            f"✅ 完成后直接回复「英语打卡」（70分钟）或「英语保底」（15分钟）记入不断链记录！"
        )
        _set_cfg_value("cached_news_date", today_str)
        _set_cfg_value("cached_news_text", pack_text)
        return {"status": "ok", "cached": False, "date": today_str, "theme": theme["name"], "text": pack_text}

    # 周一到周六：真实联网检索 1 篇适配难度与主题的英文文章 + 看剧建议 + 4 词组 + 2 讨论题
    query = theme["queries"].get(stage, theme["queries"][1])
    search_res = await web_search({"query": query, "max_results": 6, "topic": "general" if stage == 1 or wd == 5 else "news", "days": 30})
    results = search_res.get("results") if isinstance(search_res, dict) else []
    _skip_domains = ("tavily.com/", "indeed.com/", "ziprecruiter.com/", "glassdoor.com/", "linkedin.com/jobs")
    results = [
        r for r in (results or [])
        if isinstance(r, dict)
        and r.get("url")
        and not any(d in str(r.get("url")).lower() for d in _skip_domains)
    ]

    chosen_url = ""
    chosen_title = ""
    raw_excerpt = ""
    if results:
        best = results[0]
        chosen_url = str(best.get("url") or "").strip()
        chosen_title = str(best.get("title") or "").strip()
        raw_excerpt = str(best.get("snippet") or "").strip()
        if chosen_url:
            try:
                page = await fetch_webpage({"url": chosen_url, "max_chars": 2600})
                if isinstance(page, dict) and page.get("status") == "ok" and len(str(page.get("content") or "")) > 250:
                    raw_excerpt = str(page["content"])[:2200]
            except Exception as exc:
                logger.info("fetch_webpage fallback to snippet for %s: %s", chosen_url, exc)

    url_note = f"真实原文链接：{chosen_url}\n原文标题：{chosen_title}\n抓取内容节选：\n{raw_excerpt}" if chosen_url else "（本次联网未抓到单篇链接，请按该主题与阶段推荐 1 个真实知名栏目并给 1 段 ~130 词分级英文短文供直读）"

    prompt = (
        f"请为大学生/研究生写毕业论文期间的每日英语三步闭环任务，生成今晚微信推送卡片。\n"
        f"- 进度：Day {day_num}/180，{stage_name}（重心：{stage_focus}）\n"
        f"- 今日主题：{theme['name']}\n"
        f"- 看剧/视频搭配参考：{theme['show_tip']}\n"
        f"- 联网素材：\n{url_note}\n\n"
        f"请严格按下面 5 个小节输出（总字数约 450~650 中文字，纯文本美观分段，禁用 Markdown 表格，不要杜撰未出现的链接）：\n"
        f"1) 📖 英文新闻阅读（20分钟）：给出标题、原文链接（如有，原样保留），2句中文导读，以及 120~160 词英文精选导读/摘录（难度严格贴合 Stage {stage}，方便用户直接在微信盲读，不用查字典）。\n"
        f"2) 🎬 看剧/视频+影子跟读（25分钟）：结合今日主题给 1 个具体 15+10 分钟做法。\n"
        f"3) 🗣️ 4个地道口语词组：从文章/主题挑 4 个日常最常用词组，每条格式：`英文词组` — 中文意思｜自然口语例句。\n"
        f"4) 🎙️ 今晚去 Muse 口语对练的 2 个开放讨论题：英文提问（括号附简短中文提示），方便用户直接开口跟 Muse 聊。\n"
        f"5) 🛡️ 15分钟保底版：累了时怎么最省力完成今日不断链。"
    )

    generated = await _call_deepseek_plain(prompt, max_tokens=950, temperature=0.4)
    if not generated:
        fallback_excerpt = raw_excerpt[:350] or "Read one short story in your interest area and summarize the main idea out loud in simple words."
        generated = (
            f"1) 📖 英文新闻阅读（20分钟）\n"
            f"标题：{chosen_title or theme['name']}\n"
            + (f"链接：{chosen_url}\n" if chosen_url else "")
            + f"英文节选：{fallback_excerpt}\n\n"
            f"2) 🎬 看剧/视频+跟读（25分钟）\n{theme['show_tip']}\n\n"
            f"3) 🗣️ 4个高频口语热身词组\n"
            + "\n".join(f"• {p} — {d}" for p, d in STARTER_PHRASES)
            + "\n\n4) 🎙️ 去 Muse 聊这 2 个问题\n"
            f"• What surprised you most about this topic today?\n"
            f"• How would you explain it to a friend in 3 simple sentences?\n\n"
            f"5) 🛡️ 15分钟保底版：直接跟 Muse 用英文聊 10 分钟上面第 1 题 + 读完摘要即可。"
        )

    pack_text = (
        f"🌆 {cfg.get('news_time', '18:30')} 每日英语闭环卡（Day {day_num}/180｜{theme['name']}）\n"
        f"📌 {stage_name}\n\n"
        f"{generated}\n\n"
        f"💡 遇好句可发「随手记 #英语 句子」沉淀，练完回复「英语打卡」或「英语保底」！"
    )
    _set_cfg_value("cached_news_date", today_str)
    _set_cfg_value("cached_news_text", pack_text)
    return {
        "status": "ok",
        "cached": False,
        "date": today_str,
        "theme": theme["name"],
        "stage": stage,
        "url": chosen_url,
        "text": pack_text,
    }


def _hhmm_to_minutes(hhmm: str) -> int | None:
    if not _TIME_RE.match(hhmm or ""):
        return None
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _is_due_slot(now_dt: datetime, target_hhmm: str, last_sent_date: str) -> bool:
    today_str = now_dt.strftime("%Y-%m-%d")
    if last_sent_date == today_str:
        return False
    target_mins = _hhmm_to_minutes(target_hhmm)
    if target_mins is None:
        return False
    now_mins = now_dt.hour * 60 + now_dt.minute
    return 0 <= (now_mins - target_mins) < 30


async def tick_english_schedules(
    send_notify_fn: Callable[..., Any],
    call_blog_kb_fn: Callable[..., Awaitable[dict[str, Any]]],
    target_user: str | None = None,
) -> dict[str, Any]:
    async with _TICK_LOCK:
        init_english_db()
        cfg = get_config()
        if cfg.get("enabled", "1") != "1":
            return {"status": "paused"}

        now_dt = hub_store.now_sh()
        today_str = now_dt.strftime("%Y-%m-%d")
        fired: list[str] = []

        # 1) 13:30 艾宾浩斯复习卡
        if _is_due_slot(now_dt, cfg.get("review_time", "13:30"), cfg.get("last_review_date", "")):
            _set_cfg_value("last_review_date", today_str)
            try:
                res = await build_ebbinghaus_review(call_blog_kb_fn, dt=now_dt)
                await asyncio.to_thread(
                    send_notify_fn,
                    "📖 午后英语艾宾浩斯复习",
                    res["text"],
                    target_user,
                )
                fired.append("review")
            except Exception as exc:
                logger.exception("English review push failed: %s", exc)

        # 2) 18:30 每日主题新闻 + 看剧 + 4词组 + 2题
        if _is_due_slot(now_dt, cfg.get("news_time", "18:30"), cfg.get("last_news_date", "")):
            _set_cfg_value("last_news_date", today_str)
            try:
                res = await build_daily_news_pack(call_blog_kb_fn=call_blog_kb_fn, dt=now_dt, force_refresh=False)
                await asyncio.to_thread(
                    send_notify_fn,
                    "🌆 今晚英语三步闭环语料",
                    res["text"],
                    target_user,
                )
                fired.append("news")
            except Exception as exc:
                logger.exception("English news push failed: %s", exc)

        # 3) 23:00 不断链保底提醒（仅当天尚未打卡时触发）
        if _is_due_slot(now_dt, cfg.get("remind_time", "23:00"), cfg.get("last_remind_date", "")):
            _set_cfg_value("last_remind_date", today_str)
            try:
                if not has_checkin_on_date(today_str):
                    day_num, stage, _, _ = get_day_and_stage(now_dt)
                    msg = (
                        f"🌙 23:00 英语不断链提醒（Day {day_num}/180｜Stage {stage}）\n\n"
                        f"检测到你今天还没打卡哦～写论文/忙完一天辛苦了，今天如果没精力走 70 分钟完整版，"
                        f"强烈建议现在花 **15 分钟保底版**：\n"
                        f"1. 随便读完今晚短文摘要，或\n"
                        f"2. 打开 Muse 用英文随便聊 10 分钟今天发生的事。\n\n"
                        f"不断链比完美重要 10 倍！完成后回复「英语保底」或「英语打卡」即可记录。"
                    )
                    await asyncio.to_thread(send_notify_fn, "🌙 英语不断链保底提醒", msg, target_user)
                    fired.append("remind")
                else:
                    fired.append("remind_skipped_already_checked")
            except Exception as exc:
                logger.exception("English remind push failed: %s", exc)

        return {"status": "ok", "fired": fired}
