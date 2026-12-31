"""SQLite 审计日志、L2 待审批队列与自动快照备份/软删除存储层。"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

DEFAULT_DATA_DIR = Path(__file__).resolve().parent / "data"


def get_data_dir() -> Path:
    d = Path(os.getenv("MUSE_DATA_DIR", str(DEFAULT_DATA_DIR))).resolve()
    (d / "_MuseBackups").mkdir(parents=True, exist_ok=True)
    (d / "_MuseTrash").mkdir(parents=True, exist_ok=True)
    (d / "logs").mkdir(parents=True, exist_ok=True)
    return d


def get_db_path() -> Path:
    return get_data_dir() / "audit.db"


@contextmanager
def db_conn():
    conn = sqlite3.connect(str(get_db_path()), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with db_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                action TEXT NOT NULL,
                level TEXT NOT NULL,
                status TEXT NOT NULL,
                targets TEXT NOT NULL,
                summary TEXT NOT NULL,
                client_ip TEXT DEFAULT '',
                detail_json TEXT DEFAULT '{}'
            );

            CREATE TABLE IF NOT EXISTS pending_approvals (
                request_id TEXT PRIMARY KEY,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                action TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                reason TEXT NOT NULL,
                summary TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                resolved_at INTEGER DEFAULT NULL
            );

            CREATE TABLE IF NOT EXISTS backups (
                backup_id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                original_path TEXT NOT NULL,
                backup_path TEXT NOT NULL,
                action TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS background_tasks (
                task_id TEXT PRIMARY KEY,
                kind TEXT NOT NULL DEFAULT 'shell',
                title TEXT NOT NULL,
                cwd TEXT NOT NULL,
                command TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'running',
                pid INTEGER DEFAULT NULL,
                returncode INTEGER DEFAULT NULL,
                log_path TEXT NOT NULL,
                created_at TEXT NOT NULL,
                started_ts REAL NOT NULL,
                finished_at TEXT DEFAULT NULL,
                duration_sec REAL DEFAULT NULL,
                summary TEXT DEFAULT '',
                conversation_id TEXT DEFAULT '',
                notify_wechat INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS agent_dispatches (
                dispatch_id TEXT PRIMARY KEY,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                title TEXT NOT NULL,
                cwd TEXT NOT NULL,
                prompt TEXT NOT NULL,
                model TEXT DEFAULT '',
                effort TEXT DEFAULT '',
                reason TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending_confirm',
                task_id TEXT DEFAULT '',
                resolved_at INTEGER DEFAULT NULL
            );
            """
        )


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def log_audit(
    action: str,
    level: str,
    status: str,
    targets: list[str] | tuple[str, ...],
    summary: str,
    client_ip: str = "",
    detail: Optional[dict[str, Any]] = None,
) -> None:
    with db_conn() as conn:
        conn.execute(
            """
            INSERT INTO audit_logs (created_at, action, level, status, targets, summary, client_ip, detail_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _now_iso(),
                action,
                level,
                status,
                json.dumps(list(targets), ensure_ascii=False),
                summary,
                client_ip,
                json.dumps(detail or {}, ensure_ascii=False),
            ),
        )


def list_recent_audit(limit: int = 30) -> list[dict[str, Any]]:
    safe_limit = max(1, min(limit, 200))
    with db_conn() as conn:
        rows = conn.execute(
            "SELECT id, created_at, action, level, status, targets, summary, detail_json FROM audit_logs ORDER BY id DESC LIMIT ?",
            (safe_limit,),
        ).fetchall()
    result = []
    for r in rows:
        result.append(
            {
                "id": r["id"],
                "created_at": r["created_at"],
                "action": r["action"],
                "level": r["level"],
                "status": r["status"],
                "targets": json.loads(r["targets"]),
                "summary": r["summary"],
                "detail": json.loads(r["detail_json"]),
            }
        )
    return result


def create_pending_approval(
    action: str,
    payload: dict[str, Any],
    reason: str,
    summary: str,
    ttl_seconds: int = 180,
) -> dict[str, Any]:
    now_ts = int(datetime.now(timezone.utc).timestamp())
    expires_at = now_ts + ttl_seconds
    request_id = "REQ-" + uuid.uuid4().hex[:8].upper()
    with db_conn() as conn:
        conn.execute(
            """
            INSERT INTO pending_approvals (request_id, created_at, expires_at, action, payload_json, reason, summary, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')
            """,
            (
                request_id,
                now_ts,
                expires_at,
                action,
                json.dumps(payload, ensure_ascii=False),
                reason,
                summary,
            ),
        )
    return {
        "request_id": request_id,
        "expires_at": datetime.fromtimestamp(expires_at).astimezone().isoformat(timespec="seconds"),
        "ttl_seconds": ttl_seconds,
    }


def list_pending_approvals() -> list[dict[str, Any]]:
    now_ts = int(datetime.now(timezone.utc).timestamp())
    with db_conn() as conn:
        rows = conn.execute(
            """
            SELECT request_id, created_at, expires_at, action, reason, summary, status
            FROM pending_approvals
            WHERE status = 'pending' AND expires_at >= ?
            ORDER BY created_at DESC
            """,
            (now_ts,),
        ).fetchall()
    return [
        {
            "request_id": r["request_id"],
            "action": r["action"],
            "reason": r["reason"],
            "summary": r["summary"],
            "expires_at": datetime.fromtimestamp(r["expires_at"]).astimezone().isoformat(timespec="seconds"),
        }
        for r in rows
    ]


def get_pending_approval(request_id: str) -> Optional[dict[str, Any]]:
    with db_conn() as conn:
        row = conn.execute(
            "SELECT * FROM pending_approvals WHERE request_id = ?",
            (request_id.strip().upper(),),
        ).fetchone()
    if not row:
        return None
    return {
        "request_id": row["request_id"],
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
        "action": row["action"],
        "payload": json.loads(row["payload_json"]),
        "reason": row["reason"],
        "summary": row["summary"],
        "status": row["status"],
    }


def mark_approval_status(request_id: str, new_status: str) -> bool:
    """原子更新状态为 approved / expired，防止并发重放。"""
    now_ts = int(datetime.now(timezone.utc).timestamp())
    with db_conn() as conn:
        cur = conn.execute(
            """
            UPDATE pending_approvals
            SET status = ?, resolved_at = ?
            WHERE request_id = ? AND status = 'pending'
            """,
            (new_status, now_ts, request_id.strip().upper()),
        )
        return cur.rowcount == 1


def create_file_backup(target: Path, action: str) -> Optional[dict[str, str]]:
    """在修改或覆盖已有文件前生成快照备份，支持一键回滚。"""
    if not target.exists() or not target.is_file():
        return None
    day_dir = get_data_dir() / "_MuseBackups" / datetime.now().strftime("%Y%m%d")
    day_dir.mkdir(parents=True, exist_ok=True)
    backup_id = "BAK-" + uuid.uuid4().hex[:8].upper()
    backup_path = day_dir / f"{backup_id}_{target.name}"
    shutil.copy2(str(target), str(backup_path))

    with db_conn() as conn:
        conn.execute(
            """
            INSERT INTO backups (backup_id, created_at, original_path, backup_path, action)
            VALUES (?, ?, ?, ?, ?)
            """,
            (backup_id, _now_iso(), str(target), str(backup_path), action),
        )
    return {
        "backup_id": backup_id,
        "original_path": str(target),
        "backup_path": str(backup_path),
    }


def get_backup_record(backup_id: str) -> Optional[dict[str, str]]:
    with db_conn() as conn:
        row = conn.execute(
            "SELECT * FROM backups WHERE backup_id = ?",
            (backup_id.strip().upper(),),
        ).fetchone()
    if not row:
        return None
    return dict(row)


def get_latest_backup_record() -> Optional[dict[str, str]]:
    with db_conn() as conn:
        row = conn.execute(
            "SELECT * FROM backups ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
    if not row:
        return None
    return dict(row)


def list_recent_backups(limit: int = 10) -> list[dict[str, str]]:
    safe_limit = max(1, min(int(limit), 50))
    with db_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM backups ORDER BY rowid DESC LIMIT ?",
            (safe_limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def soft_delete_to_trash(target: Path) -> Path:
    """将文件或目录移入 _MuseTrash 回收站，避免误删不可逆。"""
    trash_root = get_data_dir() / "_MuseTrash"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S") + "_" + uuid.uuid4().hex[:4]
    dest = trash_root / f"{stamp}_{target.name}"
    shutil.move(str(target), str(dest))
    return dest


def save_command_log(command: str, cwd: str, returncode: int, stdout: str, stderr: str) -> Path:
    """将命令行完整输出持久化到日志文件。"""
    logs_dir = get_data_dir() / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S") + "_" + uuid.uuid4().hex[:4]
    log_path = logs_dir / f"run_{stamp}.log"
    content = (
        f"Time: {_now_iso()}\n"
        f"CWD: {cwd}\n"
        f"Command: {command}\n"
        f"ExitCode: {returncode}\n"
        f"{'=' * 60}\n[STDOUT]\n{stdout}\n"
        f"{'=' * 60}\n[STDERR]\n{stderr}\n"
    )
    log_path.write_text(content, encoding="utf-8", errors="replace")
    return log_path


# -------------------- 后台长任务 & Antigravity 强确认派活单 --------------------

_TASK_UPDATE_FIELDS = frozenset(
    {"status", "pid", "returncode", "finished_at", "duration_sec", "summary", "conversation_id"}
)


def mark_stale_running_tasks_on_startup() -> int:
    """服务重启时，把上次遗留的 running 任务标记为 interrupted。"""
    with db_conn() as conn:
        cur = conn.execute(
            """
            UPDATE background_tasks
            SET status = 'interrupted', finished_at = ?, summary = CASE
                WHEN summary IS NULL OR summary = '' THEN '代理进程重启，任务状态中断'
                ELSE summary
            END
            WHERE status = 'running'
            """,
            (_now_iso(),),
        )
        return cur.rowcount


def create_background_task(
    task_id: str,
    kind: str,
    title: str,
    cwd: str,
    command: str,
    pid: Optional[int],
    log_path: str,
    notify_wechat: bool = True,
) -> dict[str, Any]:
    now_iso = _now_iso()
    now_ts = datetime.now(timezone.utc).timestamp()
    with db_conn() as conn:
        conn.execute(
            """
            INSERT INTO background_tasks (
                task_id, kind, title, cwd, command, status, pid, log_path,
                created_at, started_ts, notify_wechat
            )
            VALUES (?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?)
            """,
            (
                task_id,
                kind,
                title,
                cwd,
                command,
                pid,
                log_path,
                now_iso,
                now_ts,
                1 if notify_wechat else 0,
            ),
        )
    return get_background_task(task_id) or {}


def update_background_task(task_id: str, **fields: Any) -> bool:
    clean = {k: v for k, v in fields.items() if k in _TASK_UPDATE_FIELDS}
    if not clean:
        return False
    sets = ", ".join(f"{k} = ?" for k in clean)
    values = list(clean.values()) + [task_id.strip().upper()]
    with db_conn() as conn:
        cur = conn.execute(f"UPDATE background_tasks SET {sets} WHERE task_id = ?", values)
        return cur.rowcount == 1


def get_background_task(task_id: str) -> Optional[dict[str, Any]]:
    with db_conn() as conn:
        row = conn.execute(
            "SELECT * FROM background_tasks WHERE task_id = ?",
            (task_id.strip().upper(),),
        ).fetchone()
    if not row:
        return None
    d = dict(row)
    d["notify_wechat"] = bool(d.get("notify_wechat"))
    return d


def list_background_tasks(limit: int = 20) -> list[dict[str, Any]]:
    safe_limit = max(1, min(int(limit), 100))
    with db_conn() as conn:
        rows = conn.execute(
            """
            SELECT * FROM background_tasks
            ORDER BY CASE WHEN status = 'running' THEN 0 ELSE 1 END, started_ts DESC
            LIMIT ?
            """,
            (safe_limit,),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["notify_wechat"] = bool(d.get("notify_wechat"))
        out.append(d)
    return out


def _format_dispatch_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "dispatch_id": row["dispatch_id"],
        "created_at": datetime.fromtimestamp(row["created_at"]).astimezone().isoformat(timespec="seconds"),
        "expires_at": datetime.fromtimestamp(row["expires_at"]).astimezone().isoformat(timespec="seconds"),
        "expires_ts": row["expires_at"],
        "title": row["title"],
        "cwd": row["cwd"],
        "prompt": row["prompt"],
        "model": row["model"] or "",
        "effort": row["effort"] or "",
        "reason": row["reason"] or "",
        "status": row["status"],
        "task_id": row["task_id"] or "",
    }


def create_agent_dispatch(
    title: str,
    cwd: str,
    prompt: str,
    model: str = "",
    effort: str = "",
    reason: str = "",
    ttl_seconds: int = 1800,
) -> dict[str, Any]:
    now_ts = int(datetime.now(timezone.utc).timestamp())
    expires_at = now_ts + max(60, int(ttl_seconds))
    dispatch_id = "AGY-" + uuid.uuid4().hex[:8].upper()
    with db_conn() as conn:
        conn.execute(
            """
            INSERT INTO agent_dispatches (
                dispatch_id, created_at, expires_at, title, cwd, prompt,
                model, effort, reason, status
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending_confirm')
            """,
            (
                dispatch_id,
                now_ts,
                expires_at,
                title[:120],
                cwd,
                prompt,
                model.strip(),
                effort.strip(),
                reason[:400],
            ),
        )
    return get_agent_dispatch(dispatch_id) or {}


def get_agent_dispatch(dispatch_id: str) -> Optional[dict[str, Any]]:
    with db_conn() as conn:
        row = conn.execute(
            "SELECT * FROM agent_dispatches WHERE dispatch_id = ?",
            (dispatch_id.strip().upper(),),
        ).fetchone()
    if not row:
        return None
    return _format_dispatch_row(row)


def get_latest_pending_dispatch() -> Optional[dict[str, Any]]:
    now_ts = int(datetime.now(timezone.utc).timestamp())
    with db_conn() as conn:
        row = conn.execute(
            """
            SELECT * FROM agent_dispatches
            WHERE status = 'pending_confirm' AND expires_at >= ?
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (now_ts,),
        ).fetchone()
    if not row:
        return None
    return _format_dispatch_row(row)


def list_pending_dispatches() -> list[dict[str, Any]]:
    now_ts = int(datetime.now(timezone.utc).timestamp())
    with db_conn() as conn:
        rows = conn.execute(
            """
            SELECT * FROM agent_dispatches
            WHERE status = 'pending_confirm' AND expires_at >= ?
            ORDER BY created_at DESC
            """,
            (now_ts,),
        ).fetchall()
    return [_format_dispatch_row(r) for r in rows]


def resolve_agent_dispatch(dispatch_id: str, new_status: str, task_id: str = "") -> bool:
    """原子更新待确认派活单状态，防止并发重复启动。"""
    now_ts = int(datetime.now(timezone.utc).timestamp())
    with db_conn() as conn:
        cur = conn.execute(
            """
            UPDATE agent_dispatches
            SET status = ?, task_id = ?, resolved_at = ?
            WHERE dispatch_id = ? AND status = 'pending_confirm'
            """,
            (new_status, task_id, now_ts, dispatch_id.strip().upper()),
        )
        return cur.rowcount == 1
