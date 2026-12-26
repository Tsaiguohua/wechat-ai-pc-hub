"""Muse PC Agent：运行于 Windows 本地，经 Tailscale 安全服务于阿里云网关。"""

from __future__ import annotations

import base64
import ctypes
import fnmatch
import hmac
import io
import os
import shutil
import subprocess
import time
import urllib.parse
from contextlib import asynccontextmanager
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
    create_file_backup,
    create_pending_approval,
    get_backup_record,
    get_pending_approval,
    init_db,
    list_pending_approvals,
    list_recent_audit,
    log_audit,
    mark_approval_status,
    save_command_log,
    soft_delete_to_trash,
)

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="Muse PC Agent",
    version="1.0.0",
    description="Windows 本机执行代理（三层权限 L1/L2/L3 + TOTP 硬审批 + 自动快照备份）",
    lifespan=_lifespan,
)


def _get_allowed_ips() -> set[str]:
    raw = os.getenv("ALLOWED_CLIENT_IPS", "127.0.0.1,::1,100.118.255.108")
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
    path: str = Field(..., description="要回传的原始文件绝对路径（限制 <= 20 MB）")


class ScreenshotRequest(BaseModel):
    all_screens: bool = Field(default=False, description="是否捕获全部多屏画面（默认仅主屏）")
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


@app.post("/api/v1/pc/screenshot", dependencies=[Depends(verify_agent_secret)])
def pc_screenshot(req: ScreenshotRequest, request: Request):
    client_ip = request.client.host if request.client else ""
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
    log_audit("pc.screenshot", "L1", "executed", [fname], f"截取电脑桌面 {img.width}x{img.height} ({len(raw)} bytes)", client_ip)
    return Response(
        content=raw,
        media_type="image/jpeg",
        headers={
            "X-Original-Filename": fname,
            "X-Image-Dimensions": f"{img.width}x{img.height}",
        },
    )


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
            r"D:\StudySoftwares\MusePcAgent\setup-tailremote-recovery.ps1 "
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
            r"D:\StudySoftwares\MusePcAgent\setup-tailremote-recovery.ps1 "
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
    dst_preview = str(normalize_path(req.target_dir) / safe_name)
    decision = evaluate_path_operation("write", [dst_preview])
    return _run_with_policy(request, "files.upload_inbox", decision, req.model_dump(), f"存入微信接收文件 {dst_preview}")


@app.post("/api/v1/files/list", dependencies=[Depends(verify_agent_secret)])
def files_list(req: ListRequest, request: Request):
    decision = evaluate_path_operation("read", [req.path])
    return _run_with_policy(request, "files.list", decision, req.model_dump(), f"列出目录 {req.path}")


@app.post("/api/v1/files/search", dependencies=[Depends(verify_agent_secret)])
def files_search(req: SearchRequest, request: Request):
    decision = evaluate_path_operation("read", [req.root_path])
    return _run_with_policy(request, "files.search", decision, req.model_dump(), f"搜索目录 {req.root_path}")


@app.post("/api/v1/files/read", dependencies=[Depends(verify_agent_secret)])
def files_read(req: ReadRequest, request: Request):
    decision = evaluate_path_operation("read", [req.path])
    return _run_with_policy(request, "files.read", decision, req.model_dump(), f"读取文件 {req.path}")


@app.post("/api/v1/files/download_raw", dependencies=[Depends(verify_agent_secret)])
def files_download_raw(req: DownloadRawRequest, request: Request):
    client_ip = request.client.host if request.client else ""
    decision = evaluate_path_operation("read", [req.path])
    gated = _handle_policy_gate(
        decision,
        "files.download_raw",
        req.model_dump(),
        f"下载原始文件回传微信 {req.path}",
        client_ip,
    )
    if gated is not None:
        return gated

    target = normalize_path(req.path)
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail=f"文件不存在: {target}")
    size_bytes = target.stat().st_size
    if size_bytes > 20 * 1024 * 1024:
        raise HTTPException(
            status_code=413,
            detail=f"文件大小 {round(size_bytes / (1024 * 1024), 2)} MB 超过企业微信 20 MB 单文件发送上限",
        )

    log_audit(
        "files.download_raw",
        decision.level,
        "executed",
        decision.targets,
        f"下载原始文件 {req.path} ({size_bytes} bytes)",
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


@app.post("/api/v1/files/write", dependencies=[Depends(verify_agent_secret)])
def files_write(req: WriteRequest, request: Request):
    decision = evaluate_path_operation("write", [req.path])
    return _run_with_policy(request, "files.write", decision, req.model_dump(), f"写入文件 {req.path}")


@app.post("/api/v1/files/patch", dependencies=[Depends(verify_agent_secret)])
def files_patch(req: PatchRequest, request: Request):
    decision = evaluate_path_operation("write", [req.path])
    return _run_with_policy(request, "files.patch", decision, req.model_dump(), f"修改片段 {req.path}")


@app.post("/api/v1/files/mkdir", dependencies=[Depends(verify_agent_secret)])
def files_mkdir(req: MkdirRequest, request: Request):
    decision = evaluate_path_operation("write", [req.path])
    return _run_with_policy(request, "files.mkdir", decision, req.model_dump(), f"新建目录 {req.path}")


@app.post("/api/v1/files/move", dependencies=[Depends(verify_agent_secret)])
def files_move(req: MoveRequest, request: Request):
    decision = evaluate_path_operation("write", [req.src, req.dst])
    return _run_with_policy(request, "files.move", decision, req.model_dump(), f"移动/重命名 {req.src} -> {req.dst}")


@app.post("/api/v1/files/copy", dependencies=[Depends(verify_agent_secret)])
def files_copy(req: CopyRequest, request: Request):
    d_read = evaluate_path_operation("read", [req.src])
    d_write = evaluate_path_operation("write", [req.dst])
    if d_read.level == "L3":
        decision = d_read
    elif d_write.level == "L3":
        decision = d_write
    elif "L2" in (d_read.level, d_write.level):
        reasons = [d.reason for d in (d_read, d_write) if d.level == "L2"]
        decision = PolicyDecision("L2", "；".join(reasons), d_read.targets + d_write.targets)
    else:
        decision = PolicyDecision("L1", "常规文件备份复制（免验证）", d_read.targets + d_write.targets)
    return _run_with_policy(request, "files.copy", decision, req.model_dump(), f"复制文件 {req.src} -> {req.dst}")


@app.post("/api/v1/files/delete", dependencies=[Depends(verify_agent_secret)])
def files_delete(req: DeleteRequest, request: Request):
    decision = evaluate_path_operation("write", [req.path])
    return _run_with_policy(request, "files.delete", decision, req.model_dump(), f"软删除移入回收区 {req.path}")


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
    decision = evaluate_command(req.command, req.cwd, req.shell)
    return _run_with_policy(
        request,
        "commands.run",
        decision,
        req.model_dump(),
        f"执行命令 [{req.cwd}]: {req.command[:100]}",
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
