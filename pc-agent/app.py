"""Muse PC Agent：运行于 Windows 本地，经 Tailscale 安全服务于阿里云网关。"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes
import fnmatch
import hmac
import io
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.parse
import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional

import httpx
import psutil
import pyotp
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from PIL import Image, ImageGrab
from pydantic import BaseModel, Field

from policy import PolicyDecision, evaluate_command, evaluate_path_operation, normalize_path
from storage import (
    create_agent_dispatch,
    create_background_task,
    create_file_backup,
    create_pending_approval,
    get_agent_dispatch,
    get_background_task,
    get_backup_record,
    get_data_dir,
    get_latest_backup_record,
    get_latest_pending_dispatch,
    get_pending_approval,
    init_db,
    list_background_tasks,
    list_pending_approvals,
    list_pending_dispatches,
    list_recent_audit,
    list_recent_backups,
    log_audit,
    mark_approval_status,
    mark_stale_running_tasks_on_startup,
    resolve_agent_dispatch,
    save_command_log,
    soft_delete_to_trash,
    update_background_task,
)

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    init_db()
    mark_stale_running_tasks_on_startup()
    yield


app = FastAPI(
    title="Muse PC Agent",
    version="1.0.0",
    description="Windows 本机执行代理（三层权限 L1/L2/L3 + TOTP 硬审批 + 自动快照备份）",
    lifespan=_lifespan,
)


def _get_allowed_ips() -> set[str]:
    raw = os.getenv("ALLOWED_CLIENT_IPS", "127.0.0.1,::1,100.64.0.2")
    return {item.strip() for item in raw.split(",") if item.strip()}


def _get_agent_secret() -> str:
    return os.getenv("AGENT_SECRET", "").strip()


def _get_totp_secret() -> str:
    return os.getenv("TOTP_SECRET", "").strip()


@app.middleware("http")
async def _ip_allowlist_middleware(request: Request, call_next):
    client_host = request.client.host if request.client else ""
    allowed = _get_allowed_ips()
    # FastAPI TestClient 使用 testclient 作为 host
    if client_host not in allowed and client_host != "testclient":
        return JSONResponse(status_code=403, content={"detail": f"拒绝未授权来源 IP: {client_host}"})
    return await call_next(request)


def verify_agent_secret(x_agent_secret: Optional[str] = Header(default=None)) -> None:
    expected = _get_agent_secret()
    if not expected:
        raise HTTPException(status_code=500, detail="服务端未配置 AGENT_SECRET")
    if not x_agent_secret or not hmac.compare_digest(x_agent_secret.strip(), expected):
        raise HTTPException(status_code=401, detail="无效的 X-Agent-Secret")


# -------------------- 请求体模型 --------------------


class ListRequest(BaseModel):
    path: str = Field(..., description="目标文件夹绝对路径，如 D:\\workfiles")
    recursive: bool = Field(default=False, description="是否递归子目录")
    max_entries: int = Field(default=200, ge=1, le=1000)


class SearchRequest(BaseModel):
    root_path: str = Field(..., description="搜索起始目录绝对路径")
    name_pattern: Optional[str] = Field(default=None, description="文件名通配符，如 *.py 或 *串口*")
    content_keyword: Optional[str] = Field(default=None, description="可选：在文本文件中搜索关键词")
    max_results: int = Field(default=50, ge=1, le=200)


class ReadRequest(BaseModel):
    path: str = Field(..., description="文件绝对路径")
    start_line: int = Field(default=1, ge=1)
    end_line: Optional[int] = Field(default=None, ge=1)
    max_chars: int = Field(default=16000, ge=200, le=60000)


class DownloadRawRequest(BaseModel):
    path: str = Field(..., description="要回传的文件路径或别名（<= 20 MB 走微信，> 20 MB 自动走 Taildrop）")
    auto_taildrop: bool = Field(default=True, description="超过 20 MB 时是否自动切换 Taildrop 直传手机")
    taildrop_peer: str = Field(default="", description="可选：指定 Taildrop 目标设备名")


class SendTaildropRequest(BaseModel):
    path: str = Field(..., description="要通过 Taildrop 直传的文件路径或别名")
    peer: str = Field(default="", description="可选：目标设备名，默认自动选在线手机")


class PathAliasManageRequest(BaseModel):
    action: Literal["list", "set", "delete"] = Field(default="list")
    alias: str = Field(default="", max_length=40)
    path: str = Field(default="", max_length=500)


class ScreenshotRequest(BaseModel):
    all_screens: bool = Field(default=False, description="是否捕获全部多屏画面（默认仅主屏）")
    window_query: str = Field(default="", description="可选：仅截取指定窗口（如 VS Code、Chrome、Keil、微信）")
    max_width: int = Field(default=1920, ge=480, le=3840)
    quality: int = Field(default=82, ge=30, le=95)


class UploadInboxRequest(BaseModel):
    filename: str = Field(..., min_length=1, max_length=200)
    content_base64: str = Field(..., min_length=1)
    target_dir: str = Field(default=r"D:\Inbox", description="电脑端收件箱目录绝对路径（默认 D:\\Inbox）")


class WriteRequest(BaseModel):
    path: str = Field(..., description="目标文件绝对路径")
    content: str = Field(..., description="要写入的完整文本内容")
    encoding: str = Field(default="utf-8")


class PatchRequest(BaseModel):
    path: str = Field(..., description="要修改的文件绝对路径")
    target: str = Field(..., min_length=1, description="精确匹配的原文片段")
    replacement: str = Field(..., description="替换后的内容")
    replace_all: bool = Field(default=False, description="是否替换全部匹配项")


class MkdirRequest(BaseModel):
    path: str = Field(..., description="要新建的目录绝对路径")


class MoveRequest(BaseModel):
    src: str = Field(..., description="源路径")
    dst: str = Field(..., description="目标路径")
    overwrite: bool = Field(default=False, description="目标已存在时是否允许覆盖（默认 false 防误覆盖）")


class CopyRequest(BaseModel):
    src: str = Field(..., description="源路径")
    dst: str = Field(..., description="目标路径")
    overwrite: bool = Field(default=False)


class DeleteRequest(BaseModel):
    path: str = Field(..., description="要删除的路径（默认安全移入 _MuseTrash，非永久删除）")


class RestoreBackupRequest(BaseModel):
    backup_id: str = Field(..., description="修改前自动生成的 backup_id，如 BAK-1234ABCD")


class RunCommandRequest(BaseModel):
    command: str = Field(..., description="要执行的 PowerShell 或 CMD 命令")
    cwd: str = Field(..., description="命令执行工作目录绝对路径")
    shell: Literal["powershell", "cmd"] = Field(default="powershell")
    timeout_seconds: int = Field(default=60, ge=5, le=300)
    notify_wechat: bool = Field(default=False, description="执行完成后是否尝试推送结果到个人微信")


class ConfirmApprovalRequest(BaseModel):
    request_id: str = Field(..., description="L2 拦截单号，如 REQ-1234ABCD")
    totp_code: str = Field(..., min_length=6, max_length=10, description="手机 Authenticator 6 位动态验证码")


class StartTaskRequest(BaseModel):
    command: str = Field(..., min_length=1, description="要在后台异步执行的 PowerShell 或 CMD 命令")
    cwd: str = Field(..., min_length=1, description="工作目录绝对路径或路径别名")
    title: str = Field(default="", max_length=120, description="任务标题（便于进度查询与通知）")
    shell: Literal["powershell", "cmd"] = Field(default="powershell")
    timeout_seconds: int = Field(default=1800, ge=10, le=7200)
    notify_wechat: bool = Field(default=True, description="任务结束后是否自动推送微信通知")


class AntigravityProposeRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=120, description="准备交给 Antigravity 的任务标题")
    cwd: str = Field(..., min_length=1, description="项目工作目录绝对路径或路径别名")
    prompt: str = Field(..., min_length=1, max_length=8000, description="交给 Antigravity 的清晰任务指令")
    model: str = Field(default="", max_length=80, description="可选：指定 agy 模型名")
    effort: str = Field(default="", max_length=32, description="可选：推理强度 low/medium/high/xhigh/max")
    reason: str = Field(default="", max_length=400, description="建议交给 Antigravity 的原因")


class AntigravityConfirmRequest(BaseModel):
    dispatch_id: str = Field(default="", max_length=40, description="待确认派活单号 AGY-XXXXXXXX（为空则取最新一条）")
    user_confirmed: bool = Field(default=False, description="必须明确为 true，表示用户已亲自确认交给 Antigravity")


class AntigravityCancelRequest(BaseModel):
    dispatch_id: str = Field(default="", max_length=40, description="待取消派活单号 AGY-XXXXXXXX（为空则取消最新一条）")


# -------------------- 工具辅助 --------------------


def _truncate_text(text: str, limit: int = 8000) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + f"\n... [内容已截断，原总长 {len(text)} 字符]", True


def _push_wechat_notification(title: str, content: str) -> dict[str, Any]:
    notify_url = os.getenv("NOTIFY_URL", "").strip()
    notify_key = os.getenv("NOTIFY_API_KEY", "").strip()
    if not notify_url or not notify_key:
        return {"sent": False, "reason": "未配置 NOTIFY_URL 或 NOTIFY_API_KEY"}
    try:
        with httpx.Client(timeout=8.0) as client:
            resp = client.post(
                notify_url,
                headers={"X-API-Key": notify_key},
                json={"title": title, "content": content},
            )
            return {"sent": resp.status_code == 200, "status_code": resp.status_code, "detail": resp.text[:300]}
    except Exception as exc:
        return {"sent": False, "reason": str(exc)}


def _handle_policy_gate(
    decision: PolicyDecision,
    action: str,
    payload: dict[str, Any],
    summary: str,
    client_ip: str,
) -> Optional[JSONResponse]:
    if decision.level == "L3":
        log_audit(action, "L3", "blocked_l3", decision.targets, f"{summary} | {decision.reason}", client_ip)
        raise HTTPException(status_code=403, detail=f"【L3 永久禁区拦截】{decision.reason}")

    if decision.level == "L2":
        pending = create_pending_approval(
            action=action,
            payload=payload,
            reason=decision.reason,
            summary=summary,
        )
        log_audit(
            action,
            "L2",
            "approval_required",
            decision.targets,
            f"{summary} | {decision.reason}",
            client_ip,
            {"request_id": pending["request_id"]},
        )
        return JSONResponse(
            status_code=202,
            content={
                "status": "approval_required",
                "level": "L2",
                "request_id": pending["request_id"],
                "expires_at": pending["expires_at"],
                "summary": summary,
                "reason": decision.reason,
                "targets": list(decision.targets),
                "message": "该操作属于 L2 敏感操作，已暂停执行。请向用户清晰展示操作摘要与原因，并请用户提供手机 Authenticator 的 6 位动态验证码后调用确认接口。",
            },
        )
    return None


# -------------------- 真实动作执行层（L1 直通 & L2 审批共用） --------------------


def _exec_list(params: dict[str, Any]) -> dict[str, Any]:
    target = normalize_path(params["path"])
    if not target.exists():
        raise HTTPException(status_code=404, detail=f"目录不存在: {target}")
    if not target.is_dir():
        raise HTTPException(status_code=400, detail=f"目标不是目录: {target}")

    recursive = bool(params.get("recursive", False))
    max_entries = int(params.get("max_entries", 200))
    entries = []
    truncated = False

    iterator = target.rglob("*") if recursive else target.iterdir()
    for item in iterator:
        if len(entries) >= max_entries:
            truncated = True
            break
        try:
            st = item.stat()
            entries.append(
                {
                    "name": item.name,
                    "path": str(item),
                    "type": "dir" if item.is_dir() else "file",
                    "size_bytes": 0 if item.is_dir() else st.st_size,
                    "modified_at": datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(timespec="seconds"),
                }
            )
        except OSError:
            continue

    return {"status": "ok", "path": str(target), "count": len(entries), "truncated": truncated, "entries": entries}


def _exec_search(params: dict[str, Any]) -> dict[str, Any]:
    root = normalize_path(params["root_path"])
    if not root.exists() or not root.is_dir():
        raise HTTPException(status_code=404, detail=f"搜索目录不存在: {root}")

    pattern = (params.get("name_pattern") or "*").strip()
    keyword = params.get("content_keyword")
    max_results = int(params.get("max_results", 50))
    matches = []

    for cur_root, dirnames, filenames in os.walk(str(root)):
        # 跳过超重无关目录
        dirnames[:] = [d for d in dirnames if d not in {".git", "node_modules", ".venv", "__pycache__", "$RECYCLE.BIN", "System Volume Information"}]
        for fname in filenames:
            if not fnmatch.fnmatch(fname.lower(), pattern.lower()):
                continue
            fpath = Path(cur_root) / fname
            if keyword:
                try:
                    if fpath.stat().st_size > 2 * 1024 * 1024:
                        continue
                    text = fpath.read_text(encoding="utf-8", errors="ignore")
                    idx = text.lower().find(keyword.lower())
                    if idx < 0:
                        continue
                    start = max(0, idx - 60)
                    end = min(len(text), idx + len(keyword) + 120)
                    snippet = text[start:end].replace("\n", " ").strip()
                    matches.append({"path": str(fpath), "snippet": snippet})
                except OSError:
                    continue
            else:
                matches.append({"path": str(fpath)})

            if len(matches) >= max_results:
                return {"status": "ok", "root_path": str(root), "count": len(matches), "truncated": True, "matches": matches}

    return {"status": "ok", "root_path": str(root), "count": len(matches), "truncated": False, "matches": matches}


def _exec_read(params: dict[str, Any]) -> dict[str, Any]:
    target = normalize_path(params["path"])
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail=f"文件不存在: {target}")

    start_line = int(params.get("start_line", 1))
    end_line = params.get("end_line")
    max_chars = int(params.get("max_chars", 16000))

    raw_text = target.read_text(encoding="utf-8", errors="replace")
    lines = raw_text.splitlines(keepends=True)
    total_lines = len(lines)
    s_idx = max(0, start_line - 1)
    e_idx = total_lines if end_line is None else min(total_lines, int(end_line))
    sliced = "".join(lines[s_idx:e_idx])
    content, truncated = _truncate_text(sliced, max_chars)

    return {
        "status": "ok",
        "path": str(target),
        "total_lines": total_lines,
        "start_line": start_line,
        "end_line": e_idx,
        "truncated": truncated,
        "content": content,
    }


def _exec_write(params: dict[str, Any]) -> dict[str, Any]:
    target = normalize_path(params["path"])
    target.parent.mkdir(parents=True, exist_ok=True)
    backup = create_file_backup(target, "write")
    encoding = params.get("encoding", "utf-8")
    content = params["content"]
    target.write_text(content, encoding=encoding)
    return {
        "status": "ok",
        "path": str(target),
        "bytes_written": len(content.encode(encoding, errors="replace")),
        "backup": backup,
    }


def _exec_patch(params: dict[str, Any]) -> dict[str, Any]:
    target = normalize_path(params["path"])
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail=f"文件不存在: {target}")
    raw = target.read_text(encoding="utf-8")
    old_frag = params["target"]
    new_frag = params["replacement"]
    count = raw.count(old_frag)
    if count == 0:
        raise HTTPException(status_code=400, detail="未找到精确匹配的 target 原文片段，未做任何修改")
    if count > 1 and not params.get("replace_all", False):
        raise HTTPException(status_code=400, detail=f"找到 {count} 处相同片段；请提供更精确上下文，或显式设置 replace_all=true")

    backup = create_file_backup(target, "patch")
    updated = raw.replace(old_frag, new_frag) if params.get("replace_all", False) else raw.replace(old_frag, new_frag, 1)
    target.write_text(updated, encoding="utf-8")
    return {
        "status": "ok",
        "path": str(target),
        "replacements": count if params.get("replace_all", False) else 1,
        "backup": backup,
    }


def _exec_mkdir(params: dict[str, Any]) -> dict[str, Any]:
    target = normalize_path(params["path"])
    target.mkdir(parents=True, exist_ok=True)
    return {"status": "ok", "path": str(target)}


def _exec_move(params: dict[str, Any]) -> dict[str, Any]:
    src = normalize_path(params["src"])
    dst = normalize_path(params["dst"])
    if not src.exists():
        raise HTTPException(status_code=404, detail=f"源路径不存在: {src}")
    overwrite = bool(params.get("overwrite", False))
    backup = None
    if dst.exists():
        if not overwrite:
            raise HTTPException(status_code=409, detail=f"目标已存在（overwrite=false 已阻止覆盖）: {dst}")
        if dst.is_file():
            backup = create_file_backup(dst, "move_overwrite")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    return {"status": "ok", "src": str(src), "dst": str(dst), "backup": backup}


def _exec_copy(params: dict[str, Any]) -> dict[str, Any]:
    src = normalize_path(params["src"])
    dst = normalize_path(params["dst"])
    if not src.exists():
        raise HTTPException(status_code=404, detail=f"源路径不存在: {src}")
    overwrite = bool(params.get("overwrite", False))
    backup = None
    if dst.exists():
        if not overwrite:
            raise HTTPException(status_code=409, detail=f"目标已存在（overwrite=false 已阻止覆盖）: {dst}")
        if dst.is_file():
            backup = create_file_backup(dst, "copy_overwrite")
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        shutil.copytree(str(src), str(dst), dirs_exist_ok=overwrite)
    else:
        shutil.copy2(str(src), str(dst))
    return {"status": "ok", "src": str(src), "dst": str(dst), "backup": backup}


def _exec_delete(params: dict[str, Any]) -> dict[str, Any]:
    target = normalize_path(params["path"])
    if not target.exists():
        raise HTTPException(status_code=404, detail=f"目标不存在: {target}")
    trash_dest = soft_delete_to_trash(target)
    return {
        "status": "ok",
        "mode": "soft_delete",
        "original_path": str(target),
        "trash_path": str(trash_dest),
    }


def _exec_restore_backup(params: dict[str, Any]) -> dict[str, Any]:
    rec = get_backup_record(params["backup_id"])
    if not rec:
        raise HTTPException(status_code=404, detail=f"未找到备份记录: {params['backup_id']}")
    b_path = Path(rec["backup_path"])
    orig_path = Path(rec["original_path"])
    if not b_path.exists():
        raise HTTPException(status_code=404, detail="备份文件实体已不存在")
    orig_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(str(b_path), str(orig_path))
    return {"status": "ok", "restored_to": str(orig_path), "backup_id": rec["backup_id"]}


def _exec_run_command(params: dict[str, Any]) -> dict[str, Any]:
    cwd = normalize_path(params["cwd"])
    if not cwd.exists() or not cwd.is_dir():
        raise HTTPException(status_code=404, detail=f"工作目录不存在: {cwd}")

    cmd = params["command"]
    shell = params.get("shell", "powershell")
    timeout_sec = int(params.get("timeout_seconds", 60))

    if shell == "cmd":
        args = ["cmd.exe", "/c", cmd]
    else:
        ps_cmd = "$OutputEncoding = [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); " + cmd
        args = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_cmd]

    started = time.monotonic()
    timed_out = False
    try:
        proc = subprocess.run(
            args,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
        )
        rc = proc.returncode
        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        rc = -1
        stdout = (exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else exc.stdout) or ""
        stderr = (exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr) or ""
        stderr = f"[命令执行超时（>{timeout_sec}s）已自动终止]\n" + stderr

    duration_ms = round((time.monotonic() - started) * 1000, 1)
    log_path = save_command_log(cmd, str(cwd), rc, stdout, stderr)
    stdout_short, out_trunc = _truncate_text(stdout, 8000)
    stderr_short, err_trunc = _truncate_text(stderr, 4000)

    notify_result = None
    if params.get("notify_wechat"):
        state_str = "超时终止" if timed_out else ("成功 (exit=0)" if rc == 0 else f"失败 (exit={rc})")
        summary_msg = f"工作目录: {cwd}\n命令: {cmd[:120]}\n结果: {state_str} ({duration_ms}ms)\n日志: {log_path}"
        if stderr_short.strip():
            summary_msg += f"\n报错摘要:\n{stderr_short[:500]}"
        notify_result = _push_wechat_notification("电脑任务执行通知", summary_msg)

    return {
        "status": "timeout" if timed_out else "ok",
        "returncode": rc,
        "duration_ms": duration_ms,
        "cwd": str(cwd),
        "log_path": str(log_path),
        "stdout": stdout_short,
        "stderr": stderr_short,
        "truncated": out_trunc or err_trunc,
        "wechat_notify": notify_result,
    }


def _exec_download_raw(params: dict[str, Any]) -> dict[str, Any]:
    target = normalize_path(params["path"])
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail=f"文件不存在: {target}")
    size_bytes = target.stat().st_size
    if size_bytes > 20 * 1024 * 1024:
        raise HTTPException(status_code=413, detail=f"文件大小 {round(size_bytes / (1024 * 1024), 2)} MB 超过 20 MB 上限")
    raw_bytes = target.read_bytes()
    return {
        "status": "ok",
        "path": str(target),
        "filename": target.name,
        "size_bytes": size_bytes,
        "content_base64": base64.b64encode(raw_bytes).decode("ascii"),
    }


def _safe_inbox_filename(raw_name: str) -> str:
    cleaned = Path((raw_name or "upload.bin").replace("\\", "/")).name.strip()
    if not cleaned or cleaned in {".", ".."}:
        return "upload.bin"
    return cleaned


def _exec_upload_inbox(params: dict[str, Any]) -> dict[str, Any]:
    raw_bytes = base64.b64decode(params["content_base64"], validate=True)
    if len(raw_bytes) > 25 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="上传文件超过 25 MB 单文件上限")
    target_dir = normalize_path(params.get("target_dir") or r"D:\Inbox")
    safe_name = _safe_inbox_filename(params["filename"])
    dst = target_dir / safe_name
    if dst.exists():
        ts = datetime.now().strftime("%H%M%S")
        dst = target_dir / f"{dst.stem}_{ts}{dst.suffix}"
    target_dir.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(raw_bytes)
    return {
        "status": "ok",
        "saved_path": str(dst),
        "filename": dst.name,
        "size_bytes": len(raw_bytes),
    }


def _lock_workstation_os() -> bool:
    return bool(ctypes.windll.user32.LockWorkStation())


# -------------------- 异步后台长任务 & Antigravity 官方 CLI 调度 --------------------

_ACTIVE_TASKS_LOCK = threading.Lock()
_ACTIVE_TASK_PROCS: dict[str, subprocess.Popen[Any]] = {}
_STOPPED_TASK_IDS: set[str] = set()
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _read_log_tail(log_path: str, tail_lines: int = 35, max_chars: int = 4000) -> str:
    if not log_path:
        return ""
    p = Path(log_path)
    if not p.exists() or not p.is_file():
        return ""
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    lines = text.splitlines()
    sliced = "\n".join(lines[-max(1, min(int(tail_lines), 200)):])
    if len(sliced) > max_chars:
        sliced = "... [前面内容已省略]\n" + sliced[-max_chars:]
    return sliced


def _terminate_proc_tree(pid: Optional[int]) -> bool:
    if not pid:
        return False
    killed = False
    try:
        parent = psutil.Process(int(pid))
        children = parent.children(recursive=True)
        for ch in children:
            try:
                ch.terminate()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        try:
            parent.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
        gone, alive = psutil.wait_procs(children + [parent], timeout=3.0)
        killed = bool(gone)
        for p in alive:
            try:
                p.kill()
                killed = True
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        return killed or not parent.is_running()
    except psutil.NoSuchProcess:
        return False
    except Exception:
        return False


def _exec_start_task(params: dict[str, Any]) -> dict[str, Any]:
    command = str(params["command"]).strip()
    cwd_path = normalize_path(str(params["cwd"]))
    if not cwd_path.exists() or not cwd_path.is_dir():
        raise HTTPException(status_code=404, detail=f"工作目录不存在: {cwd_path}")
    shell_type = str(params.get("shell") or "powershell").lower()
    timeout_seconds = max(10, min(int(params.get("timeout_seconds") or 1800), 7200))
    notify_wechat = bool(params.get("notify_wechat", True))
    title = (str(params.get("title") or "").strip() or command[:48]).strip()

    task_id = "TASK-" + uuid.uuid4().hex[:8].upper()
    logs_dir = get_data_dir() / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / f"task_{task_id}.log"

    if shell_type == "cmd":
        cmd_argv = ["cmd.exe", "/c", command]
    else:
        ps_script = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "$OutputEncoding = [System.Text.Encoding]::UTF8; "
            f"{command}"
        )
        cmd_argv = [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            ps_script,
        ]

    header = (
        f"TaskID: {task_id}\n"
        f"Kind: shell\n"
        f"Title: {title}\n"
        f"CWD: {cwd_path}\n"
        f"Shell: {shell_type}\n"
        f"Command: {command}\n"
        f"StartedAt: {datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds')}\n"
        f"{'=' * 60}\n"
    )
    log_path.write_text(header, encoding="utf-8", errors="replace")

    proc = subprocess.Popen(
        cmd_argv,
        cwd=str(cwd_path),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        creationflags=_CREATE_NO_WINDOW,
    )
    started_mono = time.monotonic()
    create_background_task(
        task_id=task_id,
        kind="shell",
        title=title,
        cwd=str(cwd_path),
        command=command,
        pid=proc.pid,
        log_path=str(log_path),
        notify_wechat=notify_wechat,
    )
    with _ACTIVE_TASKS_LOCK:
        _ACTIVE_TASK_PROCS[task_id] = proc

    def _watch_shell_task() -> None:
        timed_out = False

        def _on_timeout() -> None:
            nonlocal timed_out
            timed_out = True
            _terminate_proc_tree(proc.pid)

        timer = threading.Timer(float(timeout_seconds), _on_timeout)
        timer.daemon = True
        timer.start()
        try:
            with open(log_path, "a", encoding="utf-8", errors="replace") as lf:
                if proc.stdout is not None:
                    for line in proc.stdout:
                        lf.write(line)
                        lf.flush()
            proc.wait(timeout=15)
        except Exception as exc:
            try:
                with open(log_path, "a", encoding="utf-8", errors="replace") as lf:
                    lf.write(f"\n[MusePcAgent 监控异常] {exc}\n")
            except OSError:
                pass
        finally:
            timer.cancel()
            with _ACTIVE_TASKS_LOCK:
                _ACTIVE_TASK_PROCS.pop(task_id, None)
                stopped_by_user = task_id in _STOPPED_TASK_IDS
                _STOPPED_TASK_IDS.discard(task_id)

        duration_sec = round(time.monotonic() - started_mono, 2)
        rc = proc.returncode
        if stopped_by_user:
            status = "stopped"
        elif timed_out:
            status = "timeout"
        elif rc == 0:
            status = "succeeded"
        else:
            status = "failed"

        tail = _read_log_tail(str(log_path), tail_lines=25, max_chars=1200)
        finished_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        update_background_task(
            task_id,
            status=status,
            returncode=rc,
            finished_at=finished_at,
            duration_sec=duration_sec,
            summary=tail,
        )
        if notify_wechat and status != "stopped":
            status_cn = {
                "succeeded": "✅ 已完成",
                "failed": "❌ 执行失败",
                "timeout": "⏰ 执行超时",
            }.get(status, status)
            msg = (
                f"任务单号：{task_id}\n"
                f"标题：{title}\n"
                f"目录：{cwd_path}\n"
                f"状态：{status_cn}（Exit={rc}，耗时 {duration_sec:.1f}s）\n"
                f"--- 最近输出 ---\n{tail or '（无输出）'}"
            )
            _push_wechat_notification(f"后台任务 {status_cn}｜{title[:28]}", msg)

    t = threading.Thread(target=_watch_shell_task, name=f"task-{task_id}", daemon=True)
    t.start()

    return {
        "status": "running",
        "task_id": task_id,
        "kind": "shell",
        "title": title,
        "cwd": str(cwd_path),
        "pid": proc.pid,
        "log_path": str(log_path),
        "notify_wechat": notify_wechat,
    }


def _find_agy_exe() -> Optional[str]:
    env_p = os.getenv("ANTIGRAVITY_CLI_PATH", "").strip()
    if env_p:
        exp = Path(os.path.expandvars(env_p))
        if exp.exists():
            return str(exp)
    default_p = Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
    if default_p.exists():
        return str(default_p)
    return shutil.which("agy") or shutil.which("agy.exe")


def _inspect_antigravity_status() -> dict[str, Any]:
    exe = _find_agy_exe()
    if not exe:
        return {
            "installed": False,
            "exe_path": "",
            "version": "",
            "logged_in": False,
            "setup_hint": "请在本机 PowerShell 执行: irm https://antigravity.google/cli/install.ps1 | iex ，然后执行 agy login 登录。",
        }
    version = ""
    try:
        vr = subprocess.run(
            [exe, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            creationflags=_CREATE_NO_WINDOW,
        )
        version = (vr.stdout or vr.stderr or "").strip().splitlines()[0][:80] if (vr.stdout or vr.stderr) else ""
    except Exception:
        version = ""

    logged_in = False
    login_detail = ""
    try:
        lr = subprocess.run(
            [exe, "login", "--status"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            creationflags=_CREATE_NO_WINDOW,
        )
        logged_in = lr.returncode == 0
        login_detail = (lr.stdout or lr.stderr or "").strip()[:200]
    except Exception as exc:
        login_detail = str(exc)

    return {
        "installed": True,
        "exe_path": exe,
        "version": version,
        "logged_in": logged_in,
        "login_detail": login_detail,
        "setup_hint": "" if logged_in else "请在电脑终端执行一次: agy login 完成 Google 账号授权后再确认派活。",
    }


def _launch_antigravity_task(dispatch: dict[str, Any]) -> dict[str, Any]:
    exe = _find_agy_exe()
    if not exe:
        raise RuntimeError("未找到官方 agy CLI")
    cwd_path = normalize_path(dispatch["cwd"])
    timeout_min_raw = os.getenv("ANTIGRAVITY_TIMEOUT_MINUTES", "20").strip()
    try:
        timeout_min = max(2, min(int(timeout_min_raw), 120))
    except ValueError:
        timeout_min = 20

    task_id = "TASK-" + uuid.uuid4().hex[:8].upper()
    logs_dir = get_data_dir() / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / f"task_{task_id}.log"
    out_json_path = logs_dir / f"agy_{task_id}_out.json"

    cmd_argv = [
        exe,
        "-p",
        dispatch["prompt"],
        "--output-format",
        "json",
        "--print-timeout",
        f"{timeout_min}m",
    ]
    model = (dispatch.get("model") or os.getenv("ANTIGRAVITY_DEFAULT_MODEL", "")).strip()
    effort = (dispatch.get("effort") or os.getenv("ANTIGRAVITY_DEFAULT_EFFORT", "")).strip()
    mode = os.getenv("ANTIGRAVITY_MODE", "").strip()
    if model:
        cmd_argv.extend(["--model", model])
    if effort:
        cmd_argv.extend(["--effort", effort])
    if mode:
        cmd_argv.extend(["--mode", mode])

    header = (
        f"TaskID: {task_id}\n"
        f"DispatchID: {dispatch['dispatch_id']}\n"
        f"Kind: antigravity\n"
        f"Title: {dispatch['title']}\n"
        f"CWD: {cwd_path}\n"
        f"StartedAt: {datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds')}\n"
        f"Prompt: {dispatch['prompt']}\n"
        f"{'=' * 60}\n[STDERR]\n"
    )
    log_path.write_text(header, encoding="utf-8", errors="replace")

    stdout_fh = open(out_json_path, "w", encoding="utf-8", errors="replace")
    stderr_fh = open(log_path, "a", encoding="utf-8", errors="replace")
    try:
        proc = subprocess.Popen(
            cmd_argv,
            cwd=str(cwd_path),
            stdin=subprocess.DEVNULL,
            stdout=stdout_fh,
            stderr=stderr_fh,
            creationflags=_CREATE_NO_WINDOW,
        )
    except Exception:
        stdout_fh.close()
        stderr_fh.close()
        raise

    started_mono = time.monotonic()
    create_background_task(
        task_id=task_id,
        kind="antigravity",
        title=dispatch["title"],
        cwd=str(cwd_path),
        command=f"agy -p ({dispatch['dispatch_id']})",
        pid=proc.pid,
        log_path=str(log_path),
        notify_wechat=True,
    )
    with _ACTIVE_TASKS_LOCK:
        _ACTIVE_TASK_PROCS[task_id] = proc

    def _watch_agy_task() -> None:
        timed_out = False

        def _on_timeout() -> None:
            nonlocal timed_out
            timed_out = True
            _terminate_proc_tree(proc.pid)

        timer = threading.Timer(float(timeout_min * 60 + 60), _on_timeout)
        timer.daemon = True
        timer.start()
        try:
            proc.wait()
        finally:
            timer.cancel()
            try:
                stdout_fh.close()
            except OSError:
                pass
            try:
                stderr_fh.close()
            except OSError:
                pass
            with _ACTIVE_TASKS_LOCK:
                _ACTIVE_TASK_PROCS.pop(task_id, None)
                stopped_by_user = task_id in _STOPPED_TASK_IDS
                _STOPPED_TASK_IDS.discard(task_id)

        duration_sec = round(time.monotonic() - started_mono, 2)
        rc = proc.returncode
        raw_out = ""
        try:
            if out_json_path.exists():
                raw_out = out_json_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            raw_out = ""

        conv_id = ""
        agy_status = ""
        response_text = ""
        err_text = ""
        parsed_ok = False
        if raw_out:
            try:
                env_obj = json.loads(raw_out)
                if isinstance(env_obj, dict):
                    parsed_ok = True
                    conv_id = str(env_obj.get("conversation_id") or "")
                    agy_status = str(env_obj.get("status") or "").upper()
                    response_text = str(env_obj.get("response") or "").strip()
                    err_text = str(env_obj.get("error") or "").strip()
            except Exception:
                response_text = raw_out

        if stopped_by_user:
            final_status = "stopped"
        elif timed_out:
            final_status = "timeout"
        elif parsed_ok:
            final_status = "succeeded" if (rc == 0 and agy_status == "SUCCESS") else "failed"
        else:
            final_status = "succeeded" if rc == 0 else "failed"

        try:
            with open(log_path, "a", encoding="utf-8", errors="replace") as lf:
                lf.write(f"\n{'=' * 60}\n[ANTIGRAVITY RESULT]\n")
                lf.write(f"Status: {final_status} (agy_status={agy_status or 'n/a'}, exit={rc}, conv_id={conv_id})\n")
                if err_text:
                    lf.write(f"Error: {err_text}\n")
                if response_text:
                    lf.write(f"\n{response_text}\n")
        except OSError:
            pass

        summary_src = response_text or err_text or _read_log_tail(str(log_path), tail_lines=20, max_chars=1200)
        summary_short = summary_src[:1200]
        finished_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        update_background_task(
            task_id,
            status=final_status,
            returncode=rc,
            finished_at=finished_at,
            duration_sec=duration_sec,
            summary=summary_short,
            conversation_id=conv_id,
        )
        if final_status != "stopped":
            status_cn = {
                "succeeded": "✅ 已完成",
                "failed": "❌ 执行失败",
                "timeout": "⏰ 执行超时",
            }.get(final_status, final_status)
            conv_line = f"\n会话 ID：{conv_id}" if conv_id else ""
            msg = (
                f"派活单：{dispatch['dispatch_id']}（任务 {task_id}）\n"
                f"项目目录：{cwd_path}\n"
                f"状态：{status_cn}（耗时 {duration_sec:.1f}s）{conv_line}\n"
                f"--- 结果摘要 ---\n{summary_short or '（无文本输出，可发「任务日志 ' + task_id + '」查看详情）'}"
            )
            _push_wechat_notification(f"Antigravity {status_cn}｜{dispatch['title'][:24]}", msg)

    t = threading.Thread(target=_watch_agy_task, name=f"agy-{task_id}", daemon=True)
    t.start()

    return {
        "status": "running",
        "dispatch_id": dispatch["dispatch_id"],
        "task_id": task_id,
        "title": dispatch["title"],
        "cwd": str(cwd_path),
        "pid": proc.pid,
        "log_path": str(log_path),
    }


ACTION_DISPATCHERS = {
    "files.list": _exec_list,
    "files.search": _exec_search,
    "files.read": _exec_read,
    "files.download_raw": _exec_download_raw,
    "files.upload_inbox": _exec_upload_inbox,
    "files.write": _exec_write,
    "files.patch": _exec_patch,
    "files.mkdir": _exec_mkdir,
    "files.move": _exec_move,
    "files.copy": _exec_copy,
    "files.delete": _exec_delete,
    "files.restore_backup": _exec_restore_backup,
    "commands.run": _exec_run_command,
    "tasks.start": _exec_start_task,
}


def _run_with_policy(
    request: Request,
    action: str,
    decision: PolicyDecision,
    payload: dict[str, Any],
    summary: str,
) -> Any:
    client_ip = request.client.host if request.client else ""
    gated = _handle_policy_gate(decision, action, payload, summary, client_ip)
    if gated is not None:
        return gated

    res = ACTION_DISPATCHERS[action](payload)
    log_audit(action, decision.level, "executed", decision.targets, summary, client_ip)
    return res


# -------------------- HTTP 路由 --------------------


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "service": "muse-pc-agent", "totp_configured": bool(_get_totp_secret())}


@app.get("/api/v1/pc/status", dependencies=[Depends(verify_agent_secret)])
def pc_status() -> dict[str, Any]:
    vm = psutil.virtual_memory()
    cpu_pct = psutil.cpu_percent(interval=0.4)
    disks = []
    for part in psutil.disk_partitions(all=False):
        try:
            usage = psutil.disk_usage(part.mountpoint)
            disks.append(
                {
                    "drive": part.mountpoint,
                    "total_gb": round(usage.total / (1024**3), 1),
                    "free_gb": round(usage.free / (1024**3), 1),
                    "used_percent": usage.percent,
                }
            )
        except OSError:
            continue

    battery_info = None
    bat = psutil.sensors_battery()
    if bat:
        battery_info = {"percent": bat.percent, "plugged_in": bat.power_plugged}

    gpu_info = None
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,temperature.gpu,utilization.gpu,memory.used,memory.total,power.draw", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if r.returncode == 0 and r.stdout.strip():
            gpu_info = r.stdout.strip()
    except Exception:
        pass

    top_procs = []
    for p in sorted(psutil.process_iter(["pid", "name", "memory_info"]), key=lambda x: (x.info.get("memory_info").rss if x.info.get("memory_info") else 0), reverse=True)[:8]:
        mi = p.info.get("memory_info")
        top_procs.append({"pid": p.info["pid"], "name": p.info["name"], "ram_mb": round((mi.rss if mi else 0) / (1024**2), 1)})

    return {
        "status": "ok",
        "cpu_percent": cpu_pct,
        "memory": {"total_gb": round(vm.total / (1024**3), 1), "used_percent": vm.percent, "available_gb": round(vm.available / (1024**3), 1)},
        "disks": disks,
        "battery": battery_info,
        "gpu": gpu_info,
        "tailremote": _inspect_tailremote_status(),
        "top_memory_processes": top_procs,
    }


# -------------------- 路径别名本 / Taildrop / 指定窗口截屏辅助 --------------------

_TAILSCALE_CLI_CANDIDATES = (
    r"C:\Program Files\Tailscale\tailscale.exe",
    r"C:\Program Files (x86)\Tailscale\tailscale.exe",
)

_WINDOW_QUERY_ALIASES: dict[str, tuple[str, ...]] = {
    "vscode": ("code.exe", "visual studio code"),
    "vs code": ("code.exe", "visual studio code"),
    "code": ("code.exe", "visual studio code"),
    "浏览器": ("chrome.exe", "msedge.exe", "firefox.exe", "chrome", "edge"),
    "chrome": ("chrome.exe", "google chrome"),
    "edge": ("msedge.exe", "microsoft edge"),
    "终端": ("windowsterminal.exe", "powershell.exe", "pwsh.exe", "cmd.exe"),
    "powershell": ("powershell.exe", "pwsh.exe", "windowsterminal.exe"),
    "cmd": ("cmd.exe", "windowsterminal.exe"),
    "微信": ("weixin.exe", "wechat.exe", "微信"),
    "wechat": ("weixin.exe", "wechat.exe", "微信"),
    "keil": ("uv4.exe", "keil", "uvision"),
    "资源管理器": ("explorer.exe",),
    "桌面": ("explorer.exe",),
    "记事本": ("notepad.exe",),
}


def _default_path_aliases() -> dict[str, str]:
    home = Path.home()
    return {
        "桌面": str(home / "Desktop"),
        "desktop": str(home / "Desktop"),
        "下载": str(home / "Downloads"),
        "downloads": str(home / "Downloads"),
        "文档": str(home / "Documents"),
        "documents": str(home / "Documents"),
        "收件箱": r"D:\Inbox",
        "inbox": r"D:\Inbox",
    }


def _aliases_file_path() -> Path:
    return get_data_dir() / "path_aliases.json"


def _load_path_aliases() -> dict[str, str]:
    aliases = _default_path_aliases()
    fp = _aliases_file_path()
    if fp.exists():
        try:
            raw = json.loads(fp.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    sk = str(k).strip()
                    sv = str(v).strip()
                    if sk and sv:
                        aliases[sk] = sv
        except Exception:
            pass
    return aliases


def _save_path_aliases(aliases: dict[str, str]) -> None:
    fp = _aliases_file_path()
    fp.write_text(json.dumps(aliases, ensure_ascii=False, indent=2), encoding="utf-8")


def _resolve_alias_path(raw_path: str) -> str:
    if not raw_path or not raw_path.strip():
        return raw_path
    text = raw_path.strip()
    if text.startswith("\\\\"):
        return text
    # 已是绝对盘符路径则直接返回
    if len(text) >= 2 and text[1] == ":" and text[0].isalpha():
        return text

    cleaned = text.lstrip("@").strip()
    parts = cleaned.replace("/", "\\").split("\\", 1)
    head = parts[0].strip()
    tail = parts[1].lstrip("\\") if len(parts) > 1 else ""
    if not head:
        return raw_path

    aliases = _load_path_aliases()
    head_low = head.lower()
    for alias_name, target_dir in aliases.items():
        if alias_name.lower() == head_low:
            base = target_dir.rstrip("\\/")
            return f"{base}\\{tail}" if tail else base
    return raw_path


def _find_tailscale_exe() -> Optional[str]:
    for cand in _TAILSCALE_CLI_CANDIDATES:
        if Path(cand).exists():
            return cand
    found = shutil.which("tailscale") or shutil.which("tailscale.exe")
    return found


def _detect_taildrop_peer(requested_peer: str = "") -> str:
    if requested_peer and requested_peer.strip():
        return requested_peer.strip().rstrip(":")
    env_peer = os.getenv("TAILDROP_DEFAULT_PEER", "").strip()
    if env_peer:
        return env_peer.rstrip(":")

    ts_exe = _find_tailscale_exe()
    if not ts_exe:
        return ""
    try:
        proc = subprocess.run(
            [ts_exe, "status", "--json"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=8,
        )
        if proc.returncode != 0:
            return ""
        data = json.loads(proc.stdout)
        peers = list((data.get("Peer") or {}).values())
        # 优先选择手机（android / ios）且在线的设备
        ranked = sorted(
            peers,
            key=lambda p: (
                0 if str(p.get("OS") or "").lower() in ("android", "ios") else 1,
                0 if p.get("Online") else 1,
            ),
        )
        for peer in ranked:
            os_name = str(peer.get("OS") or "").lower()
            if os_name in ("android", "ios"):
                host = str(peer.get("HostName") or "").strip()
                dns = str(peer.get("DNSName") or "").split(".")[0].strip()
                if dns or host:
                    return dns or host
        for peer in ranked:
            if peer.get("Online"):
                host = str(peer.get("HostName") or "").strip()
                dns = str(peer.get("DNSName") or "").split(".")[0].strip()
                if dns or host:
                    return dns or host
    except Exception:
        return ""
    return ""


def _send_file_via_taildrop(target: Path, requested_peer: str = "") -> dict[str, Any]:
    ts_exe = _find_tailscale_exe()
    if not ts_exe:
        return {"sent": False, "via": "taildrop", "detail": "本机未找到 tailscale.exe"}
    peer = _detect_taildrop_peer(requested_peer)
    if not peer:
        return {"sent": False, "via": "taildrop", "detail": "未找到可用的 Taildrop 目标设备（手机/其他电脑）"}

    size_bytes = target.stat().st_size
    size_mb = round(size_bytes / (1024 * 1024), 2)
    try:
        proc = subprocess.run(
            [ts_exe, "file", "cp", str(target), f"{peer}:"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=300,
        )
    except subprocess.TimeoutExpired:
        return {"sent": False, "via": "taildrop", "peer": peer, "size_mb": size_mb, "detail": f"Taildrop 发送超时（{size_mb} MB → {peer}）"}
    except Exception as exc:
        return {"sent": False, "via": "taildrop", "peer": peer, "size_mb": size_mb, "detail": str(exc)}

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[:300]
        return {"sent": False, "via": "taildrop", "peer": peer, "size_mb": size_mb, "detail": f"Taildrop 发送失败：{err}"}

    return {
        "sent": True,
        "via": "taildrop",
        "peer": peer,
        "filename": target.name,
        "size_bytes": size_bytes,
        "size_mb": size_mb,
        "path": str(target),
        "detail": f"已通过 Taildrop 直传至 {peer}（{size_mb} MB）",
    }


def _enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _list_visible_windows() -> list[dict[str, Any]]:
    _enable_dpi_awareness()
    user32 = ctypes.windll.user32
    dwmapi = getattr(ctypes.windll, "dwmapi", None)
    results: list[dict[str, Any]] = []

    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)

    def _callback(hwnd: int, _lparam: int) -> bool:
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()
            if not title or title in {"Program Manager", "Settings", "Windows Input Experience"}:
                return True

            # 跳过被 DWM 挂起/隐藏的 UWP 幽灵窗口
            if dwmapi is not None:
                cloaked = ctypes.c_int(0)
                if dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0:
                    if cloaked.value != 0:
                        return True

            rect = ctypes.wintypes.RECT()
            got_rect = False
            if dwmapi is not None:
                if dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(rect), ctypes.sizeof(rect)) == 0:
                    got_rect = True
            if not got_rect:
                user32.GetWindowRect(hwnd, ctypes.byref(rect))

            w = rect.right - rect.left
            h = rect.bottom - rect.top
            minimized = bool(user32.IsIconic(hwnd))
            if not minimized and (w < 120 or h < 80):
                return True

            pid = ctypes.wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            proc_name = ""
            if pid.value:
                try:
                    proc_name = psutil.Process(pid.value).name()
                except Exception:
                    proc_name = ""

            results.append(
                {
                    "hwnd": int(hwnd),
                    "title": title,
                    "process": proc_name,
                    "pid": int(pid.value),
                    "minimized": minimized,
                    "rect": [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)],
                    "width": int(w),
                    "height": int(h),
                }
            )
        except Exception:
            pass
        return True

    user32.EnumWindows(EnumWindowsProc(_callback), 0)
    return results


def _match_window(windows: list[dict[str, Any]], query: str) -> Optional[dict[str, Any]]:
    q = query.strip().lower()
    if not q:
        return None
    hints = list(_WINDOW_QUERY_ALIASES.get(q, ()))
    # 标题完全/包含匹配优先
    for w in windows:
        if q in w["title"].lower():
            return w
    # 进程名或别名关键词匹配
    for w in windows:
        pl = w["process"].lower()
        tl = w["title"].lower()
        if q in pl:
            return w
        if any(h in pl or h in tl for h in hints):
            return w
    return None


@app.post("/api/v1/pc/screenshot", dependencies=[Depends(verify_agent_secret)])
def pc_screenshot(req: ScreenshotRequest, request: Request):
    client_ip = request.client.host if request.client else ""
    captured_window = ""
    if req.window_query and req.window_query.strip():
        windows = _list_visible_windows()
        target_win = _match_window(windows, req.window_query)
        if not target_win:
            names = [f"{w['title']} ({w['process']})" for w in windows[:10]]
            raise HTTPException(
                status_code=404,
                detail=f"未找到匹配「{req.window_query}」的可见窗口。当前窗口：{'; '.join(names) or '无'}",
            )
        hwnd = target_win["hwnd"]
        user32 = ctypes.windll.user32
        dwmapi = getattr(ctypes.windll, "dwmapi", None)
        if target_win["minimized"]:
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            time.sleep(0.25)
        try:
            user32.SetForegroundWindow(hwnd)
            time.sleep(0.18)
        except Exception:
            pass
        rect = ctypes.wintypes.RECT()
        got_rect = False
        if dwmapi is not None and dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(rect), ctypes.sizeof(rect)) == 0:
            got_rect = True
        if not got_rect:
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
        bbox = (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
        if bbox[2] - bbox[0] < 50 or bbox[3] - bbox[1] < 50:
            raise HTTPException(status_code=409, detail=f"窗口「{target_win['title']}」当前尺寸异常，无法截取")
        img = ImageGrab.grab(bbox=bbox, all_screens=True)
        captured_window = target_win["title"]
    else:
        img = ImageGrab.grab(all_screens=req.all_screens)

    if img.mode != "RGB":
        img = img.convert("RGB")
    if img.width > req.max_width:
        new_h = max(1, int(img.height * (req.max_width / img.width)))
        img = img.resize((req.max_width, new_h), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=req.quality, optimize=True)
    raw = buf.getvalue()
    fname = f"pc_screenshot_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jpg"
    desc = f"截取窗口「{captured_window}」" if captured_window else "截取电脑桌面"
    log_audit("pc.screenshot", "L1", "executed", [captured_window or fname], f"{desc} {img.width}x{img.height} ({len(raw)} bytes)", client_ip)
    headers = {
        "X-Original-Filename": fname,
        "X-Image-Dimensions": f"{img.width}x{img.height}",
    }
    if captured_window:
        headers["X-Captured-Window"] = urllib.parse.quote(captured_window)
    return Response(content=raw, media_type="image/jpeg", headers=headers)


@app.get("/api/v1/pc/windows", dependencies=[Depends(verify_agent_secret)])
def pc_windows() -> dict[str, Any]:
    wins = _list_visible_windows()
    return {"status": "ok", "count": len(wins), "windows": wins}


@app.get("/api/v1/pc/aliases", dependencies=[Depends(verify_agent_secret)])
def pc_aliases_get() -> dict[str, Any]:
    aliases = _load_path_aliases()
    return {"status": "ok", "count": len(aliases), "aliases": aliases}


@app.post("/api/v1/pc/aliases", dependencies=[Depends(verify_agent_secret)])
def pc_aliases_manage(req: PathAliasManageRequest, request: Request) -> dict[str, Any]:
    client_ip = request.client.host if request.client else ""
    aliases = _load_path_aliases()
    if req.action == "list":
        return {"status": "ok", "count": len(aliases), "aliases": aliases}

    name = req.alias.strip().lstrip("@")
    if not name:
        raise HTTPException(status_code=400, detail="alias 不能为空")

    if req.action == "delete":
        removed = aliases.pop(name, None)
        if removed is None:
            for k in list(aliases.keys()):
                if k.lower() == name.lower():
                    removed = aliases.pop(k)
                    name = k
                    break
        if removed is None:
            raise HTTPException(status_code=404, detail=f"未找到别名: {name}")
        _save_path_aliases(aliases)
        log_audit("pc.aliases", "L1", "executed", [name], f"删除路径别名 {name} -> {removed}", client_ip)
        return {"status": "ok", "action": "delete", "alias": name, "aliases": aliases}

    resolved_target = _resolve_alias_path(req.path)
    p = normalize_path(resolved_target)
    aliases[name] = str(p)
    _save_path_aliases(aliases)
    log_audit("pc.aliases", "L1", "executed", [name, str(p)], f"设置路径别名 {name} -> {p}", client_ip)
    return {"status": "ok", "action": "set", "alias": name, "path": str(p), "aliases": aliases}


def _inspect_tailremote_status() -> dict[str, Any]:
    svc_status = "unknown"
    try:
        svc = psutil.win_service_get("TailRemote")
        svc_status = str(svc.status() or "unknown").lower()
    except psutil.NoSuchProcess:
        svc_status = "not_found"
    except Exception:
        svc_status = "unknown"

    port_listening = False
    try:
        for conn in psutil.net_connections(kind="tcp"):
            if conn.status == psutil.CONN_LISTEN and conn.laddr and conn.laddr.port == 7443:
                port_listening = True
                break
    except Exception:
        port_listening = False

    return {
        "service_status": svc_status,
        "port_7443_listening": port_listening,
    }


@app.post("/api/v1/pc/lock", dependencies=[Depends(verify_agent_secret)])
def pc_lock(request: Request):
    client_ip = request.client.host if request.client else ""
    ok = _lock_workstation_os()
    log_audit("pc.lock", "L1", "executed" if ok else "failed", ["WorkStation"], f"远程锁定 Windows 屏幕 (ok={ok})", client_ip)
    return {"status": "ok" if ok else "error", "locked": ok}


@app.post("/api/v1/pc/restart_tailremote", dependencies=[Depends(verify_agent_secret)])
def pc_restart_tailremote(request: Request):
    client_ip = request.client.host if request.client else ""
    before = _inspect_tailremote_status()
    if before["service_status"] == "not_found":
        detail = "未检测到名为 TailRemote 的 Windows 服务。"
        log_audit("pc.restart_tailremote", "L1", "failed", ["TailRemote"], detail, client_ip)
        return {"status": "error", "restarted": False, "detail": detail, "tailremote": before}

    def _run_sc(action: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["sc.exe", action, "TailRemote"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
        )

    def _is_access_denied(proc: subprocess.CompletedProcess[str]) -> bool:
        out = f"{proc.stdout}\n{proc.stderr}".lower()
        return proc.returncode == 5 or "error 5" in out or "access is denied" in out or "拒绝访问" in out

    stop_res = _run_sc("stop")
    if _is_access_denied(stop_res):
        detail = (
            "当前普通用户权限不足，请以管理员身份运行一次 "
            r"<MusePcAgent>\setup-tailremote-recovery.ps1 "
            "启用崩溃自愈与远控重启授权。"
        )
        log_audit("pc.restart_tailremote", "L1", "permission_required", ["TailRemote"], detail, client_ip)
        return {"status": "permission_required", "restarted": False, "detail": detail, "tailremote": _inspect_tailremote_status()}

    # 等待服务停止（最多 6 秒；返回码 1062 表示服务本来就未运行）
    if stop_res.returncode not in (0, 1062):
        time.sleep(0.5)
    deadline = time.monotonic() + 6.0
    while time.monotonic() < deadline:
        st = _inspect_tailremote_status()
        if st["service_status"] in ("stopped", "not_found"):
            break
        time.sleep(0.4)

    start_res = _run_sc("start")
    if _is_access_denied(start_res):
        detail = (
            "当前普通用户权限不足，请以管理员身份运行一次 "
            r"<MusePcAgent>\setup-tailremote-recovery.ps1 "
            "启用崩溃自愈与远控重启授权。"
        )
        log_audit("pc.restart_tailremote", "L1", "permission_required", ["TailRemote"], detail, client_ip)
        return {"status": "permission_required", "restarted": False, "detail": detail, "tailremote": _inspect_tailremote_status()}

    deadline = time.monotonic() + 8.0
    after = _inspect_tailremote_status()
    while time.monotonic() < deadline:
        after = _inspect_tailremote_status()
        if after["service_status"] == "running" and after["port_7443_listening"]:
            break
        time.sleep(0.5)

    ok = after["service_status"] == "running" and after["port_7443_listening"]
    detail = (
        "TailRemote 服务已重启并恢复 7443 端口监听。"
        if ok
        else f"已执行重启，但当前状态仍为 {after['service_status']}（7443 监听={after['port_7443_listening']}），start_rc={start_res.returncode}。"
    )
    log_audit("pc.restart_tailremote", "L1", "executed" if ok else "failed", ["TailRemote"], detail, client_ip)
    return {"status": "ok" if ok else "error", "restarted": ok, "tailremote": after, "detail": detail}


@app.post("/api/v1/files/upload_inbox", dependencies=[Depends(verify_agent_secret)])
def files_upload_inbox(req: UploadInboxRequest, request: Request):
    safe_name = _safe_inbox_filename(req.filename)
    target_dir = _resolve_alias_path(req.target_dir)
    dst_preview = str(normalize_path(target_dir) / safe_name)
    decision = evaluate_path_operation("write", [dst_preview])
    payload = req.model_dump()
    payload["target_dir"] = target_dir
    return _run_with_policy(request, "files.upload_inbox", decision, payload, f"存入微信接收文件 {dst_preview}")


@app.post("/api/v1/files/list", dependencies=[Depends(verify_agent_secret)])
def files_list(req: ListRequest, request: Request):
    resolved = _resolve_alias_path(req.path)
    decision = evaluate_path_operation("read", [resolved])
    payload = req.model_dump()
    payload["path"] = resolved
    return _run_with_policy(request, "files.list", decision, payload, f"列出目录 {resolved}")


@app.post("/api/v1/files/search", dependencies=[Depends(verify_agent_secret)])
def files_search(req: SearchRequest, request: Request):
    resolved = _resolve_alias_path(req.root_path)
    decision = evaluate_path_operation("read", [resolved])
    payload = req.model_dump()
    payload["root_path"] = resolved
    return _run_with_policy(request, "files.search", decision, payload, f"搜索目录 {resolved}")


@app.post("/api/v1/files/read", dependencies=[Depends(verify_agent_secret)])
def files_read(req: ReadRequest, request: Request):
    resolved = _resolve_alias_path(req.path)
    decision = evaluate_path_operation("read", [resolved])
    payload = req.model_dump()
    payload["path"] = resolved
    return _run_with_policy(request, "files.read", decision, payload, f"读取文件 {resolved}")


@app.post("/api/v1/files/download_raw", dependencies=[Depends(verify_agent_secret)])
def files_download_raw(req: DownloadRawRequest, request: Request):
    client_ip = request.client.host if request.client else ""
    resolved = _resolve_alias_path(req.path)
    decision = evaluate_path_operation("read", [resolved])
    payload = req.model_dump()
    payload["path"] = resolved
    gated = _handle_policy_gate(
        decision,
        "files.download_raw",
        payload,
        f"下载原始文件回传微信 {resolved}",
        client_ip,
    )
    if gated is not None:
        return gated

    target = normalize_path(resolved)
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail=f"文件不存在: {target}")
    size_bytes = target.stat().st_size
    if size_bytes > 20 * 1024 * 1024:
        if req.auto_taildrop:
            td = _send_file_via_taildrop(target, req.taildrop_peer)
            log_audit(
                "files.send_taildrop",
                decision.level,
                "executed" if td.get("sent") else "failed",
                decision.targets,
                f"超20MB自动Taildrop {target} ({size_bytes} bytes) -> {td.get('peer', '?')}",
                client_ip,
            )
            return JSONResponse(status_code=200 if td.get("sent") else 502, content={"status": "ok" if td.get("sent") else "error", **td})
        raise HTTPException(
            status_code=413,
            detail=f"文件大小 {round(size_bytes / (1024 * 1024), 2)} MB 超过企业微信 20 MB 单文件发送上限",
        )

    log_audit(
        "files.download_raw",
        decision.level,
        "executed",
        decision.targets,
        f"下载原始文件 {resolved} ({size_bytes} bytes)",
        client_ip,
    )
    return FileResponse(
        path=str(target),
        filename=target.name,
        media_type="application/octet-stream",
        headers={
            "X-Original-Filename": urllib.parse.quote(target.name),
            "X-File-Size": str(size_bytes),
        },
    )


@app.post("/api/v1/files/send_taildrop", dependencies=[Depends(verify_agent_secret)])
def files_send_taildrop(req: SendTaildropRequest, request: Request):
    client_ip = request.client.host if request.client else ""
    resolved = _resolve_alias_path(req.path)
    decision = evaluate_path_operation("read", [resolved])
    payload = req.model_dump()
    payload["path"] = resolved
    gated = _handle_policy_gate(
        decision,
        "files.send_taildrop",
        payload,
        f"Taildrop 直传文件 {resolved}",
        client_ip,
    )
    if gated is not None:
        return gated
    target = normalize_path(resolved)
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail=f"文件不存在: {target}")
    td = _send_file_via_taildrop(target, req.peer)
    log_audit(
        "files.send_taildrop",
        decision.level,
        "executed" if td.get("sent") else "failed",
        decision.targets,
        f"Taildrop 直传 {target} -> {td.get('peer', '?')}",
        client_ip,
    )
    return JSONResponse(status_code=200 if td.get("sent") else 502, content={"status": "ok" if td.get("sent") else "error", **td})


@app.post("/api/v1/files/write", dependencies=[Depends(verify_agent_secret)])
def files_write(req: WriteRequest, request: Request):
    resolved = _resolve_alias_path(req.path)
    decision = evaluate_path_operation("write", [resolved])
    payload = req.model_dump()
    payload["path"] = resolved
    return _run_with_policy(request, "files.write", decision, payload, f"写入文件 {resolved}")


@app.post("/api/v1/files/patch", dependencies=[Depends(verify_agent_secret)])
def files_patch(req: PatchRequest, request: Request):
    resolved = _resolve_alias_path(req.path)
    decision = evaluate_path_operation("write", [resolved])
    payload = req.model_dump()
    payload["path"] = resolved
    return _run_with_policy(request, "files.patch", decision, payload, f"修改片段 {resolved}")


@app.post("/api/v1/files/mkdir", dependencies=[Depends(verify_agent_secret)])
def files_mkdir(req: MkdirRequest, request: Request):
    resolved = _resolve_alias_path(req.path)
    decision = evaluate_path_operation("write", [resolved])
    payload = req.model_dump()
    payload["path"] = resolved
    return _run_with_policy(request, "files.mkdir", decision, payload, f"新建目录 {resolved}")


@app.post("/api/v1/files/move", dependencies=[Depends(verify_agent_secret)])
def files_move(req: MoveRequest, request: Request):
    r_src = _resolve_alias_path(req.src)
    r_dst = _resolve_alias_path(req.dst)
    decision = evaluate_path_operation("write", [r_src, r_dst])
    payload = req.model_dump()
    payload["src"] = r_src
    payload["dst"] = r_dst
    return _run_with_policy(request, "files.move", decision, payload, f"移动/重命名 {r_src} -> {r_dst}")


@app.post("/api/v1/files/copy", dependencies=[Depends(verify_agent_secret)])
def files_copy(req: CopyRequest, request: Request):
    r_src = _resolve_alias_path(req.src)
    r_dst = _resolve_alias_path(req.dst)
    d_read = evaluate_path_operation("read", [r_src])
    d_write = evaluate_path_operation("write", [r_dst])
    if d_read.level == "L3":
        decision = d_read
    elif d_write.level == "L3":
        decision = d_write
    elif "L2" in (d_read.level, d_write.level):
        reasons = [d.reason for d in (d_read, d_write) if d.level == "L2"]
        decision = PolicyDecision("L2", "；".join(reasons), d_read.targets + d_write.targets)
    else:
        decision = PolicyDecision("L1", "常规文件备份复制（免验证）", d_read.targets + d_write.targets)
    payload = req.model_dump()
    payload["src"] = r_src
    payload["dst"] = r_dst
    return _run_with_policy(request, "files.copy", decision, payload, f"复制文件 {r_src} -> {r_dst}")


@app.post("/api/v1/files/delete", dependencies=[Depends(verify_agent_secret)])
def files_delete(req: DeleteRequest, request: Request):
    resolved = _resolve_alias_path(req.path)
    decision = evaluate_path_operation("write", [resolved])
    payload = req.model_dump()
    payload["path"] = resolved
    return _run_with_policy(request, "files.delete", decision, payload, f"软删除移入回收区 {resolved}")


@app.get("/api/v1/files/backups", dependencies=[Depends(verify_agent_secret)])
def files_backups(limit: int = 10) -> dict[str, Any]:
    items = list_recent_backups(limit)
    return {"status": "ok", "count": len(items), "items": items}


@app.post("/api/v1/files/undo_last", dependencies=[Depends(verify_agent_secret)])
def files_undo_last(request: Request):
    rec = get_latest_backup_record()
    if not rec:
        return {"status": "empty", "detail": "暂无可撤销的电脑文件修改备份记录。"}
    decision = evaluate_path_operation("write", [rec["original_path"]])
    return _run_with_policy(
        request,
        "files.restore_backup",
        decision,
        {"backup_id": rec["backup_id"]},
        f"一键撤销上次修改 {rec['backup_id']} -> {rec['original_path']}",
    )


@app.post("/api/v1/files/restore_backup", dependencies=[Depends(verify_agent_secret)])
def files_restore_backup(req: RestoreBackupRequest, request: Request):
    rec = get_backup_record(req.backup_id)
    if not rec:
        raise HTTPException(status_code=404, detail=f"未找到备份记录: {req.backup_id}")
    decision = evaluate_path_operation("write", [rec["original_path"]])
    return _run_with_policy(
        request,
        "files.restore_backup",
        decision,
        req.model_dump(),
        f"恢复备份 {req.backup_id} -> {rec['original_path']}",
    )


@app.post("/api/v1/commands/run", dependencies=[Depends(verify_agent_secret)])
def commands_run(req: RunCommandRequest, request: Request):
    resolved_cwd = _resolve_alias_path(req.cwd)
    decision = evaluate_command(req.command, resolved_cwd, req.shell)
    payload = req.model_dump()
    payload["cwd"] = resolved_cwd
    return _run_with_policy(
        request,
        "commands.run",
        decision,
        payload,
        f"执行命令 [{resolved_cwd}]: {req.command[:100]}",
    )


@app.get("/api/v1/approvals/pending", dependencies=[Depends(verify_agent_secret)])
def approvals_pending() -> dict[str, Any]:
    items = list_pending_approvals()
    return {"status": "ok", "count": len(items), "items": items}


@app.post("/api/v1/approvals/confirm", dependencies=[Depends(verify_agent_secret)])
def approvals_confirm(req: ConfirmApprovalRequest, request: Request) -> dict[str, Any]:
    client_ip = request.client.host if request.client else ""
    totp_secret = _get_totp_secret()
    if not totp_secret:
        raise HTTPException(status_code=500, detail="服务端未配置 TOTP_SECRET")

    rec = get_pending_approval(req.request_id)
    if not rec:
        raise HTTPException(status_code=404, detail=f"审批单不存在: {req.request_id}")

    if rec["status"] != "pending":
        raise HTTPException(status_code=409, detail=f"该审批单已被处理 ({rec['status']})，请勿重复提交")

    now_ts = int(datetime.now(timezone.utc).timestamp())
    if now_ts > rec["expires_at"]:
        mark_approval_status(req.request_id, "expired")
        raise HTTPException(status_code=410, detail=f"审批单 {req.request_id} 已过期（超过 3 分钟），请重新发起操作")

    clean_code = req.totp_code.strip().replace(" ", "")
    if not pyotp.TOTP(totp_secret).verify(clean_code, valid_window=1):
        log_audit(rec["action"], "L2", "totp_failed", (), f"{rec['summary']} | 验证码错误", client_ip, {"request_id": req.request_id})
        raise HTTPException(status_code=401, detail="6 位动态验证码错误或已过期，请核对手机 Authenticator 后重试")

    if not mark_approval_status(req.request_id, "approved"):
        raise HTTPException(status_code=409, detail="审批单并发冲突，已被占用")

    action = rec["action"]
    dispatcher = ACTION_DISPATCHERS.get(action)
    if not dispatcher:
        raise HTTPException(status_code=500, detail=f"未知动作类型: {action}")

    result = dispatcher(rec["payload"])
    log_audit(action, "L2", "approved_executed", (), rec["summary"], client_ip, {"request_id": req.request_id})
    return {
        "status": "approved_and_executed",
        "request_id": req.request_id,
        "action": action,
        "result": result,
    }


@app.get("/api/v1/audit/recent", dependencies=[Depends(verify_agent_secret)])
def audit_recent(limit: int = 30) -> dict[str, Any]:
    items = list_recent_audit(limit)
    return {"status": "ok", "count": len(items), "items": items}


# -------------------- 异步后台任务路由 --------------------


def _enrich_task_record(t: dict[str, Any]) -> dict[str, Any]:
    out = dict(t)
    if out.get("status") == "running" and out.get("started_ts"):
        out["elapsed_sec"] = round(max(0.0, datetime.now(timezone.utc).timestamp() - float(out["started_ts"])), 1)
    else:
        out["elapsed_sec"] = out.get("duration_sec")
    return out


@app.post("/api/v1/tasks/start", dependencies=[Depends(verify_agent_secret)])
def tasks_start(req: StartTaskRequest, request: Request):
    resolved_cwd = _resolve_alias_path(req.cwd)
    decision = evaluate_command(req.command, resolved_cwd, req.shell)
    payload = req.model_dump()
    payload["cwd"] = resolved_cwd
    title_show = req.title.strip() or req.command[:60]
    return _run_with_policy(
        request,
        "tasks.start",
        decision,
        payload,
        f"后台任务 [{resolved_cwd}]: {title_show}",
    )


@app.get("/api/v1/tasks", dependencies=[Depends(verify_agent_secret)])
def tasks_list(limit: int = 20) -> dict[str, Any]:
    items = [_enrich_task_record(x) for x in list_background_tasks(limit)]
    running_count = sum(1 for x in items if x.get("status") == "running")
    return {"status": "ok", "count": len(items), "running_count": running_count, "items": items}


@app.get("/api/v1/tasks/{task_id}", dependencies=[Depends(verify_agent_secret)])
def tasks_detail(task_id: str, tail_lines: int = 35) -> dict[str, Any]:
    rec = get_background_task(task_id)
    if not rec:
        raise HTTPException(status_code=404, detail=f"未找到后台任务: {task_id}")
    out = _enrich_task_record(rec)
    out["log_tail"] = _read_log_tail(rec.get("log_path") or "", tail_lines=tail_lines, max_chars=4000)
    return {"status": "ok", "task": out}


@app.post("/api/v1/tasks/{task_id}/stop", dependencies=[Depends(verify_agent_secret)])
def tasks_stop(task_id: str, request: Request) -> dict[str, Any]:
    client_ip = request.client.host if request.client else ""
    tid = task_id.strip().upper()
    rec = get_background_task(tid)
    if not rec:
        raise HTTPException(status_code=404, detail=f"未找到后台任务: {tid}")
    if rec.get("status") != "running":
        return {"status": rec.get("status"), "task_id": tid, "stopped": False, "detail": f"任务当前状态为 {rec.get('status')}，无需停止。"}

    with _ACTIVE_TASKS_LOCK:
        _STOPPED_TASK_IDS.add(tid)
        proc = _ACTIVE_TASK_PROCS.get(tid)
        pid = proc.pid if proc is not None else rec.get("pid")

    killed = _terminate_proc_tree(pid)
    finished_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    elapsed = round(max(0.0, datetime.now(timezone.utc).timestamp() - float(rec.get("started_ts") or 0)), 2)
    update_background_task(
        tid,
        status="stopped",
        finished_at=finished_at,
        duration_sec=elapsed,
        summary="用户主动停止任务",
    )
    log_audit("tasks.stop", "L1", "executed", [tid], f"停止后台任务 {tid} (pid={pid}, killed={killed})", client_ip)
    return {"status": "stopped", "task_id": tid, "stopped": True, "pid": pid, "killed": killed}


# -------------------- Antigravity 官方 CLI 强确认派活路由 --------------------


@app.get("/api/v1/antigravity/status", dependencies=[Depends(verify_agent_secret)])
def antigravity_status() -> dict[str, Any]:
    agy = _inspect_antigravity_status()
    pending = list_pending_dispatches()
    running = [_enrich_task_record(x) for x in list_background_tasks(20) if x.get("kind") == "antigravity" and x.get("status") == "running"]
    return {
        "status": "ok",
        "antigravity": agy,
        "pending_dispatches": pending,
        "running_tasks": running,
    }


@app.get("/api/v1/antigravity/pending", dependencies=[Depends(verify_agent_secret)])
def antigravity_pending() -> dict[str, Any]:
    items = list_pending_dispatches()
    return {"status": "ok", "count": len(items), "items": items}


@app.post("/api/v1/antigravity/propose", dependencies=[Depends(verify_agent_secret)])
def antigravity_propose(req: AntigravityProposeRequest, request: Request):
    """只生成待确认派活单，绝不直接启动 Antigravity。"""
    client_ip = request.client.host if request.client else ""
    resolved_cwd = _resolve_alias_path(req.cwd)
    decision = evaluate_path_operation("write", [resolved_cwd])
    if decision.level == "L3":
        log_audit("antigravity.propose", "L3", "blocked_l3", decision.targets, f"{req.title} | {decision.reason}", client_ip)
        raise HTTPException(status_code=403, detail=f"【L3 永久禁区拦截】{decision.reason}")

    cwd_path = normalize_path(resolved_cwd)
    if not cwd_path.exists() or not cwd_path.is_dir():
        raise HTTPException(status_code=404, detail=f"项目目录不存在: {cwd_path}")

    dispatch = create_agent_dispatch(
        title=req.title.strip(),
        cwd=str(cwd_path),
        prompt=req.prompt.strip(),
        model=req.model,
        effort=req.effort,
        reason=req.reason,
        ttl_seconds=1800,
    )
    agy_info = _inspect_antigravity_status()
    log_audit(
        "antigravity.propose",
        decision.level,
        "pending_confirm",
        [str(cwd_path)],
        f"生成待确认派活单 {dispatch['dispatch_id']}：{dispatch['title']}",
        client_ip,
    )
    return {
        "status": "confirmation_required",
        "dispatch_id": dispatch["dispatch_id"],
        "title": dispatch["title"],
        "cwd": dispatch["cwd"],
        "prompt_preview": dispatch["prompt"][:300],
        "expires_at": dispatch["expires_at"],
        "agy_status": agy_info,
        "message": (
            f"已生成待确认派活单 {dispatch['dispatch_id']}，尚未启动 Antigravity。"
            f"请先向用户询问：是否需要交给电脑上的 Antigravity 来操作实现？"
            f"用户明确同意后才能调用确认接口或回复「确认派活 {dispatch['dispatch_id']}」。"
        ),
    }


@app.post("/api/v1/antigravity/confirm", dependencies=[Depends(verify_agent_secret)])
def antigravity_confirm(req: AntigravityConfirmRequest, request: Request):
    """仅在用户明确确认后，才调用本机官方 agy CLI 启动后台任务。"""
    client_ip = request.client.host if request.client else ""
    if not req.user_confirmed:
        return JSONResponse(
            status_code=400,
            content={"status": "confirmation_required", "detail": "必须由用户明确确认（user_confirmed=true）后才能启动 Antigravity。"},
        )

    did = req.dispatch_id.strip().upper()
    rec = get_agent_dispatch(did) if did else get_latest_pending_dispatch()
    if not rec:
        return JSONResponse(
            status_code=404,
            content={"status": "not_found", "detail": "未找到有效（未过期）的待确认 Antigravity 派活单。"},
        )

    now_ts = int(datetime.now(timezone.utc).timestamp())
    if rec["status"] != "pending_confirm":
        return JSONResponse(
            status_code=409,
            content={"status": "already_resolved", "dispatch_id": rec["dispatch_id"], "detail": f"派活单 {rec['dispatch_id']} 状态为 {rec['status']}，不可重复启动。"},
        )
    if now_ts > int(rec["expires_ts"]):
        resolve_agent_dispatch(rec["dispatch_id"], "expired")
        return JSONResponse(
            status_code=410,
            content={"status": "expired", "dispatch_id": rec["dispatch_id"], "detail": f"派活单 {rec['dispatch_id']} 已过期，请重新发起确认。"},
        )

    agy_info = _inspect_antigravity_status()
    if not agy_info.get("installed"):
        return JSONResponse(
            status_code=424,
            content={
                "status": "not_installed",
                "dispatch_id": rec["dispatch_id"],
                "detail": f"本机尚未安装官方 agy CLI，派活单 {rec['dispatch_id']} 已保留。{agy_info.get('setup_hint', '')}",
                "agy_status": agy_info,
            },
        )
    if not agy_info.get("logged_in"):
        return JSONResponse(
            status_code=401,
            content={
                "status": "not_logged_in",
                "dispatch_id": rec["dispatch_id"],
                "detail": f"本机 agy CLI 尚未登录 Google 账号，派活单 {rec['dispatch_id']} 已保留。{agy_info.get('setup_hint', '')}",
                "agy_status": agy_info,
            },
        )

    if not resolve_agent_dispatch(rec["dispatch_id"], "launching"):
        return JSONResponse(
            status_code=409,
            content={"status": "conflict", "dispatch_id": rec["dispatch_id"], "detail": "派活单并发冲突，已被处理。"},
        )

    try:
        launched = _launch_antigravity_task(rec)
    except Exception as exc:
        log_audit("antigravity.confirm", "L1", "failed", [rec["cwd"]], f"启动 {rec['dispatch_id']} 失败: {exc}", client_ip)
        raise HTTPException(status_code=500, detail=f"启动 Antigravity 失败: {exc}")

    # 回填 task_id 并将状态更新为 confirmed
    with _db_update_dispatch_confirmed(rec["dispatch_id"], launched["task_id"]):
        pass
    log_audit(
        "antigravity.confirm",
        "L1",
        "executed",
        [rec["cwd"]],
        f"用户确认启动 Antigravity {rec['dispatch_id']} -> {launched['task_id']}：{rec['title']}",
        client_ip,
    )
    return {
        "status": "started",
        **launched,
    }


@contextmanager
def _db_update_dispatch_confirmed(dispatch_id: str, task_id: str):
    from storage import db_conn

    with db_conn() as conn:
        conn.execute(
            "UPDATE agent_dispatches SET status = 'confirmed', task_id = ? WHERE dispatch_id = ?",
            (task_id, dispatch_id),
        )
    yield


@app.post("/api/v1/antigravity/cancel", dependencies=[Depends(verify_agent_secret)])
def antigravity_cancel(req: AntigravityCancelRequest, request: Request) -> dict[str, Any]:
    client_ip = request.client.host if request.client else ""
    did = req.dispatch_id.strip().upper()
    rec = get_agent_dispatch(did) if did else get_latest_pending_dispatch()
    if not rec:
        return {"status": "not_found", "cancelled": False, "detail": "当前没有待取消的 Antigravity 派活单。"}
    ok = resolve_agent_dispatch(rec["dispatch_id"], "cancelled")
    if ok:
        log_audit("antigravity.cancel", "L1", "executed", [rec["cwd"]], f"取消派活单 {rec['dispatch_id']}：{rec['title']}", client_ip)
    return {
        "status": "cancelled" if ok else rec["status"],
        "cancelled": ok,
        "dispatch_id": rec["dispatch_id"],
        "title": rec["title"],
    }
