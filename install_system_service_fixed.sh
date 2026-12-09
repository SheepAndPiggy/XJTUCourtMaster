#!/usr/bin/env bash
# ============================================================
# 修正版：XJTUCourtMaster 系统级服务
#
# 修正点：
#   1. 不再用 systemd 的 EnvironmentFile（对含括号/分号/空格的
#      引号值解析脆弱，.env 第 57 行 COURT_CLIENT_USER_AGENT 会
#      导致环境注入失败，应用启动即退出 status=1）
#      改为 bash -c 'set -a; source .env; exec gunicorn ...'
#   2. 保留崩溃保护、优雅停止、journald 日志
#
# 用法：sudo bash install_system_service_fixed.sh
# ============================================================
set -euo pipefail

UNIT_PATH="/etc/systemd/system/xjtucourtmaster.service"
PROJECT="/opt/XJTUCourtMaster"

if [[ "$(id -u)" -ne 0 ]]; then
  echo "请用 sudo 执行：sudo bash $0" >&2
  exit 1
fi

[[ -f "$UNIT_PATH" ]] && cp "$UNIT_PATH" "${UNIT_PATH}.bak-$(date +%Y%m%d%H%M%S)"

cat > "$UNIT_PATH" <<'UNIT'
[Unit]
Description=XJTU Court Master (gunicorn, system-level)
After=network-online.target mysql.service
Wants=network-online.target
StartLimitIntervalSec=300
StartLimitBurst=5

[Service]
Type=simple
User=dan
Group=dan
WorkingDirectory=/opt/XJTUCourtMaster

# 用 bash 加载 .env：systemd 的 EnvironmentFile 无法可靠解析
# .env 中含括号/分号/空格的引号值（如 UA 字符串）。
# set -a 让后续所有变量自动 export，然后 exec 替换进程。
ExecStart=/bin/bash -c 'set -a; . /opt/XJTUCourtMaster/.env; set +a; exec /opt/XJTUCourtMaster/.venv/bin/gunicorn -c gunicorn.conf.py main:app'

Restart=always
RestartSec=5

KillSignal=SIGTERM
TimeoutStopSec=30
KillMode=mixed

StandardOutput=journal
StandardError=journal
SyslogIdentifier=xjtucourt

NoNewPrivileges=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
UNIT

echo "单元已写入（bash 加载 .env 版本）"

systemctl daemon-reload
systemctl reset-failed xjtucourtmaster.service 2>/dev/null || true
systemctl enable xjtucourtmaster.service
systemctl restart xjtucourtmaster.service

sleep 15
echo
echo "==================== 结果 ===================="
echo -n "enabled: "; systemctl is-enabled xjtucourtmaster.service
echo -n "active : "; systemctl is-active xjtucourtmaster.service
echo -n "MainPID: "; systemctl show xjtucourtmaster.service -p MainPID --value
echo -n "NRestarts: "; systemctl show xjtucourtmaster.service -p NRestarts --value
curl -s -o /dev/null -w "HTTP 自检: %{http_code}\n" -m 10 http://127.0.0.1:5000/login || echo "HTTP 自检失败"
echo
echo "若仍失败，查看详细日志："
echo "  journalctl -u xjtucourtmaster -n 50 --no-pager"
