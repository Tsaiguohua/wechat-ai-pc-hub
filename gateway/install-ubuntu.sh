#!/usr/bin/env bash
set -euo pipefail

# 阿里云 / Ubuntu 22.04~24.04 网关一键部署脚本
# 用法: sudo bash install-ubuntu.sh

APP_DIR="/opt/muse-pc-gateway"
ENV_DIR="/etc/muse-pc-gateway"
DATA_DIR="/var/lib/muse-pc-gateway"
SERVICE_USER="${SERVICE_USER:-shealth}"

echo "==> [1/6] 安装系统依赖与中英文离线 OCR (tesseract-ocr)..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3-venv python3-pip python3-cryptography tesseract-ocr tesseract-ocr-chi-sim tesseract-ocr-eng

if ! id "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
fi

echo "==> [2/6] 复制代码并创建 Python 虚拟环境..."
mkdir -p "$APP_DIR" "$ENV_DIR" "$DATA_DIR/media" "$DATA_DIR/inbox_cache"
cp -f app.py wecom_bot.py hub_store.py english_coach.py proactive_brain.py file_parser.py web_tools.py wechat_notifier.py requirements.txt "$APP_DIR/"

if [ ! -d "$APP_DIR/.venv" ]; then
  python3 -m venv --system-site-packages "$APP_DIR/.venv"
fi
"$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

if [ ! -f "$ENV_DIR/.env" ]; then
  cp -f .env.example "$ENV_DIR/.env"
  chmod 600 "$ENV_DIR/.env"
  echo "    已生成模板 $ENV_DIR/.env，请务必编辑填入真实密钥。"
fi

echo "==> [3/6] 修复权限与配置 systemd 守护服务..."
chown -R "$SERVICE_USER:$SERVICE_USER" "$APP_DIR" "$DATA_DIR"

cat > /etc/systemd/system/muse-pc-gateway.service <<EOF
[Unit]
Description=WeChat AI & PC Gateway Service (FastAPI + Scheduler + OCR)
After=network-online.target tailscaled.service
Wants=network-online.target

[Service]
Type=simple
User=${SERVICE_USER}
Group=${SERVICE_USER}
WorkingDirectory=${APP_DIR}
Environment=GATEWAY_ENV_FILE=${ENV_DIR}/.env
ExecStart=${APP_DIR}/.venv/bin/uvicorn app:app --host 127.0.0.1 --port 8003
Restart=always
RestartSec=3
MemoryMax=384M

[Install]
WantedBy=multi-user.target
EOF

echo "==> [4/6] 启动与检查服务状态..."
systemctl daemon-reload
systemctl enable muse-pc-gateway.service
systemctl restart muse-pc-gateway.service

echo "==> [5/6] 校验 Python 语法..."
"$APP_DIR/.venv/bin/python" -m py_compile "$APP_DIR"/*.py

echo "==> [6/6] 部署完成！请检查："
echo "  1) 编辑 $ENV_DIR/.env 填入 DeepSeek / 企业微信 / PC Agent 密钥"
echo "  2) 在 Nginx 80 端口为企业微信回调加上：location = /wecom/callback { proxy_pass http://127.0.0.1:8003/wecom/callback; }"
echo "  3) 运行 systemctl restart muse-pc-gateway && curl -s http://127.0.0.1:8003/health"
