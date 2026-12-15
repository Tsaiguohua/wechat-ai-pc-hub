"""个人微信官方 ClawBot (iLink 智联协议) 并行通道：长轮询、正在输入状态、清爽排版输出。"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import random
import re
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

logger = logging.getLogger("ilink_channel")

DEFAULT_ILINK_BASE_URL = "https://ilinkai.weixin.qq.com"
DEFAULT_ILINK_AUTH_FILE = "/var/lib/muse-pc-gateway/ilink_auth.json"

_TYPING_TICKET_CACHE: dict[str, tuple[str, float]] = {}
_SEEN_IDS: deque[str] = deque(maxlen=500)
_RUNTIME_STATE: dict[str, Any] = {
    "poll_running": False,
    "last_error": "",
    "last_poll_ts": 0.0,
    "login_pending": False,
    "last_qrcode": "",
    "last_qrcode_url": "",
}


def get_auth_path() -> Path:
    return Path(os.getenv("ILINK_AUTH_FILE", DEFAULT_ILINK_AUTH_FILE))


def get_base_url() -> str:
    return os.getenv("ILINK_BASE_URL", DEFAULT_ILINK_BASE_URL).strip().rstrip("/")


def load_auth() -> dict[str, Any]:
    env_tok = os.getenv("ILINK_BOT_TOKEN", "").strip()
    if env_tok:
        return {
            "bot_token": env_tok,
            "ilink_bot_id": os.getenv("ILINK_BOT_ID", "").strip(),
            "base_url": get_base_url(),
            "get_updates_buf": "",
        }
    p = get_auth_path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_auth(data: dict[str, Any]) -> None:
    p = get_auth_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    data["updated_at"] = time.time()
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def get_status() -> dict[str, Any]:
    auth = load_auth()
    return {
        "bound": bool(auth.get("bot_token")),
        "ilink_bot_id": auth.get("ilink_bot_id", ""),
        "base_url": auth.get("base_url") or get_base_url(),
        "poll_running": _RUNTIME_STATE["poll_running"],
        "login_pending": _RUNTIME_STATE["login_pending"],
        "last_error": _RUNTIME_STATE["last_error"],
    }


def _build_headers(bot_token: str = "") -> dict[str, str]:
    uin_str = str(random.randint(100000, 2147483647))
    h = {
        "Content-Type": "application/json; charset=utf-8",
        "X-WECHAT-UIN": base64.b64encode(uin_str.encode("ascii")).decode("ascii"),
    }
    if bot_token:
        h["AuthorizationType"] = "ilink_bot_token"
        h["Authorization"] = f"Bearer {bot_token}"
    return h


def format_wechat_pretty(text: str) -> str:
    """将 AI 输出的 Markdown 整理成在微信手机端更易读的清爽排版。"""
    if not text:
        return ""
    lines = text.splitlines()
    out: list[str] = []
    in_code = False

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            if not in_code:
                lang = stripped[3:].strip()
                out.append(f"┌── {lang or '代码'} ──")
                in_code = True
            else:
                out.append("└────────")
                in_code = False
            continue

        if in_code:
            out.append(f"│ {line}")
            continue

        # 标题替换成视觉引导块
        m_h = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if m_h:
            title = re.sub(r"\*\*(.+?)\*\*", r"\1", m_h.group(2)).strip()
            out.append(f"\n▌ {title}")
            continue

        # 列表圆点与粗体清理（去掉刺眼的成对双星号）
        cleaned = re.sub(r"\*\*(.+?)\*\*", r"「\1」", line)
        cleaned = re.sub(r"^(\s*)[-*]\s+", r"\1• ", cleaned)
        cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned)
        out.append(cleaned)

    if in_code:
        out.append("└────────")
    res = "\n".join(out).strip()
    res = re.sub(r"\n{3,}", "\n\n", res)
    return res


def _split_chunks_chars(text: str, max_chars: int = 1800) -> list[str]:
    if len(text) <= max_chars:
        return [text]
    chunks: list[str] = []
    buf = ""
    for line in text.splitlines(keepends=True):
        if len(line) > max_chars:
            if buf:
                chunks.append(buf.rstrip())
                buf = ""
            for i in range(0, len(line), max_chars):
                chunks.append(line[i : i + max_chars])
            continue
        if len(buf) + len(line) > max_chars:
            chunks.append(buf.rstrip())
            buf = line
        else:
            buf += line
    if buf.strip():
        chunks.append(buf.rstrip())
    return chunks or [text[:max_chars]]


async def start_qr_login() -> dict[str, Any]:
    base_url = get_base_url()
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(f"{base_url}/ilink/bot/get_bot_qrcode", params={"bot_type": 3})
        resp.raise_for_status()
        data = resp.json()
    _RUNTIME_STATE["last_qrcode"] = data.get("qrcode", "")
    _RUNTIME_STATE["last_qrcode_url"] = data.get("qrcode_img_content", "")
    return data


async def poll_qr_status_once(qrcode: str) -> dict[str, Any]:
    base_url = get_base_url()
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.get(f"{base_url}/ilink/bot/get_qrcode_status", params={"qrcode": qrcode})
        resp.raise_for_status()
        data = resp.json()
    if data.get("status") == "confirmed" and data.get("bot_token"):
        save_auth(
            {
                "bot_token": data["bot_token"],
                "ilink_bot_id": data.get("ilink_bot_id", ""),
                "ilink_user_id": data.get("ilink_user_id", ""),
                "base_url": (data.get("baseurl") or base_url).rstrip("/"),
                "get_updates_buf": "",
            }
        )
        _RUNTIME_STATE["last_error"] = ""
    return data


async def wait_and_bind_qr(qrcode: str, timeout_sec: int = 180) -> None:
    _RUNTIME_STATE["login_pending"] = True
    deadline = time.time() + timeout_sec
    try:
        while time.time() < deadline:
            try:
                st = await poll_qr_status_once(qrcode)
                status = st.get("status", "")
                if status == "confirmed":
                    logger.info("iLink ClawBot bound successfully: %s", st.get("ilink_bot_id"))
                    return
                if status == "expired":
                    logger.info("iLink QR code expired")
                    return
            except Exception as exc:
                logger.warning("iLink QR poll error: %s", exc)
            await asyncio.sleep(2.5)
    finally:
        _RUNTIME_STATE["login_pending"] = False


async def _get_typing_ticket(
    client: httpx.AsyncClient,
    base_url: str,
    headers: dict[str, str],
    ilink_user_id: str,
    context_token: str = "",
) -> str:
    now = time.time()
    cached = _TYPING_TICKET_CACHE.get(ilink_user_id)
    if cached and now - cached[1] < 21600:
        return cached[0]
    try:
        body: dict[str, Any] = {"ilink_user_id": ilink_user_id, "base_info": {"channel_version": "1.0.0"}}
        if context_token:
            body["context_token"] = context_token
        r = await client.post(f"{base_url}/ilink/bot/getconfig", headers=headers, json=body, timeout=8.0)
        data = r.json()
        ticket = (data.get("typing_ticket") or "").strip()
        if ticket:
            _TYPING_TICKET_CACHE[ilink_user_id] = (ticket, now)
        return ticket
    except Exception:
        return ""


async def _send_typing(
    client: httpx.AsyncClient,
    base_url: str,
    headers: dict[str, str],
    ilink_user_id: str,
    ticket: str,
    status: int,
) -> None:
    if not ticket:
        return
    try:
        await client.post(
            f"{base_url}/ilink/bot/sendtyping",
            headers=headers,
            json={
                "ilink_user_id": ilink_user_id,
                "typing_ticket": ticket,
                "status": status,
                "base_info": {"channel_version": "1.0.0"},
            },
            timeout=6.0,
        )
    except Exception:
        pass


async def send_ilink_text(
    client: httpx.AsyncClient,
    base_url: str,
    bot_token: str,
    to_user_id: str,
    context_token: str,
    text: str,
) -> None:
    headers = _build_headers(bot_token)
    pretty = format_wechat_pretty(text)
    for chunk in _split_chunks_chars(pretty, max_chars=1800):
        payload = {
            "msg": {
                "from_user_id": "",
                "to_user_id": to_user_id,
                "client_id": f"hub-{uuid.uuid4().hex[:16]}",
                "message_type": 2,
                "message_state": 2,
                "context_token": context_token,
                "item_list": [{"type": 1, "text_item": {"text": chunk}}],
            },
            "base_info": {"channel_version": "1.0.0"},
        }
        r = await client.post(f"{base_url}/ilink/bot/sendmessage", headers=headers, json=payload, timeout=15.0)
        if r.status_code != 200:
            logger.warning("iLink sendmessage HTTP %s: %s", r.status_code, r.text[:200])


def _extract_incoming_text(msg: dict[str, Any]) -> str:
    items = msg.get("item_list") or []
    parts: list[str] = []
    for it in items:
        t = it.get("type")
        if t == 1 and isinstance(it.get("text_item"), dict):
            txt = (it["text_item"].get("text") or "").strip()
            if txt:
                parts.append(txt)
        elif t == 3 and isinstance(it.get("voice_item"), dict):
            vtxt = (it["voice_item"].get("text") or "").strip()
            if vtxt:
                parts.append(vtxt)
    if parts:
        return "\n".join(parts).strip()
    if isinstance(msg.get("text_payload"), dict):
        return (msg["text_payload"].get("text") or "").strip()
    return ""


async def _handle_ilink_message(
    base_url: str,
    bot_token: str,
    msg: dict[str, Any],
    reply_fn: Callable[[str, str], Awaitable[str]],
) -> None:
    sender = (msg.get("from_user_id") or "").strip()
    context_token = (msg.get("context_token") or "").strip()
    text = _extract_incoming_text(msg)
    if not sender or not context_token or not text:
        return

    headers = _build_headers(bot_token)
    async with httpx.AsyncClient(timeout=20.0) as client:
        ticket = await _get_typing_ticket(client, base_url, headers, sender, context_token)
        await _send_typing(client, base_url, headers, sender, ticket, status=1)
        try:
            reply_text = await reply_fn(sender, text)
        except Exception as exc:
            logger.exception("iLink reply_fn failed")
            reply_text = f"处理消息异常：{str(exc)[:200]}"
        finally:
            await _send_typing(client, base_url, headers, sender, ticket, status=2)

        await send_ilink_text(client, base_url, bot_token, sender, context_token, reply_text)


async def ilink_poll_loop(
    stop_event: asyncio.Event,
    reply_fn: Callable[[str, str], Awaitable[str]],
) -> None:
    """后台静默守护个人微信 ClawBot 长轮询；未扫码绑定时 0 消耗休眠。"""
    _RUNTIME_STATE["poll_running"] = True
    try:
        while not stop_event.is_set():
            auth = load_auth()
            bot_token = (auth.get("bot_token") or "").strip()
            if not bot_token:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    pass
                continue

            base_url = (auth.get("base_url") or get_base_url()).rstrip("/")
            buf = auth.get("get_updates_buf") or ""
            headers = _build_headers(bot_token)
            try:
                async with httpx.AsyncClient(timeout=45.0) as client:
                    resp = await client.post(
                        f"{base_url}/ilink/bot/getupdates",
                        headers=headers,
                        json={"get_updates_buf": buf, "base_info": {"channel_version": "1.0.0"}},
                    )
                _RUNTIME_STATE["last_poll_ts"] = time.time()
                if resp.status_code in (401, 403):
                    _RUNTIME_STATE["last_error"] = f"HTTP {resp.status_code} 鉴权失效，请重新扫码"
                    await asyncio.sleep(30.0)
                    continue

                data = resp.json()
                ret = data.get("ret", 0)
                if ret in (-14, 40001, 40002):
                    _RUNTIME_STATE["last_error"] = f"iLink 会话已过期 (ret={ret})，请重新扫码绑定"
                    await asyncio.sleep(30.0)
                    continue
                _RUNTIME_STATE["last_error"] = ""

                new_buf = data.get("get_updates_buf")
                if isinstance(new_buf, str) and new_buf != buf:
                    auth["get_updates_buf"] = new_buf
                    save_auth(auth)

                for msg in data.get("msgs") or []:
                    mid = str(msg.get("msg_id") or msg.get("client_id") or f"{msg.get('from_user_id')}:{msg.get('create_time_ms')}:{msg.get('seq')}")
                    if mid in _SEEN_IDS:
                        continue
                    _SEEN_IDS.append(mid)
                    asyncio.create_task(_handle_ilink_message(base_url, bot_token, msg, reply_fn))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _RUNTIME_STATE["last_error"] = str(exc)[:200]
                logger.warning("iLink poll exception: %s", exc)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    pass
    finally:
        _RUNTIME_STATE["poll_running"] = False
