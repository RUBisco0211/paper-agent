#!/usr/bin/env bash
#
# Paper Agent Eval 独立环境一键启动脚本
#
#   ./scripts/start-eval.sh                 启动 PostgreSQL、Redis、eval 后端、AgentScope 与前端
#   ./scripts/start-eval.sh --backend-only  只启动后端与 AgentScope，不启动前端
#   ./scripts/start-eval.sh --skip-db       跳过 docker compose up postgres/redis
#
# 默认独立端口（不与主实例 8000/8001/5173 冲突，可通过环境变量覆盖）：
#   BACKEND_PORT=18000  AGENT_SERVICE_PORT=18001  FRONTEND_PORT=15173
#   EVAL_DB=paper_agent_eval  EVAL_AS_DB=paper_agent_eval_as
#
# 测试账号：eval@paper-agent.dev / EvalPass123!
# 按 Ctrl-C 同时停止全部服务；日志写入 .var/logs/eval-*.log。

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKEND_DIR="$ROOT_DIR/backend"
FRONTEND_DIR="$ROOT_DIR/frontend"
LOG_DIR="$ROOT_DIR/.var/logs"

BACKEND_HOST="${BACKEND_HOST:-127.0.0.1}"
BACKEND_PORT="${BACKEND_PORT:-18000}"
AGENT_SERVICE_HOST="${AGENT_SERVICE_HOST:-127.0.0.1}"
AGENT_SERVICE_PORT="${AGENT_SERVICE_PORT:-18001}"
FRONTEND_HOST="${FRONTEND_HOST:-127.0.0.1}"
FRONTEND_PORT="${FRONTEND_PORT:-15173}"
EVAL_DB="${EVAL_DB:-paper_agent_eval}"
EVAL_AS_DB="${EVAL_AS_DB:-paper_agent_eval_as}"

START_DB=1
START_FRONTEND=1

while [[ $# -gt 0 ]]; do
  case "$1" in
    --backend-only) START_FRONTEND=0 ;;
    --skip-db)      START_DB=0 ;;
    -h|--help)
      sed -n '/^# Paper Agent Eval/,/^# 按 Ctrl-C/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "未知参数: $1（使用 --help 查看用法）" >&2
      exit 1
      ;;
  esac
  shift
done

BACKEND_PID=""
AGENT_SERVICE_PID=""
FRONTEND_PID=""

kill_tree() {
  local pid="$1" sig="${2:-TERM}" child
  [[ -z "$pid" ]] && return 0
  for child in $(pgrep -P "$pid" 2>/dev/null || true); do
    kill_tree "$child" "$sig"
  done
  kill "-$sig" "$pid" 2>/dev/null || true
}

cleanup() {
  trap - INT TERM EXIT
  echo
  echo "==> 正在停止 Eval 服务…"
  kill_tree "$FRONTEND_PID" TERM 2>/dev/null || true
  kill_tree "$AGENT_SERVICE_PID" TERM 2>/dev/null || true
  kill_tree "$BACKEND_PID" TERM 2>/dev/null || true
  sleep 0.5
  kill_tree "$FRONTEND_PID" KILL 2>/dev/null || true
  kill_tree "$AGENT_SERVICE_PID" KILL 2>/dev/null || true
  kill_tree "$BACKEND_PID" KILL 2>/dev/null || true
}
trap cleanup INT TERM EXIT

wait_for_http() {
  local url="$1" name="$2" timeout="$3" pid="$4" i
  for ((i = 0; i < timeout * 2; i++)); do
    if ! kill -0 "$pid" 2>/dev/null; then
      return 1
    fi
    if curl -fsS -o /dev/null --max-time 2 "$url" 2>/dev/null; then
      return 0
    fi
    sleep 0.5
  done
  echo "等待 $name 超时：$url" >&2
  return 1
}

wait_for_tcp() {
  local host="$1" port="$2" pid="$3" i
  for ((i = 0; i < 60; i++)); do
    if ! kill -0 "$pid" 2>/dev/null; then
      return 1
    fi
    if python3 -c "import socket; s=socket.create_connection(('$host', $port), 1); s.close()" 2>/dev/null; then
      return 0
    fi
    sleep 0.5
  done
  return 1
}

mkdir -p "$LOG_DIR"

if [[ "$START_DB" -eq 1 ]]; then
  echo "==> 确保 PostgreSQL 与 Redis 容器运行"
  (cd "$ROOT_DIR" && docker compose up -d postgres redis)
fi

# 从 backend/.env 派生 eval 数据库连接串（不打印密码）
echo "==> 准备独立数据库：$EVAL_DB 与 $EVAL_AS_DB"
eval_urls="$(
  cd "$BACKEND_DIR" && uv run python -c "
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from app.platform.config import settings

base = make_url(settings.database_url)
eval_url = base.set(database='$EVAL_DB').render_as_string(hide_password=False)
eval_as_url = base.set(database='$EVAL_AS_DB').render_as_string(hide_password=False)

admin = create_engine(base.set(database='postgres'), isolation_level='AUTOCOMMIT')
try:
    with admin.connect() as conn:
        for name in ('$EVAL_DB', '$EVAL_AS_DB'):
            if not conn.execute(text('SELECT 1 FROM pg_database WHERE datname = :n'), {'n': name}).scalar():
                conn.execute(text(f'CREATE DATABASE \"{name}\"'))
