"""三层安全权限判定引擎（L1 绿灯免验 / L2 黄灯 TOTP 硬审批 / L3 红灯永久禁区）。"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional

Level = Literal["L1", "L2", "L3"]


@dataclass(frozen=True)
class PolicyDecision:
    level: Level
    reason: str
    targets: tuple[str, ...] = ()


DEFAULT_AGENT_DIR = Path(__file__).resolve().parent

# L3 核心系统破坏保护目录（仅禁止写/改/删，常规读取只受 L2 密钥规则约束）
L3_SYSTEM_WRITE_PROTECTED = (
    r"c:\windows\system32",
    r"c:\windows\syswow64",
    r"c:\windows\boot",
    r"c:\system volume information",
    r"c:\programdata\microsoft\crypto",
)

# L3 绝对禁止的破坏/窃密命令模式
L3_COMMAND_PATTERNS = (
    (re.compile(r"(?:^|[\s;|&`(])format(?:\.com|\.exe)?\s+[a-z]:", re.I), "禁止执行磁盘格式化命令 (format)"),
    (re.compile(r"(?:^|[\s;|&`(])diskpart(?:\.exe)?(?:$|[\s;|&])", re.I), "禁止调用磁盘分区工具 (diskpart)"),
    (re.compile(r"(?:^|[\s;|&`(])bcdedit(?:\.exe)?(?:$|[\s;|&])", re.I), "禁止修改系统引导配置 (bcdedit)"),
    (re.compile(r"\bcipher(?:\.exe)?\s+/w", re.I), "禁止擦除磁盘空闲空间 (cipher /w)"),
    (re.compile(r"(?:^|[\s;|&`(])(cmdkey|vaultcmd|mimikatz)(?:\.exe)?(?:$|[\s;|&])", re.I), "禁止导出或操作 Windows 系统凭据库"),
    (re.compile(r"\blsass(?:\.exe)?\b", re.I), "禁止访问或转储 LSASS 进程凭据"),
    (re.compile(r"\breg(?:\.exe)?\s+save\s+hklm\\(sam|security|system)", re.I), "禁止导出注册表敏感凭据单元"),
    (re.compile(r"\bSet-MpPreference\b", re.I), "禁止修改 Windows Defender 防护设置"),
    (re.compile(r"\bnetsh\s+advfirewall\s+set\s+.*\bstate\s+off\b", re.I), "禁止关闭 Windows 防火墙"),
    (re.compile(r"\b(Format-Volume|Clear-Disk|Remove-Partition)\b", re.I), "禁止破坏或格式化磁盘分区"),
    (re.compile(r"\\\\\?\\|\\\\\.\\|\\\\[a-z0-9_.-]+\\", re.I), "禁止访问 UNC 或底层设备路径"),
)

# L2 密钥与隐私文件名/后缀（注意：按用户明确要求，不包含微信/WeChat/Tencent 聊天目录）
L2_SENSITIVE_FILENAMES = {
    ".env",
    "id_rsa",
    "id_rsa.pub",
    "id_ed25519",
    "id_ed25519.pub",
    "credentials.json",
    "secrets.yaml",
    "secrets.yml",
    "token.json",
    "totp_setup_qr.png",
}

L2_SENSITIVE_SUFFIXES = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".kdbx",
)

L2_SENSITIVE_DIR_MARKERS = (
    r"\.ssh\\",
    r"\.gnupg\\",
    r"\.aws\\",
    r"\.kube\\",
)

L2_BROWSER_CRED_FILES = {
    "login data",
    "logins.json",
    "key4.db",
    "web data",
    "local state",
    "cookies",
}

L2_BROWSER_PROFILE_MARKERS = (
    r"\user data\\",
    r"\mozilla\firefox\profiles\\",
)

# L2 高危或不可逆命令（需 TOTP 授权）
L2_COMMAND_PATTERNS = (
    (re.compile(r"\breg(?:\.exe)?\s+(add|delete|import)\b", re.I), "修改 Windows 注册表 (reg add/delete)"),
    (re.compile(r"\bsc(?:\.exe)?\s+(config|stop|delete|create)\b", re.I), "修改/停止 Windows 系统服务 (sc)"),
    (re.compile(r"(?:^|[\s;|&`(])netsh(?:\.exe)?\b", re.I), "网络或防火墙配置变更 (netsh)"),
    (re.compile(r"(?:^|[\s;|&`(])schtasks(?:\.exe)?\s+/(create|delete|change)\b", re.I), "修改系统计划任务 (schtasks)"),
    (re.compile(r"(?:^|[\s;|&`(])(winget|msiexec|choco)(?:\.exe)?\b", re.I), "安装或卸载系统软件"),
    (re.compile(r"\btaskkill(?:\.exe)?\b.*\s+/f\b", re.I), "强制结束系统进程 (taskkill /f)"),
    (re.compile(r"\bStop-Process\b", re.I), "终止系统进程 (Stop-Process)"),
    (re.compile(r"\bRemove-Item\b.*-(Recurse|Force)\b", re.I), "强力或递归删除命令 (Remove-Item -Recurse/-Force)"),
    (re.compile(r"\bdel\b.*\s+/s\b|\b(rmdir|rd)\b.*\s+/s\b", re.I), "递归删除目录或文件"),
    (re.compile(r"\bgit\s+push\b.*(\s--force\b|\s-f\b)", re.I), "Git 强制推送 (git push --force)"),
    (re.compile(r"\bgit\s+reset\s+--hard\b", re.I), "Git 硬重置丢失未提交更改 (git reset --hard)"),
    (re.compile(r"(?:^|[\s;|&`(])shutdown(?:\.exe)?\b|\b(Restart-Computer|Stop-Computer)\b", re.I), "关机或重启电脑"),
    (re.compile(r"\b(Set-Service|Stop-Service|Start-Service|Restart-Service)\b", re.I), "控制系统服务状态"),
    (re.compile(r"(?:^|[\s;|&`(])(icacls|takeown)(?:\.exe)?\b", re.I), "修改文件 ACL 权限或所有权"),
)

# 用于检查命令文本是否显式操作 C 盘写/删或敏感路径
C_DRIVE_REF_RE = re.compile(r"(?<![a-z0-9_])c:\\", re.I)
CMD_WRITE_HINT_RE = re.compile(
    r"(>|>>|\bOut-File\b|\bSet-Content\b|\bAdd-Content\b|\bNew-Item\b|\bCopy-Item\b|\bMove-Item\b|\bRename-Item\b|\bRemove-Item\b|\bmkdir\b|\bmd\b|\bcopy\b|\bxcopy\b|\brobocopy\b|\bmove\b|\bren\b|\bdel\b|\berase\b|\brmdir\b|\brd\b)",
    re.I,
)
CMD_SENSITIVE_HINT_RE = re.compile(
    r"(\\.ssh|\\.gnupg|\\.aws|\\.kube|\\.docker\\config\.json|\.env\b|\.pem\b|\.key\b|\.p12\b|\.pfx\b|\.kdbx\b|id_rsa|id_ed25519|Login Data|key4\.db|logins\.json|MusePcAgent)",
    re.I,
)


def get_agent_root() -> Path:
    return Path(os.getenv("MUSE_AGENT_ROOT", str(DEFAULT_AGENT_DIR))).resolve()


def normalize_path(raw_path: str) -> Path:
    if not raw_path or not raw_path.strip():
        raise ValueError("路径不能为空")
    cleaned = raw_path.strip()
    if cleaned.startswith("\\\\"):
        raise PermissionError("拒绝访问 UNC 网络路径或底层设备路径")
    p = Path(cleaned)
    if not p.is_absolute():
        raise ValueError(f"必须提供绝对路径: {raw_path}")
    return p.resolve(strict=False)


def _is_under(path_norm: str, prefix: str) -> bool:
    p = path_norm.rstrip("\\")
    pre = prefix.rstrip("\\")
    return p == pre or p.startswith(pre + "\\")


def _is_agent_self_protected(path: Path, op_kind: str) -> Optional[str]:
    agent_root = get_agent_root()
    p_norm = str(path).lower()
    root_norm = str(agent_root).lower()
    if not _is_under(p_norm, root_norm):
        return None

    data_dir = (agent_root / "data").resolve()
    logs_dir = (data_dir / "logs").resolve()
    backups_dir = (data_dir / "_MuseBackups").resolve()
    trash_dir = (data_dir / "_MuseTrash").resolve()

    # 允许只读 logs / _MuseBackups / _MuseTrash；其他（源码、.env、audit.db、totp_setup_qr.png）全部保护
    if op_kind == "read":
        if any(_is_under(p_norm, str(d).lower()) for d in (logs_dir, backups_dir, trash_dir)):
            return None
        if path.name.lower() in {".env", "audit.db", "totp_setup_qr.png"} or path.suffix.lower() in {".py", ".bat", ".vbs"}:
            return f"L3 自我防篡改保护：禁止远程读取小管家核心文件或密钥 ({path.name})"
        return None

    # 任何对小管家目录本身的写/改/删均为 L3 禁区（恢复/删除由专用内部接口处理）
    return f"L3 自我防篡改保护：禁止远程修改或删除小管家程序目录 ({path})"


def _is_l2_sensitive_path(path: Path) -> Optional[str]:
    p_norm = str(path).lower()
    p_with_slash = p_norm + "\\"
    name = path.name.lower()
    suffix = path.suffix.lower()

    for marker in L2_SENSITIVE_DIR_MARKERS:
        if marker in p_with_slash:
            return f"涉及密钥目录 ({marker.strip(chr(92))})"

    if p_norm.endswith(r"\.docker\config.json"):
        return "涉及 Docker 凭据文件 (config.json)"

    if name in L2_SENSITIVE_FILENAMES or ".env." in name or name.endswith(".env"):
        return f"涉及敏感凭据/环境文件 ({path.name})"

    if suffix in L2_SENSITIVE_SUFFIXES:
        return f"涉及证书/私钥文件 ({suffix})"

    if name in L2_BROWSER_CRED_FILES and any(m in p_with_slash for m in L2_BROWSER_PROFILE_MARKERS):
        return f"涉及浏览器账号或密码库文件 ({path.name})"

    return None


def evaluate_path_operation(op_kind: Literal["read", "write"], raw_paths: list[str]) -> PolicyDecision:
    """判定单文件/多文件操作的安全等级。

    - read: list, search, read, copy_source
    - write: write, patch, mkdir, move_src, move_dst, copy_dst, delete
    """
    normalized: list[Path] = []
    for raw in raw_paths:
        try:
            p = normalize_path(raw)
        except PermissionError as exc:
            return PolicyDecision("L3", str(exc), (raw,))
        normalized.append(p)

    l2_reasons: list[str] = []
    target_strs = tuple(str(p) for p in normalized)

    for p in normalized:
        p_norm = str(p).lower()

        # 1. L3 小管家自我保护
        self_msg = _is_agent_self_protected(p, op_kind)
        if self_msg:
            return PolicyDecision("L3", self_msg, target_strs)

        # 2. L3 核心系统目录禁止写/改/删
        if op_kind == "write":
            for sys_dir in L3_SYSTEM_WRITE_PROTECTED:
                if _is_under(p_norm, sys_dir):
                    return PolicyDecision("L3", f"L3 核心系统目录禁止写入或删除: {p}", target_strs)

        # 3. L2 密钥与敏感文件检查（读写均需确认）
        sens_msg = _is_l2_sensitive_path(p)
        if sens_msg:
            l2_reasons.append(f"{sens_msg}: {p}")

        # 4. L2 写操作涉及 C 盘
        if op_kind == "write" and p.drive.lower() == "c:":
            l2_reasons.append(f"涉及修改或写入 C 盘路径: {p}")

    if l2_reasons:
        return PolicyDecision("L2", "；".join(dict.fromkeys(l2_reasons)), target_strs)

    return PolicyDecision("L1", "常规安全操作（免验证直接放行）", target_strs)


def evaluate_command(command: str, cwd: str, shell: str = "powershell") -> PolicyDecision:
    """判定命令执行的安全等级。"""
    if not command or not command.strip():
        raise ValueError("command 不能为空")

    try:
        cwd_path = normalize_path(cwd)
    except PermissionError as exc:
        return PolicyDecision("L3", str(exc), (cwd,))

    cmd = command.strip()

    # 1. L3 毁灭/窃密命令检查
    for pattern, msg in L3_COMMAND_PATTERNS:
        if pattern.search(cmd):
            return PolicyDecision("L3", msg, (str(cwd_path),))

    # 不允许直接在工作目录位于 C:\Windows\System32 等或小管家目录下执行写命令
    cwd_norm = str(cwd_path).lower()
    agent_root_norm = str(get_agent_root()).lower()
    if _is_under(cwd_norm, agent_root_norm):
        return PolicyDecision("L3", "L3 自我防篡改：禁止在小管家程序目录下直接执行命令行", (str(cwd_path),))

    for sys_dir in L3_SYSTEM_WRITE_PROTECTED:
        if _is_under(cwd_norm, sys_dir):
            return PolicyDecision("L3", f"禁止在核心系统目录 {cwd_path} 中执行命令", (str(cwd_path),))

    # 命令文本显式试图修改 MusePcAgent 源码或 .env 时直接拦截
    if re.search(r"musepcagent", cmd, re.I) and CMD_WRITE_HINT_RE.search(cmd):
        return PolicyDecision("L3", "L3 自我防篡改：禁止通过命令修改 MusePcAgent 目录", (str(cwd_path),))

    l2_reasons: list[str] = []

    # 2. C 盘作为工作目录
    if cwd_path.drive.lower() == "c:":
        l2_reasons.append(f"命令工作目录位于 C 盘 ({cwd_path})")

    # 3. 命令文本包含向 C 盘写入/删除的倾向
    if C_DRIVE_REF_RE.search(cmd) and CMD_WRITE_HINT_RE.search(cmd):
        l2_reasons.append("命令疑似对 C 盘执行写入或删除操作")

    # 4. 命令文本触及敏感密钥/浏览器密码文件
    if CMD_SENSITIVE_HINT_RE.search(cmd):
        l2_reasons.append("命令涉及密钥、环境配置文件或敏感路径")

    # 5. 高危系统级/不可逆命令
    for pattern, msg in L2_COMMAND_PATTERNS:
        if pattern.search(cmd):
            l2_reasons.append(msg)

    if l2_reasons:
        return PolicyDecision("L2", "；".join(dict.fromkeys(l2_reasons)), (str(cwd_path),))

    return PolicyDecision("L1", "D 盘常规开发/测试/查询命令（免验证直接放行）", (str(cwd_path),))
