"""微信通知发送器：优先企业微信自建应用（支持 UTF-8 字节精准分段直达个人微信），备选 PushPlus。"""

from __future__ import annotations

import os
import re
import time
from typing import Any

import httpx

_TOKEN_CACHE: dict[str, Any] = {"token": "", "expires_at": 0.0}


def _get_wecom_token(corp_id: str, agent_secret: str) -> str:
    now = time.time()
    if _TOKEN_CACHE["token"] and now < _TOKEN_CACHE["expires_at"] - 60:
        return _TOKEN_CACHE["token"]

    url = "https://qyapi.weixin.qq.com/cgi-bin/gettoken"
    with httpx.Client(timeout=10.0) as client:
        resp = client.get(url, params={"corpid": corp_id, "corpsecret": agent_secret})
        data = resp.json()
    if data.get("errcode") != 0:
        raise RuntimeError(f"企业微信获取 token 失败: errcode={data.get('errcode')}, errmsg={data.get('errmsg')}")
    token = data["access_token"]
    expires_in = int(data.get("expires_in", 7200))
    _TOKEN_CACHE["token"] = token
    _TOKEN_CACHE["expires_at"] = now + expires_in
    return token


def _split_utf8_chunks(text: str, max_bytes: int = 1900) -> list[str]:
    """按 UTF-8 字节上限（企业微信上限 2048 字节）优先按行自然分段。"""
    if len(text.encode("utf-8")) <= max_bytes:
        return [text]

    chunks: list[str] = []
    cur_lines: list[str] = []
    cur_bytes = 0

    for line in text.splitlines(keepends=True):
        line_b = len(line.encode("utf-8"))
        if line_b > max_bytes:
            if cur_lines:
                chunks.append("".join(cur_lines).rstrip())
                cur_lines, cur_bytes = [], 0
            # 单行超长时按字符边界切分
            buf = ""
            buf_b = 0
            for ch in line:
                cb = len(ch.encode("utf-8"))
                if buf_b + cb > max_bytes:
                    chunks.append(buf)
                    buf, buf_b = ch, cb
                else:
                    buf += ch
                    buf_b += cb
            if buf:
                cur_lines = [buf]
                cur_bytes = buf_b
            continue

        if cur_bytes + line_b > max_bytes:
            chunks.append("".join(cur_lines).rstrip())
            cur_lines = [line]
            cur_bytes = line_b
        else:
            cur_lines.append(line)
            cur_bytes += line_b

    if cur_lines:
        tail = "".join(cur_lines).rstrip()
        if tail:
            chunks.append(tail)
    return chunks or [text[:500]]


def format_wechat_pretty(text: str) -> str:
    """将 Markdown 文本整理成微信手机端干净易读的层级排版（清除刺眼 ** 与 #）。"""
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

        m_h = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if m_h:
            title = re.sub(r"\*\*(.+?)\*\*", r"\1", m_h.group(2)).strip()
            out.append(f"\n▌ {title}")
            continue

        cleaned = re.sub(r"\*\*(.+?)\*\*", r"「\1」", line)
        cleaned = re.sub(r"^(\s*)[-*]\s+", r"\1• ", cleaned)
        cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned)
        out.append(cleaned)

    if in_code:
        out.append("└────────")
    res = "\n".join(out).strip()
    res = re.sub(r"\n{3,}", "\n\n", res)
    return res


def send_wechat_notification(
    title: str,
    content: str,
    to_user: str | None = None,
    prettify: bool = True,
) -> dict[str, Any]:
    corp_id = os.getenv("WECOM_CORP_ID", "").strip()
    agent_id = os.getenv("WECOM_AGENT_ID", "").strip()
    agent_secret = os.getenv("WECOM_AGENT_SECRET", "").strip()
    default_user = os.getenv("WECOM_TO_USER", "@all").strip() or "@all"
    target_user = (to_user or default_user).strip()

    raw_content = format_wechat_pretty(content) if prettify else content.strip()
    text_body = f"【{title.strip()}】\n{raw_content}" if title.strip() else raw_content
    chunks = _split_utf8_chunks(text_body, max_bytes=1900)

    if corp_id and agent_id and agent_secret:
        try:
            token = _get_wecom_token(corp_id, agent_secret)
            send_url = f"https://qyapi.weixin.qq.com/cgi-bin/message/send?access_token={token}"
            msgids: list[str] = []
            with httpx.Client(timeout=10.0) as client:
                for idx, chunk in enumerate(chunks):
                    prefix = f"[{idx + 1}/{len(chunks)}]\n" if len(chunks) > 1 else ""
                    payload = {
                        "touser": target_user,
                        "msgtype": "text",
                        "agentid": int(agent_id),
                        "text": {"content": prefix + chunk},
                        "safe": 0,
                    }
                    resp = client.post(send_url, json=payload)
                    data = resp.json()
                    if data.get("errcode") != 0:
                        return {
                            "sent": False,
                            "channel": "wecom",
                            "errcode": data.get("errcode"),
                            "errmsg": data.get("errmsg"),
                            "sent_parts": len(msgids),
                        }
                    msgids.append(data.get("msgid", ""))
            return {
                "sent": True,
                "channel": "wecom",
                "parts": len(msgids),
                "msgid": msgids[-1] if msgids else "",
            }
        except Exception as exc:
            return {"sent": False, "channel": "wecom", "reason": str(exc)}

    pushplus_token = os.getenv("PUSHPLUS_TOKEN", "").strip()
    if pushplus_token:
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.post(
                    "https://www.pushplus.plus/send",
                    json={"token": pushplus_token, "title": title or "Muse 电脑管家通知", "content": content, "template": "txt"},
                )
                data = resp.json()
            return {"sent": data.get("code") == 200, "channel": "pushplus", "detail": data}
        except Exception as exc:
            return {"sent": False, "channel": "pushplus", "reason": str(exc)}

    return {
        "sent": False,
        "channel": "none",
        "reason": "尚未配置企业微信参数（WECOM_CORP_ID / WECOM_AGENT_ID / WECOM_AGENT_SECRET），填入 /etc/muse-pc-gateway/.env 即可立即推送到个人微信。",
    }


