#!/usr/bin/env bash
set -Eeuo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_DIR"

MODE="${1:-flask}"
PYTHON_BIN="${PYTHON_BIN:-python3}"
ENV_FILE="${ENV_FILE:-.env}"
VENV_DIR="${VENV_DIR:-.venv}"

activate_venv() {
  if [[ -f "$VENV_DIR/bin/activate" ]]; then
    log "进入虚拟环境: $VENV_DIR"
    # shellcheck disable=SC1091
    source "$VENV_DIR/bin/activate"
    PYTHON_BIN="${PYTHON_BIN:-python}"
  else
    fail "未找到虚拟环境: $VENV_DIR。请先创建虚拟环境，例如：python3 -m venv .venv"
  fi
}

log() {
  printf '[start.sh] %s\n' "$*"
}

fail() {
  printf '[start.sh] ERROR: %s\n' "$*" >&2
  exit 1
}

load_env_file() {
  if [[ -f "$ENV_FILE" ]]; then
    log "加载环境变量文件: $ENV_FILE"
    set -a
    # shellcheck disable=SC1090
    source "$ENV_FILE"
    set +a
  else
    log "未找到 $ENV_FILE，继续使用系统环境变量"
  fi
}

check_main_file() {
  [[ -f "main.py" ]] || fail "当前目录缺少 main.py，请把 start.sh 放到项目根目录再运行"
}

prepare_dirs() {
  mkdir -p data logs
}

show_runtime_info() {
  log "PROJECT_DIR=$PROJECT_DIR"
  log "MODE=$MODE"
  log "APP_HOST=${APP_HOST:-0.0.0.0}"
  log "PORT=${PORT:-5000}"
  log "DB_HOST=${DB_HOST:-127.0.0.1}"
  log "DB_PORT=${DB_PORT:-3306}"
  log "DB_NAME=${DB_NAME:-xjtu_court_credict}"
  log "ADMIN_USERNAME=${ADMIN_USERNAME:-admin}"
}

run_flask() {
  log "使用 Flask 方式启动"
  exec "$PYTHON_BIN" main.py
}

run_gunicorn() {
  command -v gunicorn >/dev/null 2>&1 || fail "未安装 gunicorn，请先安装：pip install gunicorn"
  [[ -f "gunicorn.conf.py" ]] || fail "当前目录缺少 gunicorn.conf.py"
  log "使用 Gunicorn 方式启动"
  exec gunicorn -c gunicorn.conf.py main:app
}

main() {
  check_main_file
  activate_venv
  load_env_file
  prepare_dirs
  show_runtime_info

  case "$MODE" in
    flask)
      run_flask
      ;;
    gunicorn)
      run_gunicorn
      ;;
    *)
      fail "不支持的启动模式: $MODE。可选: flask | gunicorn"
      ;;
  esac
}

main "$@"
