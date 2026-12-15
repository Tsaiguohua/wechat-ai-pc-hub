<#
.SYNOPSIS
    Windows PC Agent 一键部署脚本（自动创建虚拟环境、生成随机密钥与 TOTP 二维码、注册开机静默自启）。
#>
param(
    [string]$ServerTailscaleIp = "100.64.0.2",
    [string]$GatewayUrl = "https://pc.example.com/api/v1/notify/wechat",
    [string]$GatewayApiKey = ""
)

$ErrorActionPreference = "Stop"
$RootDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $RootDir

Write-Host "==> [1/4] 检查 Python 与创建虚拟环境..." -ForegroundColor Cyan
if (-not (Test-Path "$RootDir\.venv\Scripts\python.exe")) {
    python -m venv "$RootDir\.venv"
}
& "$RootDir\.venv\Scripts\python.exe" -m pip install --upgrade pip -q
& "$RootDir\.venv\Scripts\pip.exe" install -r "$RootDir\requirements.txt" -q

Write-Host "==> [2/4] 生成 .env 与 6 位动态码 TOTP 二维码..." -ForegroundColor Cyan
$envFile = Join-Path $RootDir ".env"
if (-not (Test-Path $envFile)) {
    $genPy = @'
import secrets
from pathlib import Path
import pyotp
import qrcode

root = Path(r"__ROOT__")
agent_secret = secrets.token_hex(32)
totp_secret = pyotp.random_base32()
uri = pyotp.TOTP(totp_secret).provisioning_uri(name="WeChat-PC-Hub", issuer_name="MusePcAgent")
qrcode.make(uri).save(root / "totp_setup_qr.png")

env_text = f"""AGENT_SECRET={agent_secret}
TOTP_SECRET={totp_secret}
ALLOWED_CLIENT_IPS=127.0.0.1,::1,__SERVER_IP__
NOTIFY_URL=__GW_URL__
NOTIFY_API_KEY=__GW_KEY__
"""
(root / ".env").write_text(env_text, encoding="utf-8")
print("GENERATED_AGENT_SECRET=" + agent_secret)
print("QR_SAVED=" + str(root / "totp_setup_qr.png"))
'@
    $genPy = $genPy.Replace("__ROOT__", $RootDir).Replace("__SERVER_IP__", $ServerTailscaleIp).Replace("__GW_URL__", $GatewayUrl).Replace("__GW_KEY__", $GatewayApiKey)
    & "$RootDir\.venv\Scripts\python.exe" -c $genPy
} else {
    Write-Host "    检测到已有 .env，跳过密钥覆盖。" -ForegroundColor Yellow
}

Write-Host "==> [3/4] 生成无窗口静默启动脚本并放行 Tailscale 8765 入站端口..." -ForegroundColor Cyan
$vbsPath = Join-Path $RootDir "start-agent.vbs"
$vbsContent = @"
Set WshShell = CreateObject("WScript.Shell")
WshShell.CurrentDirectory = "$RootDir"
WshShell.Run """$RootDir\.venv\Scripts\pythonw.exe"" ""$RootDir\run_server.py""", 0, False
"@
Set-Content -Path $vbsPath -Value $vbsContent -Encoding ASCII

$batPath = Join-Path $RootDir "start-agent.bat"
$batContent = @"
@echo off
cd /d "$RootDir"
"$RootDir\.venv\Scripts\python.exe" "$RootDir\run_server.py"
"@
Set-Content -Path $batPath -Value $batContent -Encoding ASCII

# 如果以管理员运行，顺便添加 8765 防火墙入站与计划任务开机自启
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if ($isAdmin) {
    if (-not (Get-NetFirewallRule -DisplayName "MusePcAgent-Tailscale" -ErrorAction SilentlyContinue)) {
        New-NetFirewallRule -DisplayName "MusePcAgent-Tailscale" -Direction Inbound -LocalPort 8765 -Protocol TCP -Action Allow | Out-Null
    }
    Write-Host "==> [4/4] 注册 Windows 登录静默自启计划任务 (MusePcAgent)..." -ForegroundColor Cyan
    $action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument "`"$vbsPath`""
    $trigger = New-ScheduledTaskTrigger -AtLogOn
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero)
    Register-ScheduledTask -TaskName "MusePcAgent" -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
    Start-ScheduledTask -TaskName "MusePcAgent"
} else {
    Write-Host "==> [4/4] 非管理员运行，跳过防火墙/计划任务注册；可手动双击 start-agent.vbs 启动。" -ForegroundColor Yellow
}

Write-Host "`n部署完成！请用手机 Authenticator 扫描 totp_setup_qr.png，并将 .env 中的 AGENT_SECRET 填入阿里云网关。" -ForegroundColor Green