def download_wecom_media(media_id: str) -> tuple[bytes, str, str]:
    """从企业微信临时素材接口下载图片/语音/文件字节流。"""
    corp_id = os.getenv("WECOM_CORP_ID", "").strip()
    agent_secret = os.getenv("WECOM_AGENT_SECRET", "").strip()
    if not corp_id or not agent_secret:
        raise RuntimeError("未配置企业微信凭证，无法下载临时素材")

    token = _get_wecom_token(corp_id, agent_secret)
    url = "https://qyapi.weixin.qq.com/cgi-bin/media/get"
    with httpx.Client(timeout=25.0) as client:
        resp = client.get(url, params={"access_token": token, "media_id": media_id})
    ctype = resp.headers.get("content-type", "application/octet-stream")
    if "application/json" in ctype.lower() or "text/plain" in ctype.lower():
        try:
            err = resp.json()
            raise RuntimeError(f"下载企业微信素材失败: errcode={err.get('errcode')}, errmsg={err.get('errmsg')}")
        except ValueError:
            pass
    if resp.status_code != 200 or not resp.content:
        raise RuntimeError(f"下载企业微信素材异常: HTTP {resp.status_code}")

    disp = resp.headers.get("content-disposition", "")
    filename = "media.bin"
    if 'filename="' in disp:
        filename = disp.split('filename="', 1)[1].split('"', 1)[0] or filename
    return resp.content, filename, ctype


def send_wechat_file(file_bytes: bytes, filename: str, to_user: str | None = None) -> dict[str, Any]:
    """通过企业微信临时素材接口将图片或文件直接发送到用户微信对话框。"""
    corp_id = os.getenv("WECOM_CORP_ID", "").strip()
    agent_id = os.getenv("WECOM_AGENT_ID", "").strip()
    agent_secret = os.getenv("WECOM_AGENT_SECRET", "").strip()
    default_user = os.getenv("WECOM_TO_USER", "@all").strip() or "@all"
    target_user = (to_user or default_user).strip()

    if not (corp_id and agent_id and agent_secret):
        return {"sent": False, "channel": "none", "reason": "尚未配置企业微信参数"}

    size_bytes = len(file_bytes)
    if size_bytes == 0:
        return {"sent": False, "channel": "wecom", "reason": "文件内容为空，无法发送"}
    if size_bytes > 20 * 1024 * 1024:
        return {"sent": False, "channel": "wecom", "reason": f"文件大小 {round(size_bytes / (1024 * 1024), 2)} MB 超过 20 MB 上限"}

    ext = os.path.splitext(filename)[1].lower()
    is_img = ext in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"} and size_bytes <= 10 * 1024 * 1024
    media_type = "image" if is_img else "file"

    try:
        token = _get_wecom_token(corp_id, agent_secret)
        upload_url = "https://qyapi.weixin.qq.com/cgi-bin/media/upload"
        with httpx.Client(timeout=45.0) as client:
            up_resp = client.post(
                upload_url,
                params={"access_token": token, "type": media_type},
                files={"media": (filename, file_bytes, "application/octet-stream")},
            )
            up_data = up_resp.json()
            if up_data.get("errcode") != 0 or not up_data.get("media_id"):
                return {
                    "sent": False,
                    "channel": "wecom",
                    "stage": "upload",
                    "errcode": up_data.get("errcode"),
                    "errmsg": up_data.get("errmsg"),
                }
            media_id = up_data["media_id"]

            send_url = f"https://qyapi.weixin.qq.com/cgi-bin/message/send?access_token={token}"
            payload = {
                "touser": target_user,
                "msgtype": media_type,
                "agentid": int(agent_id),
                media_type: {"media_id": media_id},
                "safe": 0,
            }
            send_resp = client.post(send_url, json=payload)
            send_data = send_resp.json()
            if send_data.get("errcode") != 0:
                return {
                    "sent": False,
                    "channel": "wecom",
                    "stage": "send",
                    "errcode": send_data.get("errcode"),
                    "errmsg": send_data.get("errmsg"),
                }
        return {
            "sent": True,
            "channel": "wecom",
            "media_type": media_type,
            "filename": filename,
            "size_bytes": size_bytes,
            "msgid": send_data.get("msgid", ""),
        }
    except Exception as exc:
        return {"sent": False, "channel": "wecom", "reason": str(exc)}
