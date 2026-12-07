#!/usr/bin/env bash
# 端到端演示：正常换码、超额度退回、真实进程中断后重启续做、三站循环。
# 用法：demo/demo.sh            （自动在本地 venv 拉起 uvicorn，结束后清理）
#       BASE_URL=http://host:8000 demo/demo.sh   （使用已在运行的服务）
set -u

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
DEMO_DIR="$ROOT/data/demo-run"
LOG="$DEMO_DIR/uvicorn.log"
PID=""
STARTED_BY_SCRIPT=0

pp() { python3 -m json.tool 2>/dev/null || cat; }
say() { printf '\n\033[1;36m== %s ==\033[0m\n' "$1"; }
req() {
  # req METHOD PATH [JSON_BODY]
  local method="$1" path="$2" body="${3:-}"
  if [ -n "$body" ]; then
    curl -sS -X "$method" -H 'Content-Type: application/json' \
      -d "$body" "$BASE_URL$path"
  else
    curl -sS -X "$method" "$BASE_URL$path"
  fi
}

wait_health() {
  for _ in $(seq 1 50); do
    if curl -sf "$BASE_URL/health" >/dev/null 2>&1; then return 0; fi
    sleep 0.3
  done
  echo "服务未就绪，日志：" >&2
  tail -20 "$LOG" >&2 || true
  return 1
}

start_server() {
  mkdir -p "$DEMO_DIR"
  (
    cd "$ROOT"
    SWAP_DATA_DIR="$DEMO_DIR" \
    SWAP_LEGACY_DB="$DEMO_DIR/legacy.db" \
    SWAP_APP_DB="$DEMO_DIR/app.db" \
    SWAP_ENABLE_FAULT_INJECTION=true \
    SWAP_CRASH_MODE=exit \
      "$ROOT/.venv/bin/uvicorn" app.main:app --host 127.0.0.1 --port 8000 \
      --workers 1 >"$LOG" 2>&1 &
    echo $! >"$DEMO_DIR/server.pid"
  )
  PID="$(cat "$DEMO_DIR/server.pid")"
  STARTED_BY_SCRIPT=1
  wait_health
}

cleanup() {
  if [ "$STARTED_BY_SCRIPT" = "1" ] && [ -n "$PID" ] && kill -0 "$PID" 2>/dev/null; then
    kill "$PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT

if ! curl -sf "$BASE_URL/health" >/dev/null 2>&1; then
  say "启动本地服务（venv uvicorn，故障注入 exit 模式）"
  start_server
fi

say "1) 重置并查看旧库初始状态"
req POST /api/admin/reseed | pp
req GET /api/legacy | pp

say "2) 正常换码 A001<->B002（额度 50，预计 10 笔：A 站 3 单改两次 + B 站 4 单）"
req POST /api/swap-orders '{
  "order_no": "SO-DEMO-01",
  "target_codes": {"A001": "B002", "B002": "A001"},
  "rewrite_cap": 50
}' | pp

say "3) 换码后旧库：运单归属 station_id 不变，station_code 跟随本站，空闲码已归还"
req GET /api/legacy | pp

say "4) 超额度退回：需 10 笔只给 9 笔 -> REJECTED，旧库不动"
req POST /api/swap-orders '{
  "order_no": "SO-DEMO-CAP",
  "target_codes": {"A001": "B002", "B002": "A001"},
  "rewrite_cap": 9
}' | pp
req GET /api/legacy | pp

say "5) 重置后制造中断：第 1 步旧库已提交、进度未落账时进程退出（os._exit）"
req POST /api/admin/reseed >/dev/null
set +e
req POST /api/swap-orders '{
  "order_no": "SO-DEMO-CRASH",
  "target_codes": {"A001": "B002", "B002": "A001"},
  "rewrite_cap": 50,
  "crash_after_step": 1
}'
echo "(curl 退出码 $? 表示连接随进程退出而中断，符合预期)"
set -e

say "6) 重启服务（同一份数据卷，模拟容器/进程重启）"
if [ "$STARTED_BY_SCRIPT" = "1" ]; then
  wait "$PID" 2>/dev/null || true
  start_server
fi
req GET /api/swap-orders/SO-DEMO-CRASH | pp
say "   旧库实况：A 站已挂空闲码 F000、空闲码位为空，但进度仍是 0 步"
req GET /api/legacy | pp

say "7) 按原单号续做：对账旧库后从第 2 步继续，返回实际累计笔数"
req POST /api/swap-orders/SO-DEMO-CRASH/resume | pp
req GET /api/legacy | pp

say "8) 三站循环 A->B->C->A：最小站 C 改两次，共 11 笔 4 步"
req POST /api/swap-orders '{
  "order_no": "SO-DEMO-3",
  "target_codes": {"A001": "B002", "B002": "C003", "C003": "A001"},
  "rewrite_cap": 50
}' | pp

say "9) 单据列表"
req GET /api/orders | pp
echo
echo "演示完成。"