finally:
    admin.dispose()

print(eval_url)
print(eval_as_url)
"
)"

EVAL_DATABASE_URL="$(printf '%s\n' "$eval_urls" | sed -n '1p')"
EVAL_AS_DATABASE_URL="$(printf '%s\n' "$eval_urls" | sed -n '2p')"
CORS_JSON="[\"http://${FRONTEND_HOST}:${FRONTEND_PORT}\",\"http://localhost:${FRONTEND_PORT}\"]"

export DATABASE_URL="$EVAL_DATABASE_URL"
export AGENT_SERVICE_DATABASE_URL="$EVAL_AS_DATABASE_URL"
export AGENT_SERVICE_WORKSPACE_ROOT="$BACKEND_DIR/.var/eval-agent-workspaces"
export BUSINESS_API_URL="http://${BACKEND_HOST}:${BACKEND_PORT}"
export AGENT_SERVICE_URL="http://${AGENT_SERVICE_HOST}:${AGENT_SERVICE_PORT}"
export STORAGE_BACKEND="local"
export RERANK_ENABLED="true"
export CORS_ORIGINS="$CORS_JSON"
export NO_PROXY="127.0.0.1,localhost"
export no_proxy="127.0.0.1,localhost"

echo "==> 启动 Eval 业务后端 http://${BACKEND_HOST}:${BACKEND_PORT} (DB: ${EVAL_DB})"
(
  cd "$BACKEND_DIR"
  exec uv run uvicorn app.main:app \
    --host "$BACKEND_HOST" --port "$BACKEND_PORT" \
    --timeout-graceful-shutdown 5
) >"$LOG_DIR/eval-backend.log" 2>&1 &
BACKEND_PID=$!

if ! wait_for_http "http://${BACKEND_HOST}:${BACKEND_PORT}/health" "Eval 后端" 60 "$BACKEND_PID"; then
  echo "Eval 后端启动失败，日志末尾：" >&2
  tail -n 25 "$LOG_DIR/eval-backend.log" >&2
  exit 1
fi

echo "==> 启动 Eval AgentScope 服务 http://${AGENT_SERVICE_HOST}:${AGENT_SERVICE_PORT} (DB: ${EVAL_AS_DB})"
(
  cd "$BACKEND_DIR"
  exec uv run uvicorn agent_service.main:app \
    --host "$AGENT_SERVICE_HOST" --port "$AGENT_SERVICE_PORT" \
    --timeout-graceful-shutdown 5
) >"$LOG_DIR/eval-agent-service.log" 2>&1 &
AGENT_SERVICE_PID=$!

if ! wait_for_tcp "$AGENT_SERVICE_HOST" "$AGENT_SERVICE_PORT" "$AGENT_SERVICE_PID"; then
  echo "Eval AgentScope 启动失败，日志末尾：" >&2
  tail -n 25 "$LOG_DIR/eval-agent-service.log" >&2
  exit 1
fi

if [[ "$START_FRONTEND" -eq 1 ]]; then
  echo "==> 启动 Eval 前端 http://${FRONTEND_HOST}:${FRONTEND_PORT}"
  (
    cd "$FRONTEND_DIR"
    export VITE_API_BASE_URL="http://${BACKEND_HOST}:${BACKEND_PORT}"
    export VITE_AGENT_SERVICE_BASE_URL="http://${AGENT_SERVICE_HOST}:${AGENT_SERVICE_PORT}"
    exec pnpm dev --host "$FRONTEND_HOST" --port "$FRONTEND_PORT" --strictPort
  ) >"$LOG_DIR/eval-frontend.log" 2>&1 &
  FRONTEND_PID=$!

  if ! wait_for_http "http://${FRONTEND_HOST}:${FRONTEND_PORT}/" "Eval 前端" 60 "$FRONTEND_PID"; then
    echo "Eval 前端启动失败，日志末尾：" >&2
    tail -n 25 "$LOG_DIR/eval-frontend.log" >&2
    exit 1
  fi
fi

echo
echo "Eval 环境已启动（与主库完全隔离）："
[[ "$START_FRONTEND" -eq 1 ]] && echo "  前端        http://${FRONTEND_HOST}:${FRONTEND_PORT}"
echo "  业务后端    http://${BACKEND_HOST}:${BACKEND_PORT}  (DB: ${EVAL_DB})"
echo "  AgentScope  http://${AGENT_SERVICE_HOST}:${AGENT_SERVICE_PORT}  (DB: ${EVAL_AS_DB})"
echo "  测试账号    eval@paper-agent.dev / EvalPass123!"
echo "  日志目录    ${LOG_DIR}/eval-*.log"
echo "按 Ctrl-C 停止全部 Eval 服务"
echo

while true; do
  for pid in "$BACKEND_PID" "$AGENT_SERVICE_PID" "$FRONTEND_PID"; do
    if [[ -n "$pid" ]] && ! kill -0 "$pid" 2>/dev/null; then
      echo "服务进程异常退出（PID: $pid），请检查 ${LOG_DIR}/eval-*.log" >&2
      exit 1
    fi
  done
  sleep 1
done
