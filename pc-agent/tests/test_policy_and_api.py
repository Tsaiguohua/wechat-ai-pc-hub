"""PC Agent 三层权限判定、自动快照回滚、软删除与 TOTP 硬审批完整单测。"""

from __future__ import annotations

import os
import shutil
import sys
import uuid
from pathlib import Path

import pyotp
import pytest
from fastapi.testclient import TestClient

AGENT_DIR = Path(__file__).resolve().parents[1]
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))


@pytest.fixture()
def test_env(tmp_path, monkeypatch):
    agent_root = tmp_path / "agent_root"
    agent_root.mkdir()
    data_dir = agent_root / "data"
    data_dir.mkdir()
    # 使用真实 D 盘临时目录测试 L1（避开 C 盘系统盘写触发 L2）
    work_dir = Path(r"D:\Apps") / f"_muse_pytest_work_{uuid.uuid4().hex[:8]}"
    work_dir.mkdir(parents=True, exist_ok=True)

    totp_secret = pyotp.random_base32()
    agent_secret = "unit_test_secret_123456"

    monkeypatch.setenv("MUSE_AGENT_ROOT", str(agent_root))
    monkeypatch.setenv("MUSE_DATA_DIR", str(data_dir))
    monkeypatch.setenv("TOTP_SECRET", totp_secret)
    monkeypatch.setenv("AGENT_SECRET", agent_secret)
    monkeypatch.setenv("ALLOWED_CLIENT_IPS", "127.0.0.1,::1,100.64.0.2")

    import storage
    import app as agent_app

    storage.init_db()
    try:
        with TestClient(agent_app.app) as client:
            yield {
                "client": client,
                "headers": {"X-Agent-Secret": agent_secret},
                "totp_secret": totp_secret,
                "agent_root": agent_root,
                "data_dir": data_dir,
                "work_dir": work_dir,
            }
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def test_auth_required(test_env):
    client = test_env["client"]
    assert client.get("/health").status_code == 200
    assert client.get("/api/v1/pc/status").status_code == 401
    assert client.get("/api/v1/pc/status", headers={"X-Agent-Secret": "wrong"}).status_code == 401


def test_l1_write_patch_backup_restore_and_soft_delete(test_env):
    client = test_env["client"]
    h = test_env["headers"]
    target_file = test_env["work_dir"] / "demo.py"

    # 1. 新建文件（L1 免验）
    r1 = client.post("/api/v1/files/write", headers=h, json={"path": str(target_file), "content": "print('v1')\n"})
    assert r1.status_code == 200
    assert r1.json()["status"] == "ok"
    assert target_file.read_text(encoding="utf-8") == "print('v1')\n"

    # 2. Patch 修改文件 -> 自动产生 backup_id
    r2 = client.post(
        "/api/v1/files/patch",
        headers=h,
        json={"path": str(target_file), "target": "v1", "replacement": "v2"},
    )
    assert r2.status_code == 200
    backup_id = r2.json()["backup"]["backup_id"]
    assert "v2" in target_file.read_text(encoding="utf-8")

    # 3. 按 backup_id 一键还原回 v1
    r3 = client.post("/api/v1/files/restore_backup", headers=h, json={"backup_id": backup_id})
    assert r3.status_code == 200
    assert target_file.read_text(encoding="utf-8") == "print('v1')\n"

    # 4. 软删除 -> 移入 _MuseTrash
    r4 = client.post("/api/v1/files/delete", headers=h, json={"path": str(target_file)})
    assert r4.status_code == 200
    assert r4.json()["mode"] == "soft_delete"
    assert not target_file.exists()
    assert Path(r4.json()["trash_path"]).exists()


