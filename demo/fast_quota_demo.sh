#!/usr/bin/env bash
# 快速额度检查演示（POST /api/swap-orders 优化）：
#   A) 超额早退：旧库直接补录 2000 张 A 站运单，A<->B 上限 50，
#      服务只数到第 51 张参与站运单即证实“任何借码站组合都超额”，
#      返回已证实下界 51，换码不发生、旧库站码/空闲码不变。
#   B) 额度边界：给 D 站补 6 张（D=7），C=2，C<->D 准确总笔数 11；
#      cap=10 差一笔 -> REJECTED 并给出下界 11；cap=11 刚好够用
#      -> 201 COMPLETED，按准确票数排单（C 做枢轴：2+7+2=11）。
#
# 用法：
#   demo/fast_quota_demo.sh                 # 自动用仓库 .venv 起本地服务
#   MODE=docker demo/fast_quota_demo.sh     # 用 docker compose 起服务，
#                                           # 并在容器内直接补录旧库
#   BASE_URL=http://127.0.0.1:8000 \
#   DEMO_LEGACY_DB=/path/to/legacy.db \
#     demo/fast_quota_demo.sh               # 对接已运行的本地服务
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
MODE="${MODE:-local}"
BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
DEMO_DIR="$ROOT/data/fast-demo"
LOG="$DEMO_DIR/uvicorn.log"
PID=""
STARTED_BY_SCRIPT=0
PY="${PY:-$ROOT/.venv/bin/python}"

say() { printf '\n\033[1;36m== %s ==\033[0m\n' "$1"; }
pp() { "$PY" -m json.tool 2>/dev/null || cat; }
req() {
  local method="$1" path="$2" body="${3:-}"
  if [ -n "$body" ]; then
    curl -sS -X "$method" -H 'Content-Type: application/json' -d "$body" "$BASE_URL$path"
  else
    curl -sS -X "$method" "$BASE_URL$path"
  fi
}

wait_health() {
  for _ in $(seq 1 60); do
    if curl -sf "$BASE_URL/health" >/dev/null 2>&1; then return 0; fi
    sleep 0.3
  done
  echo "服务未就绪，日志：" >&2
  tail -30 "$LOG" >&2 2>/dev/null || true
  return 1
}

cleanup() {
  if [ "$STARTED_BY_SCRIPT" = "1" ] && [ -n "$PID" ] && kill -0 "$PID" 2>/dev/null; then
    kill "$PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT

# 直接往旧库补录运单（模拟运维/其他系统在接单前后补录）。
# 参数：station_id station_code count waybill_prefix
direct_add() {
  local sid="$1" code="$2" n="$3" prefix="$4"
  if [ "$MODE" = "docker" ]; then
    (
      cd "$ROOT" && docker compose exec -T \
        -e ADD_SID="$sid" -e ADD_CODE="$code" -e ADD_N="$n" -e ADD_PREFIX="$prefix" \
        swap-api python - <<'PYEOF'
import os, sqlite3
db = os.environ.get("SWAP_LEGACY_DB", "/data/legacy_warehouse.db")
sid = int(os.environ["ADD_SID"]); code = os.environ["ADD_CODE"]
n = int(os.environ["ADD_N"]); prefix = os.environ["ADD_PREFIX"]
with sqlite3.connect(db, timeout=30) as conn:
    for i in range(n):
        conn.execute(
            "INSERT OR IGNORE INTO waybills(waybill_no, station_id, station_code) "
            "VALUES (?, ?, ?)",
            (f"{prefix}-{i:06d}", sid, code),
        )
    conn.commit()
print(f"added {n} waybills to station {sid} ({code}) at {db}")
PYEOF
    )
  else
    DEMO_LEGACY_DB="${DEMO_LEGACY_DB:-$DEMO_DIR/legacy.db}" \
    ADD_SID="$sid" ADD_CODE="$code" ADD_N="$n" ADD_PREFIX="$prefix" \
      "$PY" - <<'PYEOF'
import os, sqlite3
db = os.environ["DEMO_LEGACY_DB"]
sid = int(os.environ["ADD_SID"]); code = os.environ["ADD_CODE"]
n = int(os.environ["ADD_N"]); prefix = os.environ["ADD_PREFIX"]
with sqlite3.connect(db, timeout=30) as conn:
    for i in range(n):
        conn.execute(
            "INSERT OR IGNORE INTO waybills(waybill_no, station_id, station_code) "
            "VALUES (?, ?, ?)",
            (f"{prefix}-{i:06d}", sid, code),
        )
    conn.commit()
print(f"added {n} waybills to station {sid} ({code}) at {db}")
PYEOF
  fi
}

start_local_server() {
  mkdir -p "$DEMO_DIR"
  if [ ! -x "$PY" ]; then PY="python3"; fi
  (
    cd "$ROOT"
    SWAP_DATA_DIR="$DEMO_DIR" \
    SWAP_LEGACY_DB="$DEMO_DIR/legacy.db" \
    SWAP_APP_DB="$DEMO_DIR/app.db" \
      "$PY" -m uvicorn app.main:app --host 127.0.0.1 --port 8000 \
      --workers 1 >"$LOG" 2>&1 &
    echo $! >"$DEMO_DIR/server.pid"
  )
  PID="$(cat "$DEMO_DIR/server.pid")"
  STARTED_BY_SCRIPT=1
  wait_health
}

if [ "$MODE" = "docker" ]; then
  say "使用 Docker Compose 构建并启动服务（沿用 swap-data 命名卷）"
  ( cd "$ROOT" && docker compose up -d --build )
  wait_health || { echo "Docker 服务未就绪"; exit 1; }
  export DEMO_LEGACY_DB="/data/legacy_warehouse.db"
elif ! curl -sf "$BASE_URL/health" >/dev/null 2>&1; then
  say "启动本地服务（仓库 Python 环境 uvicorn，数据目录 $DEMO_DIR）"
  start_local_server
else
  say "复用已在运行的服务 $BASE_URL"
fi

say "0) 重置演示数据（旧库回到 A=3 B=4 C=2 D=1，空闲码 F000）"
req POST /api/admin/reseed | pp

say "1) 初始旧库各站票数"
req GET /api/legacy | "$PY" -c '
import json, sys
d = json.load(sys.stdin)
print("free_code =", d["free_code"])
for s in d["stations"]:
    print("  station", s["station_id"], s["station_code"], ":", s["waybill_count"], "单")
'

# ---------------------------------------------------------------------------
# A) 超额早退
# ---------------------------------------------------------------------------
say "2) 直接补录 2000 张 A001 站运单（模拟旧库被服务之外直接补录）"
direct_add 1 A001 2000 WB-FAST-BIG-A

say "3) POST A001<->B002，rewrite_cap=50：预期超额早退 REJECTED"
say "   （索引序中 A 站在前，数到第 51 张时下界 51 > 50，立即停止数票）"
EARLY_RESP="$(req POST /api/swap-orders '{
  "order_no": "SO-FAST-EARLY",
  "target_codes": {"A001": "B002", "B002": "A001"},
  "rewrite_cap": 50
}')"
echo "$EARLY_RESP" | pp
echo "$EARLY_RESP" | "$PY" -c '
import json, sys
b = json.load(sys.stdin)
r = b["reject_reason"] or ""
assert b["status"] == "REJECTED", b
assert "超额早退" in r and "下界为 51" in r and "51 张" in r, r
print("✔ 断言通过：REJECTED，早退只数 51 张，已证实下界 51")
print("  原因：" + r)
'

