"""网关文件解析与 24 小时个人收件箱缓存：支持 PDF / Word(.docx) / 纯文本与代码日志。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import time
from pathlib import Path
from typing import Any

INBOX_CACHE_DIR = Path(os.getenv("WECOM_INBOX_CACHE_DIR", "/var/lib/muse-pc-gateway/inbox_cache"))
INBOX_TTL_SECONDS = 86400

_TEXT_EXTS = {
    ".txt", ".md", ".markdown", ".log", ".csv", ".tsv", ".json", ".yaml", ".yml",
    ".ini", ".conf", ".cfg", ".toml", ".py", ".c", ".h", ".cpp", ".hpp", ".cc",
    ".js", ".ts", ".tsx", ".jsx", ".sh", ".bash", ".ps1", ".bat", ".sql", ".xml",
    ".html", ".css", ".java", ".go", ".rs", ".env",
}


def _decode_bytes_text(raw: bytes) -> str:
    for enc in ("utf-8", "utf-8-sig", "gb18030", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def extract_file_text(raw_bytes: bytes, filename: str, max_chars: int = 12000) -> tuple[str, str]:
    """返回 (提取的纯文本, 文件类型分类 'pdf'|'docx'|'text'|'binary')。"""
    ext = Path(filename or "").suffix.lower()

    if ext == ".pdf":
        try:
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(raw_bytes))
            pages: list[str] = []
            for idx, page in enumerate(reader.pages[:20]):
                txt = (page.extract_text() or "").strip()
                if txt:
                    pages.append(f"--- 第 {idx + 1} 页 ---\n{txt}")
            joined = "\n\n".join(pages).strip()
            if len(reader.pages) > 20:
                joined += f"\n\n[注：共 {len(reader.pages)} 页，已截取前 20 页]"
            if len(joined) > max_chars:
                joined = joined[:max_chars] + "\n... [内容已截断]"
            return joined, "pdf"
        except Exception as exc:
            return f"[PDF 解析失败: {exc}]", "pdf"

    if ext == ".docx":
        try:
            from docx import Document

            doc = Document(io.BytesIO(raw_bytes))
            parts: list[str] = [p.text.strip() for p in doc.paragraphs if p.text and p.text.strip()]
            for tbl in doc.tables[:10]:
                for row in tbl.rows[:30]:
                    cells = [c.text.strip().replace("\n", " ") for c in row.cells]
                    if any(cells):
                        parts.append(" | ".join(cells))
            joined = "\n".join(parts).strip()
            if len(joined) > max_chars:
                joined = joined[:max_chars] + "\n... [内容已截断]"
            return joined, "docx"
        except Exception as exc:
            return f"[Word 文档解析失败: {exc}]", "docx"

    if ext in _TEXT_EXTS or (len(raw_bytes) <= 512 * 1024 and b"\x00" not in raw_bytes[:4096]):
        text = _decode_bytes_text(raw_bytes).strip()
        if len(text) > max_chars:
            text = text[:max_chars] + "\n... [内容已截断]"
        return text, "text"

    return "", "binary"


def _user_bucket(user_id: str) -> str:
    return hashlib.sha256((user_id or "default").encode("utf-8")).hexdigest()[:16]


def save_latest_inbox_file(user_id: str, filename: str, raw_bytes: bytes, mime: str = "") -> dict[str, Any]:
    INBOX_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    now_ts = time.time()
    # 顺手清理超过 24 小时的旧缓存文件
    for item in INBOX_CACHE_DIR.glob("*.json"):
        try:
            if now_ts - item.stat().st_mtime > INBOX_TTL_SECONDS:
                stem = item.stem
                item.unlink(missing_ok=True)
                (INBOX_CACHE_DIR / f"{stem}.bin").unlink(missing_ok=True)
        except OSError:
            pass

    key = _user_bucket(user_id)
    bin_path = INBOX_CACHE_DIR / f"{key}.bin"
    meta_path = INBOX_CACHE_DIR / f"{key}.json"
    clean_name = Path((filename or "wechat_file.bin").replace("\\", "/")).name or "wechat_file.bin"
    meta = {
        "user_id": user_id,
        "filename": clean_name,
        "size_bytes": len(raw_bytes),
        "mime": mime,
        "saved_at": now_ts,
    }
    bin_path.write_bytes(raw_bytes)
    meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return meta


def load_latest_inbox_file(user_id: str) -> dict[str, Any] | None:
    key = _user_bucket(user_id)
    bin_path = INBOX_CACHE_DIR / f"{key}.bin"
    meta_path = INBOX_CACHE_DIR / f"{key}.json"
    if not meta_path.exists() or not bin_path.exists():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if time.time() - float(meta.get("saved_at", 0)) > INBOX_TTL_SECONDS:
            return None
        meta["raw_bytes"] = bin_path.read_bytes()
        return meta
    except Exception:
        return None