def test_l1_command_run_and_log_saved(test_env):
    client = test_env["client"]
    h = test_env["headers"]
    r = client.post(
        "/api/v1/commands/run",
        headers=h,
        json={"command": "Write-Output 'hello-muse-test'", "cwd": str(test_env["work_dir"]), "shell": "powershell"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["returncode"] == 0
    assert "hello-muse-test" in body["stdout"]
    assert Path(body["log_path"]).exists()


def test_policy_wechat_read_allowed_and_c_read_allowed_but_c_write_l2():
    import policy

    # 微信聊天目录读取：按用户要求免验证 L1
    d_wechat_read = policy.evaluate_path_operation("read", [r"C:\Users\YourUser\Documents\WeChat Files\msg.txt"])
    assert d_wechat_read.level == "L1"

    # C 盘普通文件读取：L1
    d_c_read = policy.evaluate_path_operation("read", [r"C:\Users\YourUser\Desktop\notes.txt"])
    assert d_c_read.level == "L1"

    # C 盘写入/修改：L2 必须验证
    d_c_write = policy.evaluate_path_operation("write", [r"C:\Users\YourUser\Desktop\notes.txt"])
    assert d_c_write.level == "L2"

    # D 盘敏感文件读取：L2 必须验证
    d_env_read = policy.evaluate_path_operation("read", [r"D:\workfiles\proj\.env"])
    assert d_env_read.level == "L2"
    d_pem_read = policy.evaluate_path_operation("read", [r"C:\Users\YourUser\.ssh\id_ed25519"])
    assert d_pem_read.level == "L2"

    # C 盘高危命令：L2 / L3
    d_cmd_c = policy.evaluate_command("dir", r"C:\Users\YourUser")
    assert d_cmd_c.level == "L2"
    d_cmd_reg = policy.evaluate_command("reg add HKCU\\Software\\Test", r"D:\workfiles")
    assert d_cmd_reg.level == "L2"

    # L3 永久禁区
    assert policy.evaluate_path_operation("write", [r"C:\Windows\System32\drivers\etc\hosts"]).level == "L3"
    assert policy.evaluate_command("format D:", r"D:\workfiles").level == "L3"
    assert policy.evaluate_command("Set-MpPreference -DisableRealtimeMonitoring $true", r"D:\workfiles").level == "L3"


def test_l2_totp_approval_flow_and_replay_protection(test_env):
    client = test_env["client"]
    h = test_env["headers"]
    secret_file = test_env["work_dir"] / ".env"
    secret_file.write_text("SECRET=abc", encoding="utf-8")

    # 1. 读取 .env 触发 L2 -> 202 approval_required
    r_gate = client.post("/api/v1/files/read", headers=h, json={"path": str(secret_file)})
    assert r_gate.status_code == 202
    req_id = r_gate.json()["request_id"]
    assert r_gate.json()["status"] == "approval_required"

    # 2. 错误验证码被拒 401
    r_bad = client.post("/api/v1/approvals/confirm", headers=h, json={"request_id": req_id, "totp_code": "000000"})
    if r_bad.status_code == 200:
        pytest.fail("000000 unexpectedly matched current TOTP")
    assert r_bad.status_code == 401

    # 3. 正确 6 位 TOTP 放行执行
    valid_code = pyotp.TOTP(test_env["totp_secret"]).now()
    r_ok = client.post("/api/v1/approvals/confirm", headers=h, json={"request_id": req_id, "totp_code": valid_code})
    assert r_ok.status_code == 200
    assert r_ok.json()["status"] == "approved_and_executed"
    assert "SECRET=abc" in r_ok.json()["result"]["content"]

    # 4. 同一 request_id 防重放 409
    r_replay = client.post("/api/v1/approvals/confirm", headers=h, json={"request_id": req_id, "totp_code": valid_code})
    assert r_replay.status_code == 409


def test_l3_self_protection(test_env):
    client = test_env["client"]
    h = test_env["headers"]
    env_path = test_env["agent_root"] / ".env"
    r1 = client.post("/api/v1/files/read", headers=h, json={"path": str(env_path)})
    assert r1.status_code == 403
    r2 = client.post("/api/v1/files/write", headers=h, json={"path": str(test_env["agent_root"] / "policy.py"), "content": "x"})
    assert r2.status_code == 403


def test_files_download_raw_l1_l2_and_missing(test_env):
    client = test_env["client"]
    h = test_env["headers"]
    bin_file = test_env["work_dir"] / "hello.png"
    payload = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    bin_file.write_bytes(payload)

    # 1. L1 原始二进制下载成功
    r_ok = client.post("/api/v1/files/download_raw", headers=h, json={"path": str(bin_file)})
    assert r_ok.status_code == 200
    assert r_ok.content == payload
    assert r_ok.headers["X-Original-Filename"] == "hello.png"

    # 2. 不存在的文件 -> 404
    r_missing = client.post(
        "/api/v1/files/download_raw",
        headers=h,
        json={"path": str(test_env["work_dir"] / "not_exists.pdf")},
    )
    assert r_missing.status_code == 404

    # 3. 敏感文件 .env -> L2 202
    secret_file = test_env["work_dir"] / ".env"
    secret_file.write_text("SECRET=123", encoding="utf-8")
    r_l2 = client.post("/api/v1/files/download_raw", headers=h, json={"path": str(secret_file)})
    assert r_l2.status_code == 202
    assert r_l2.json()["status"] == "approval_required"


def test_pc_screenshot_lock_and_upload_inbox(test_env, monkeypatch):
    import base64
    from PIL import Image
    import app as agent_app

    client = test_env["client"]
    h = test_env["headers"]

    # 1. Mock screenshot grab (avoid real display dependency & resize check)
    monkeypatch.setattr(agent_app.ImageGrab, "grab", lambda all_screens=False: Image.new("RGB", (640, 360), "navy"))
    r_shot = client.post("/api/v1/pc/screenshot", headers=h, json={})
    assert r_shot.status_code == 200
    assert r_shot.content[:3] == b"\xff\xd8\xff"
    assert r_shot.headers["X-Image-Dimensions"] == "640x360"

    # 2. Mock LockWorkStation so host stays unlocked
    called = []
    monkeypatch.setattr(agent_app, "_lock_workstation_os", lambda: called.append(True) or True)
    r_lock = client.post("/api/v1/pc/lock", headers=h)
    assert r_lock.status_code == 200
    assert r_lock.json()["locked"] is True and len(called) == 1

    # 3. Inbox upload: L1 on D: + non-overwrite suffix + L2 block on C:
    inbox_dir = test_env["work_dir"] / "Inbox"
    b64_txt = base64.b64encode(b"hello-from-wechat").decode("ascii")
    r_up1 = client.post(
        "/api/v1/files/upload_inbox",
        headers=h,
        json={"filename": "../../notes.txt", "content_base64": b64_txt, "target_dir": str(inbox_dir)},
    )
    assert r_up1.status_code == 200
    p1 = Path(r_up1.json()["saved_path"])
    assert p1.name == "notes.txt" and p1.read_bytes() == b"hello-from-wechat"

    r_up2 = client.post(
        "/api/v1/files/upload_inbox",
        headers=h,
        json={"filename": "notes.txt", "content_base64": b64_txt, "target_dir": str(inbox_dir)},
    )
    assert r_up2.status_code == 200
    assert Path(r_up2.json()["saved_path"]) != p1

    r_up_c = client.post(
        "/api/v1/files/upload_inbox",
        headers=h,
        json={"filename": "hack.txt", "content_base64": b64_txt, "target_dir": r"C:\Temp"},
    )
    assert r_up_c.status_code == 202
    assert r_up_c.json()["status"] == "approval_required"