say "4) 退回后旧库：换码未发生、空闲码仍 F000，补录的 2000 张仍在 A 站（共 2003）"
req GET /api/legacy | "$PY" -c '
import json, sys
d = json.load(sys.stdin)
print("free_code =", d["free_code"])
for s in d["stations"]:
    print("  station", s["station_id"], s["station_code"], ":", s["waybill_count"], "单")
assert d["free_code"] == "F000"
a = next(s for s in d["stations"] if s["station_id"] == 1)
assert a["station_code"] == "A001" and a["waybill_count"] == 2003, a
print("✔ 旧库保持原样：服务未做任何换码写入，补录数据保留")
'

# ---------------------------------------------------------------------------
# B) 额度边界：cap=10 差一笔 vs cap=11 刚好够用
# ---------------------------------------------------------------------------
say "5) 重置后给 D004 站补 6 张（D=7，C=2）：C<->D 准确总笔数 = 2*2+7 = 11"
req POST /api/admin/reseed >/dev/null
direct_add 4 D004 6 WB-FAST-EDGE-D

say "6) cap=10（比准确值少 1）：预期 REJECTED 并给出已证实下界 11"
EDGE_NO="$(req POST /api/swap-orders '{
  "order_no": "SO-FAST-EDGE-NO",
  "target_codes": {"C003": "D004", "D004": "C003"},
  "rewrite_cap": 10
}')"
echo "$EDGE_NO" | pp
echo "$EDGE_NO" | "$PY" -c '
import json, sys
b = json.load(sys.stdin)
assert b["status"] == "REJECTED", b
assert "下界为 11" in (b["reject_reason"] or ""), b["reject_reason"]
print("✔ 边界下沿断言通过：cap=10 退回，已证实下界 11")
'

say "7) cap=11（与准确票数相等，刚好够用）：预期 COMPLETED，planned/actual=11"
EDGE_OK="$(req POST /api/swap-orders '{
  "order_no": "SO-FAST-EDGE-OK",
  "target_codes": {"C003": "D004", "D004": "C003"},
  "rewrite_cap": 11
}')"
echo "$EDGE_OK" | pp
echo "$EDGE_OK" | "$PY" -c '
import json, sys
b = json.load(sys.stdin)
assert b["status"] == "COMPLETED", b
assert b["planned_total"] == 11 and b["actual_rewrites"] == 11, b
assert b["total_steps"] == 3
assert [s["kind"] for s in b["plan"]] == ["borrow", "shift", "return"]
assert b["plan"][0]["station_id"] == 3 and b["plan"][0]["rewrite_count"] == 2
assert b["plan"][1]["station_id"] == 4 and b["plan"][1]["rewrite_count"] == 7
assert b["plan"][2]["station_id"] == 3 and b["plan"][2]["rewrite_count"] == 2
print("✔ 边界上沿断言通过：cap=11 刚好够用，按准确票数排单（C 枢轴 2+7+2）")
'

say "8) 换码后旧库核对：C/D 码互换、运单归属不变、空闲码归还 F000"
req GET /api/legacy | "$PY" -c '
import json, sys
d = json.load(sys.stdin)
codes = {s["station_id"]: s["station_code"] for s in d["stations"]}
assert codes[3] == "D004" and codes[4] == "C003", codes
assert d["free_code"] == "F000"
for w in d["waybills"]:
    assert w["station_code"] == codes[w["station_id"]]
print("✔ 旧库换码结果与运单归属全部一致，空闲码已归还")
'

say "演示完成：超额早退（下界 51，只数 51 张）与额度刚好够用（cap=11=准确值）均符合预期。"
if [ "$MODE" = "docker" ]; then
  echo "Docker Compose 服务仍在运行：docker compose logs -f swap-api；停止：docker compose down"
fi
