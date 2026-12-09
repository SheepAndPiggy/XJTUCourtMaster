#!/usr/bin/env bash
# ============================================================
# 将 XJTUCourtMaster 迁移为系统级 systemd 服务（完全独立于用户会话）
#
# 特性：
#   - 随机器启动（multi-user.target / WantedBy）
#   - 不依赖 SSH 登录会话（无 linger 需求）
#   - 崩溃自动重启 + 崩溃循环保护
#   - 加载 /opt/XJTUCourtMaster/.env 生产配置
#   - 日志进 journald（SyslogIdentifier=xjtucourt）
#
# 用法：在服务器上执行
#   sudo bash install_system_service.sh
# ============================================================
set -euo pipefail

UNIT_PATH="/etc/systemd/system/xjtucourtmaster.service"
PROJECT="/opt/XJTUCourtMaster"
USER_NAME="dan"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "请用 sudo 执行：sudo bash $0" >&2
  exit 1
fi

if [[ ! -d "$PROJECT" ]]; then
  echo "项目目录不存在: $PROJECT" >&2
  exit 1
fi

# 备份旧单元
if [[ -f "$UNIT_PATH" ]]; then
  cp "$UNIT_PATH" "${UNIT_PATH}.bak-$(date +%Y%m%d%H%M%S)"
  echo "已备份旧单元"
fi

cat > "$UNIT_PATH" <<'UNIT'
[Unit]
Description=XJTU Court Master (gunicorn, system-level)
Documentation=file:///opt/XJTUCourtMaster/README.md
After=network-online.target mysql.service
Wants=network-online.target
# 崩溃循环保护
StartLimitIntervalSec=600
StartLimitBurst=10

[Service]
Type=simple
User=dan
Group=dan
WorkingDirectory=/opt/XJTUCourtMaster

# 生产配置：直接加载 .env（systemd 的 EnvironmentFile 支持 KEY=value 与 # 注释）
EnvironmentFile=/opt/XJTUCourtMaster/.env
Environment=PYTHONUNBUFFERED=1

ExecStart=/opt/XJTUCourtMaster/.venv/bin/gunicorn -c gunicorn.conf.py main:app

Restart=always
RestartSec=5

# 优雅停止：先 SIGTERM，30s 后强制 KILL
KillSignal=SIGTERM
TimeoutStopSec=30
KillMode=mixed

StandardOutput=journal
StandardError=journal
SyslogIdentifier=xjtucourt

# 基础加固
NoNewPrivileges=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
UNIT

echo "已写入 $UNIT_PATH"

# 停掉并禁用 user 级单元（避免两者抢 5000 端口）
echo "--- 禁用 user 级服务 ---"
if su - "$USER_NAME" -c 'systemctl --user disable --now XJTUCourtMaster.service' 2>/dev/null; then
  echo "user 级服务已停止并禁用"
else
  echo "（user 级服务可能已不存在，跳过）"
fi

# 启用系统级服务
echo "--- 启用系统级服务 ---"
systemctl daemon-reload
systemctl enable --now xjtucourtmaster.service

sleep 12
echo
echo "==================== 结果 ===================="
systemctl is-enabled xjtucourtmaster.service
systemctl is-active xjtucourtmaster.service
systemctl show xjtucourtmaster.service -p MainPID --value
curl -s -o /dev/null -w "HTTP 自检: %{http_code}\n" -m 10 http://127.0.0.1:5000/login || echo "HTTP 自检失败"
echo
echo "日常运维："
echo "  systemctl status xjtucourtmaster"
echo "  systemctl restart xjtucourtmaster"
echo "  journalctl -u xjtucourtmaster -f"
