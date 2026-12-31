"""阿里云 Muse PC Gateway：公网 HTTPS OpenAPI 网关 + Tailscale 转发到 Windows PC + 企业微信通知。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import os
import shutil
import subprocess
import urllib.parse
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal, Optional

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

import english_coach
import hub_store
import proactive_brain
from wechat_notifier import send_wechat_file, send_wechat_notification
from wecom_bot import (
    _call_vision_api_optional,
    handle_wecom_post,
    health_guardian_loop,
    init_bot_db,
    scheduler_loop,
)

load_dotenv(os.getenv("GATEWAY_ENV_FILE", "/etc/muse-pc-gateway/.env"))

PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "https://pc.example.com").rstrip("/")


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    init_bot_db()
    hub_store.init_hub_db()
    english_coach.init_english_db()
    proactive_brain.init_proactive_db()
    stop_event = asyncio.Event()
    sched_task = asyncio.create_task(scheduler_loop(stop_event))
    guard_task = asyncio.create_task(health_guardian_loop(stop_event))
    try:
        yield
    finally:
        stop_event.set()
        for t in (sched_task, guard_task):
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass


app = FastAPI(
    title="Muse PC & Server Gateway",
    version="1.0.0",
    description=(
        "个人服务器巡检、企业微信通知推送与 Windows 电脑远程文件/命令代理网关。\n"
        "【重要交互规则】\n"
        "1. 当任何电脑端操作返回 status='approval_required' (HTTP 202) 时，表示命中了 L2 敏感策略"
        "（如修改 C 盘、读取密钥/环境配置、执行高危系统命令）。\n"
        "2. 此时绝不能猜测验证码，必须向用户清晰展示 request_id、summary、reason 和目标路径，"
        "请用户查看并回复手机 Authenticator 的 6 位动态验证码，然后调用 /api/v1/approvals/confirm 执行。\n"
        "3. 当返回 HTTP 403 且含 L3 时，表示命中永久安全禁区，应如实告知用户不可执行。"
    ),
    servers=[{"url": PUBLIC_BASE_URL, "description": "Production Cloudflare Tunnel HTTPS"}],
    lifespan=_lifespan,
)


def _extract_api_key(
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
) -> str:
    if x_api_key and x_api_key.strip():
        return x_api_key.strip()
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return ""


def verify_gateway_key(api_key: str = Depends(_extract_api_key)) -> None:
    expected = os.getenv("MUSE_PC_API_KEY", "").strip()
    if not expected:
        raise HTTPException(status_code=500, detail="网关未配置 MUSE_PC_API_KEY")
    if not api_key or not hmac.compare_digest(api_key, expected):
        raise HTTPException(status_code=401, detail="无效的 API Key")


def verify_mail_bridge_key(
    x_mail_bridge_key: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
) -> None:
    provided = (x_mail_bridge_key or "").strip() or _extract_api_key(x_api_key, authorization)
    expected = os.getenv("MAIL_BRIDGE_SECRET", "").strip() or os.getenv("MUSE_PC_API_KEY", "").strip()
    if not expected:
        raise HTTPException(status_code=500, detail="网关未配置 MAIL_BRIDGE_SECRET")
    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="无效的 Mail Bridge Key")


def _pc_agent_url(path: str) -> str:
    base = os.getenv("PC_AGENT_BASE_URL", "http://100.64.0.10:8765").rstrip("/")
    return f"{base}{path}"


def _pc_agent_headers() -> dict[str, str]:
    return {"X-Agent-Secret": os.getenv("PC_AGENT_SECRET", "").strip()}


async def _forward_to_pc(method: str, path: str, payload: dict[str, Any] | None = None, params: dict[str, Any] | None = None, timeout: float = 310.0):
    url = _pc_agent_url(path)
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=6.0)) as client:
            resp = await client.request(
                method=method,
                url=url,
                headers=_pc_agent_headers(),
                json=payload,
                params=params,
            )
    except httpx.ConnectError:
        return JSONResponse(
            status_code=503,
            content={
                "status": "pc_offline",
                "detail": "无法通过 Tailscale 连上电脑（http://100.64.0.10:8765），电脑可能已关机、进入睡眠或 MusePcAgent 未启动。",
            },
        )
    except httpx.TimeoutException:
        return JSONResponse(
            status_code=504,
            content={"status": "pc_timeout", "detail": "等待电脑执行超时，可能电脑正在繁忙或网络波动。"},
        )
    except Exception as exc:
        return JSONResponse(status_code=502, content={"status": "gateway_error", "detail": str(exc)})

    try:
        body = resp.json()
    except Exception:
        body = {"raw": resp.text}
    return JSONResponse(status_code=resp.status_code, content=body)


# -------------------- 请求模型 --------------------


class WechatNotifyRequest(BaseModel):
    title: str = Field(default="Muse 个人助手通知", max_length=80)
    content: str = Field(..., min_length=1, max_length=1800, description="推送给个人微信的纯文本正文内容")


class ListRequest(BaseModel):
    path: str = Field(..., description="目标文件夹绝对路径，如 D:\\Chromedownload")
    recursive: bool = False
    max_entries: int = Field(default=200, ge=1, le=1000)


class SearchRequest(BaseModel):
    root_path: str = Field(..., description="搜索根目录绝对路径")
    name_pattern: Optional[str] = Field(default=None, description="文件名通配符，如 *.py")
    content_keyword: Optional[str] = Field(default=None, description="文本内容关键词")
    max_results: int = Field(default=50, ge=1, le=200)


class ReadRequest(BaseModel):
    path: str = Field(..., description="文件绝对路径")
    start_line: int = Field(default=1, ge=1)
    end_line: Optional[int] = Field(default=None, ge=1)
    max_chars: int = Field(default=16000, ge=200, le=60000)


class WriteRequest(BaseModel):
    path: str = Field(..., description="目标文件绝对路径")
    content: str = Field(..., description="完整文本内容")
    encoding: str = "utf-8"


class PatchRequest(BaseModel):
    path: str = Field(..., description="文件绝对路径")
    target: str = Field(..., min_length=1, description="精确匹配的原文片段")
    replacement: str = Field(..., description="替换文本")
    replace_all: bool = False


class MkdirRequest(BaseModel):
    path: str = Field(..., description="要创建的目录绝对路径")


class MoveRequest(BaseModel):
    src: str = Field(..., description="源路径")
    dst: str = Field(..., description="目标路径")
    overwrite: bool = False


class CopyRequest(BaseModel):
    src: str = Field(..., description="源路径")
    dst: str = Field(..., description="目标路径")
    overwrite: bool = False


class DeleteRequest(BaseModel):
    path: str = Field(..., description="要软删除移入回收区的路径")


class RestoreBackupRequest(BaseModel):
    backup_id: str = Field(..., description="备份 ID，如 BAK-1234ABCD")


class RunCommandRequest(BaseModel):
    command: str = Field(..., description="要在电脑执行的 PowerShell 或 CMD 命令")
    cwd: str = Field(..., description="工作目录绝对路径，如 D:\\workfiles")
    shell: Literal["powershell", "cmd"] = "powershell"
    timeout_seconds: int = Field(default=60, ge=5, le=300)
    notify_wechat: bool = Field(default=False, description="执行完后是否同步推送通知到个人微信")


class ConfirmApprovalRequest(BaseModel):
    request_id: str = Field(..., description="L2 拦截单号，如 REQ-1234ABCD")
    totp_code: str = Field(..., min_length=6, max_length=10, description="用户手机 Authenticator 提供的 6 位动态验证码")


class SendFileToWechatRequest(BaseModel):
    path: str = Field(..., description="Windows 电脑上的文件路径或别名（<= 20 MB 走微信，> 20 MB 自动走 Taildrop）")
    auto_taildrop: bool = Field(default=True, description="超过 20 MB 时是否自动走 Taildrop 直传手机")
    taildrop_peer: str = Field(default="", description="可选：指定 Taildrop 目标设备名")
    to_user: Optional[str] = Field(default=None, description="可选：企业微信接收账号，默认 WECOM_TO_USER")


class SendTaildropRequest(BaseModel):
    path: str = Field(..., description="Windows 电脑上的文件路径或别名")
    peer: str = Field(default="", description="可选：目标设备名")


class PathAliasManageRequest(BaseModel):
    action: Literal["list", "set", "delete"] = Field(default="list")
    alias: str = Field(default="", max_length=40)
    path: str = Field(default="", max_length=500)


class ScreenshotToWechatRequest(BaseModel):
    all_screens: bool = Field(default=False, description="是否抓取全部多屏画面")
    window_query: str = Field(default="", description="可选：仅截取指定窗口（如 VS Code、Chrome、Keil、微信）")
    analyze: bool = Field(default=False, description="是否顺带用 DeepSeek-V4.1-Flash 识图总结截屏内容")
    to_user: Optional[str] = Field(default=None)


class UploadInboxRequest(BaseModel):
    filename: str = Field(..., min_length=1, max_length=200)
    content_base64: str = Field(..., min_length=1)
    target_dir: str = Field(default=r"D:\Inbox")


class StartTaskRequest(BaseModel):
    command: str = Field(..., min_length=1, description="要在后台异步执行的 PowerShell 或 CMD 命令")
    cwd: str = Field(..., min_length=1, description="工作目录绝对路径或路径别名")
    title: str = Field(default="", max_length=120)
    shell: Literal["powershell", "cmd"] = "powershell"
    timeout_seconds: int = Field(default=1800, ge=10, le=7200)
    notify_wechat: bool = True


class AntigravityProposeRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=120)
    cwd: str = Field(..., min_length=1, description="项目工作目录绝对路径或路径别名")
    prompt: str = Field(..., min_length=1, max_length=8000)
    model: str = Field(default="", max_length=80)
    effort: str = Field(default="", max_length=32)
    reason: str = Field(default="", max_length=400)


class AntigravityConfirmRequest(BaseModel):
    dispatch_id: str = Field(default="", max_length=40)
    user_confirmed: bool = False


class AntigravityCancelRequest(BaseModel):
    dispatch_id: str = Field(default="", max_length=40)


# -------------------- 网关与服务器路由 --------------------


@app.get("/health", summary="网关健康检查")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "muse-pc-gateway"}


def _decrypt_wecom_echostr(msg_signature: str, timestamp: str, nonce: str, echostr: str) -> str:
    token = os.getenv("WECOM_CALLBACK_TOKEN", "").strip()
    aes_key_b64 = os.getenv("WECOM_ENCODING_AES_KEY", "").strip()
    corp_id = os.getenv("WECOM_CORP_ID", "").strip()
    if not token or not aes_key_b64 or not corp_id:
        raise HTTPException(status_code=500, detail="WeCom callback credentials not configured")

    sig_input = "".join(sorted([token, timestamp, nonce, echostr])).encode("utf-8")
    expected_sig = hashlib.sha1(sig_input).hexdigest()
    if not hmac.compare_digest(expected_sig, msg_signature.strip()):
        raise HTTPException(status_code=403, detail="Invalid msg_signature")

    aes_key = base64.b64decode(aes_key_b64 + "=")
    if len(aes_key) != 32:
        raise HTTPException(status_code=500, detail="Invalid WECOM_ENCODING_AES_KEY length")

    iv = aes_key[:16]
    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(iv))
    decryptor = cipher.decryptor()
    raw_dec = decryptor.update(base64.b64decode(echostr)) + decryptor.finalize()

    pad = raw_dec[-1]
    if pad < 1 or pad > 32:
        raise HTTPException(status_code=400, detail="Invalid PKCS7 padding")
    buf = raw_dec[:-pad]
    msg_len = int.from_bytes(buf[16:20], "big")
    plaintext = buf[20 : 20 + msg_len].decode("utf-8")
    receive_id = buf[20 + msg_len :].decode("utf-8")
    if receive_id != corp_id:
        raise HTTPException(status_code=403, detail="CorpID mismatch")
    return plaintext


@app.get("/wecom/callback", include_in_schema=False)
def wecom_verify_url(
    msg_signature: str = Query(...),
    timestamp: str = Query(...),
    nonce: str = Query(...),
    echostr: str = Query(...),
):
    plaintext = _decrypt_wecom_echostr(msg_signature, timestamp, nonce, echostr)
    return PlainTextResponse(content=plaintext)


@app.post("/wecom/callback", include_in_schema=False)
async def wecom_receive_event(
    request: Request,
    msg_signature: str = Query(...),
    timestamp: str = Query(...),
    nonce: str = Query(...),
):
    raw_xml = (await request.body()).decode("utf-8", errors="replace")
    result = handle_wecom_post(msg_signature, timestamp, nonce, raw_xml)
    return PlainTextResponse(content=result)


@app.get("/api/v1/server/status", dependencies=[Depends(verify_gateway_key)], summary="查看阿里云服务器与各服务及电脑在线状态")
def server_status() -> dict[str, Any]:
    services = ["tailscale-derper", "tailscaled", "shealth-sync", "blog-kb-api", "nginx", "cloudflared", "muse-pc-gateway"]
    svc_states = {}
    for s in services:
        try:
            r = subprocess.run(["systemctl", "is-active", s], capture_output=True, text=True, timeout=3)
            svc_states[s] = (r.stdout or r.stderr).strip()
        except Exception as exc:
            svc_states[s] = f"error:{exc}"

    disk = shutil.disk_usage("/")
    mem_info = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith(("MemTotal:", "MemAvailable:")):
                k, v = line.split(":", 1)
                mem_info[k] = round(int(v.strip().split()[0]) / 1024, 1)
    except Exception:
        pass

    pc_online = False
    pc_health = None
    try:
        with httpx.Client(timeout=3.0) as client:
            r = client.get(_pc_agent_url("/health"))
            if r.status_code == 200:
                pc_online = True
                pc_health = r.json()
    except Exception:
        pass

    return {
        "status": "ok",
        "services": svc_states,
        "disk_root": {
            "total_gb": round(disk.total / (1024**3), 1),
            "free_gb": round(disk.free / (1024**3), 1),
            "used_percent": round((disk.used / disk.total) * 100, 1),
        },
        "memory_mb": mem_info,
        "pc_online": pc_online,
        "pc_health": pc_health,
    }


@app.post("/api/v1/notify/wechat", dependencies=[Depends(verify_gateway_key)], summary="向用户个人微信发送一条通知消息")
def notify_wechat(req: WechatNotifyRequest) -> dict[str, Any]:
    res = send_wechat_notification(req.title, req.content)
    return {"status": "ok" if res.get("sent") else "not_sent", **res}


# -------------------- 电脑端代理路由 --------------------


@app.get("/api/v1/pc/status", dependencies=[Depends(verify_gateway_key)], summary="查看 Windows 电脑 CPU、内存、磁盘、电量与 RTX 4060 状态")
async def pc_status():
    return await _forward_to_pc("GET", "/api/v1/pc/status", timeout=15.0)


@app.post("/api/v1/files/list", dependencies=[Depends(verify_gateway_key)], summary="列出电脑指定文件夹内容（L1 免验证）")
async def files_list(req: ListRequest):
    return await _forward_to_pc("POST", "/api/v1/files/list", payload=req.model_dump())


@app.post("/api/v1/files/search", dependencies=[Depends(verify_gateway_key)], summary="在电脑目录按文件名或内容关键词搜索（L1 免验证）")
async def files_search(req: SearchRequest):
    return await _forward_to_pc("POST", "/api/v1/files/search", payload=req.model_dump())


@app.post("/api/v1/files/read", dependencies=[Depends(verify_gateway_key)], summary="读取电脑文件内容（D盘及C盘普通文件免验证；密钥文件需TOTP）")
async def files_read(req: ReadRequest):
    return await _forward_to_pc("POST", "/api/v1/files/read", payload=req.model_dump())


@app.post("/api/v1/files/write", dependencies=[Depends(verify_gateway_key)], summary="新建或写入电脑文件（D盘免验且自动备份；C盘写需TOTP）")
async def files_write(req: WriteRequest):
    return await _forward_to_pc("POST", "/api/v1/files/write", payload=req.model_dump())


@app.post("/api/v1/files/patch", dependencies=[Depends(verify_gateway_key)], summary="精确替换修改电脑上的代码或文档（修改前自动备份）")
async def files_patch(req: PatchRequest):
    return await _forward_to_pc("POST", "/api/v1/files/patch", payload=req.model_dump())


@app.post("/api/v1/files/mkdir", dependencies=[Depends(verify_gateway_key)], summary="在电脑上创建文件夹")
async def files_mkdir(req: MkdirRequest):
    return await _forward_to_pc("POST", "/api/v1/files/mkdir", payload=req.model_dump())


@app.post("/api/v1/files/move", dependencies=[Depends(verify_gateway_key)], summary="整理移动或重命名电脑上的文件与文件夹")
async def files_move(req: MoveRequest):
    return await _forward_to_pc("POST", "/api/v1/files/move", payload=req.model_dump())


@app.post("/api/v1/files/copy", dependencies=[Depends(verify_gateway_key)], summary="复制备份电脑上的文件或文件夹")
async def files_copy(req: CopyRequest):
    return await _forward_to_pc("POST", "/api/v1/files/copy", payload=req.model_dump())


@app.post("/api/v1/files/delete", dependencies=[Depends(verify_gateway_key)], summary="安全软删除电脑文件（移入 _MuseTrash，非永久删除）")
async def files_delete(req: DeleteRequest):
    return await _forward_to_pc("POST", "/api/v1/files/delete", payload=req.model_dump())


@app.post("/api/v1/files/restore_backup", dependencies=[Depends(verify_gateway_key)], summary="按 backup_id 一键还原修改前的电脑文件快照")
async def files_restore_backup(req: RestoreBackupRequest):
    return await _forward_to_pc("POST", "/api/v1/files/restore_backup", payload=req.model_dump())


@app.post("/api/v1/files/send_to_wechat", dependencies=[Depends(verify_gateway_key)], summary="从电脑提取 <=20MB 文件并直接推送到用户个人微信")
async def files_send_to_wechat(req: SendFileToWechatRequest):
    url = _pc_agent_url("/api/v1/files/download_raw")
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(310.0, connect=6.0)) as client:
            resp = await client.post(
                url,
                headers=_pc_agent_headers(),
                json={
                    "path": req.path,
                    "auto_taildrop": req.auto_taildrop,
                    "taildrop_peer": req.taildrop_peer,
                },
            )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Windows 电脑当前不在线或 Tailscale 不可达: {exc}")

    ctype = (resp.headers.get("content-type") or "").lower()
    if resp.status_code != 200 or "application/json" in ctype:
        try:
            body = resp.json()
        except Exception:
            body = {"detail": resp.text[:500]}
        return JSONResponse(status_code=resp.status_code, content=body)

    raw_name = resp.headers.get("x-original-filename", "")
    filename = urllib.parse.unquote(raw_name) if raw_name else (Path(req.path).name or "pc_file.bin")
    res = await asyncio.to_thread(send_wechat_file, resp.content, filename, req.to_user)
    return {"status": "ok" if res.get("sent") else "not_sent", "path": req.path, **res}


@app.post("/api/v1/pc/screenshot_to_wechat", dependencies=[Depends(verify_gateway_key)], summary="实时截取 Windows 电脑桌面并推送原图到个人微信")
async def pc_screenshot_to_wechat(req: ScreenshotToWechatRequest):
    url = _pc_agent_url("/api/v1/pc/screenshot")
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(25.0, connect=6.0)) as client:
            resp = await client.post(
                url,
                headers=_pc_agent_headers(),
                json={"all_screens": req.all_screens, "window_query": req.window_query},
            )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Windows 电脑当前不在线或 Tailscale 不可达: {exc}")

    if resp.status_code != 200:
        raise HTTPException(status_code=resp.status_code, detail=resp.text[:300])

    fname = resp.headers.get("x-original-filename") or "pc_screenshot.jpg"
    dims = resp.headers.get("x-image-dimensions") or ""
    raw_win = resp.headers.get("x-captured-window") or ""
    captured_win = urllib.parse.unquote(raw_win) if raw_win else ""
    send_res = await asyncio.to_thread(send_wechat_file, resp.content, fname, req.to_user)

    vision_summary = ""
    if req.analyze:
        try:
            vision_summary = await _call_vision_api_optional(resp.content, "image/jpeg")
        except Exception:
            vision_summary = ""

    return {
        "status": "ok" if send_res.get("sent") else "not_sent",
        "dimensions": dims,
        "captured_window": captured_win,
        "vision_summary": vision_summary,
        **send_res,
    }


@app.post("/api/v1/pc/lock", dependencies=[Depends(verify_gateway_key)], summary="一键远程锁定 Windows 电脑屏幕")
async def pc_lock():
    return await _forward_to_pc("POST", "/api/v1/pc/lock", timeout=10.0)


@app.post("/api/v1/pc/restart_tailremote", dependencies=[Depends(verify_gateway_key)], summary="重启 Windows 电脑 TailRemote 远控服务以自救恢复")
async def pc_restart_tailremote():
    return await _forward_to_pc("POST", "/api/v1/pc/restart_tailremote", timeout=25.0)


@app.get("/api/v1/pc/windows", dependencies=[Depends(verify_gateway_key)], summary="列出 Windows 电脑当前可见窗口")
async def pc_windows():
    return await _forward_to_pc("GET", "/api/v1/pc/windows", timeout=15.0)


@app.get("/api/v1/pc/aliases", dependencies=[Depends(verify_gateway_key)], summary="查看常用目录路径别名本")
async def pc_aliases_get():
    return await _forward_to_pc("GET", "/api/v1/pc/aliases", timeout=15.0)


@app.post("/api/v1/pc/aliases", dependencies=[Depends(verify_gateway_key)], summary="管理常用目录路径别名本")
async def pc_aliases_manage(req: PathAliasManageRequest):
    return await _forward_to_pc("POST", "/api/v1/pc/aliases", payload=req.model_dump(), timeout=15.0)


@app.post("/api/v1/files/undo_last", dependencies=[Depends(verify_gateway_key)], summary="一键撤销最近一次电脑文件修改")
async def files_undo_last():
    return await _forward_to_pc("POST", "/api/v1/files/undo_last", timeout=20.0)


@app.post("/api/v1/files/send_taildrop", dependencies=[Depends(verify_gateway_key)], summary="通过 Taildrop 直传大文件到手机/设备")
async def files_send_taildrop(req: SendTaildropRequest):
    return await _forward_to_pc("POST", "/api/v1/files/send_taildrop", payload=req.model_dump(), timeout=315.0)


@app.post("/api/v1/files/upload_inbox", dependencies=[Depends(verify_gateway_key)], summary="将微信接收或外部文件安全存入 Windows D:\\Inbox")
async def files_upload_inbox(req: UploadInboxRequest):
    return await _forward_to_pc("POST", "/api/v1/files/upload_inbox", payload=req.model_dump(), timeout=90.0)


@app.post("/api/v1/commands/run", dependencies=[Depends(verify_gateway_key)], summary="在电脑执行脚本/测试命令并自动记日志（D盘常规免验；高危/C盘写需TOTP）")
async def commands_run(req: RunCommandRequest):
    return await _forward_to_pc("POST", "/api/v1/commands/run", payload=req.model_dump(), timeout=float(req.timeout_seconds + 15))


@app.get("/api/v1/approvals/pending", dependencies=[Depends(verify_gateway_key)], summary="查看当前尚未过期的 L2 待审批操作单")
async def approvals_pending():
    return await _forward_to_pc("GET", "/api/v1/approvals/pending", timeout=15.0)


@app.post("/api/v1/approvals/confirm", dependencies=[Depends(verify_gateway_key)], summary="提交用户提供的 6 位动态码（TOTP）以放行执行指定的 L2 审批单")
async def approvals_confirm(req: ConfirmApprovalRequest):
    return await _forward_to_pc("POST", "/api/v1/approvals/confirm", payload=req.model_dump(), timeout=315.0)


@app.get("/api/v1/audit/recent", dependencies=[Depends(verify_gateway_key)], summary="查看电脑端最近操作与测试执行审计日志")
async def audit_recent(limit: int = 30):
    return await _forward_to_pc("GET", "/api/v1/audit/recent", params={"limit": limit}, timeout=15.0)


@app.post("/api/v1/tasks/start", dependencies=[Depends(verify_gateway_key)], summary="在电脑后台异步启动耗时命令（立刻返回 TASK-ID，完成后自动微信通知）")
async def tasks_start(req: StartTaskRequest):
    return await _forward_to_pc("POST", "/api/v1/tasks/start", payload=req.model_dump(), timeout=20.0)


@app.get("/api/v1/tasks", dependencies=[Depends(verify_gateway_key)], summary="查看电脑后台运行中及最近任务列表")
async def tasks_list(limit: int = 20):
    return await _forward_to_pc("GET", "/api/v1/tasks", params={"limit": limit}, timeout=15.0)


@app.get("/api/v1/tasks/{task_id}", dependencies=[Depends(verify_gateway_key)], summary="查看指定后台任务详情与末尾日志")
async def tasks_detail(task_id: str, tail_lines: int = 35):
    return await _forward_to_pc("GET", f"/api/v1/tasks/{task_id}", params={"tail_lines": tail_lines}, timeout=15.0)


@app.post("/api/v1/tasks/{task_id}/stop", dependencies=[Depends(verify_gateway_key)], summary="停止指定后台任务及其子进程树")
async def tasks_stop(task_id: str):
    return await _forward_to_pc("POST", f"/api/v1/tasks/{task_id}/stop", timeout=20.0)


@app.get("/api/v1/antigravity/status", dependencies=[Depends(verify_gateway_key)], summary="查看本机官方 agy CLI 安装/登录状态与待确认派活单")
async def antigravity_status():
    return await _forward_to_pc("GET", "/api/v1/antigravity/status", timeout=20.0)


@app.get("/api/v1/antigravity/pending", dependencies=[Depends(verify_gateway_key)], summary="查看当前待确认的 Antigravity 派活提案")
async def antigravity_pending():
    return await _forward_to_pc("GET", "/api/v1/antigravity/pending", timeout=15.0)


@app.post("/api/v1/antigravity/propose", dependencies=[Depends(verify_gateway_key)], summary="生成 Antigravity 待确认派活单（仅提议，不自动执行）")
async def antigravity_propose(req: AntigravityProposeRequest):
    return await _forward_to_pc("POST", "/api/v1/antigravity/propose", payload=req.model_dump(), timeout=20.0)


@app.post("/api/v1/antigravity/confirm", dependencies=[Depends(verify_gateway_key)], summary="在用户明确确认后启动本机 Antigravity 执行派活单")
async def antigravity_confirm(req: AntigravityConfirmRequest):
    return await _forward_to_pc("POST", "/api/v1/antigravity/confirm", payload=req.model_dump(), timeout=25.0)


@app.post("/api/v1/antigravity/cancel", dependencies=[Depends(verify_gateway_key)], summary="取消待确认的 Antigravity 派活单")
async def antigravity_cancel(req: AntigravityCancelRequest):
    return await _forward_to_pc("POST", "/api/v1/antigravity/cancel", payload=req.model_dump(), timeout=15.0)


class MailItem(BaseModel):
    msg_id: str = Field(..., max_length=160)
    thread_id: str = Field(default="", max_length=160)
    sender: str = Field(default="", max_length=240)
    subject: str = Field(default="", max_length=300)
    snippet: str = Field(default="", max_length=600)
    body_preview: str = Field(default="", max_length=2000)
    received_at: str = Field(default="", max_length=64)
    labels: Any = Field(default="")


class MailIngestRequest(BaseModel):
    emails: list[MailItem] = Field(default_factory=list, max_length=50)
    dry_run: bool = Field(default=False, description="仅入库判别，不推送微信（用于测试）")


@app.post("/api/v1/mail/ingest", dependencies=[Depends(verify_mail_bridge_key)], summary="接收 Google Apps Script 推送的 Gmail 新邮件摘要并触发重要邮件提醒")
async def mail_ingest(req: MailIngestRequest):
    payload = [item.model_dump() for item in req.emails]
    res = await proactive_brain.ingest_emails(
        payload,
        send_notify_fn=send_wechat_notification,
        notify_live=not req.dry_run,
    )
    return res
