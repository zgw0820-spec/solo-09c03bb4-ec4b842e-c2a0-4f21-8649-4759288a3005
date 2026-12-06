#!/usr/bin/env bash
# 恢复规划 API 演示：跨组级联回退（含续跑请求回提 /api/analyze 验证）、无解、
# 非法快照 + 空等 WAIT 剔除。
# 用法： BASE_URL=http://localhost:8000 bash scripts/recovery_demo.sh
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DEMO_DIR="$ROOT/samples/recovery-demo"
PY="${PYTHON:-python3}"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

# 用 Python 做 JSON 美化，避免依赖 jq。
show() { "$PY" -c 'import json,sys; print(json.dumps(json.load(sys.stdin), ensure_ascii=False, indent=2))'; }

run_demo() {
  local title="$1" file="$2" out="$3"
  echo "======================================================================"
  echo "== $title"
  echo "== 请求文件: $file"
  echo "======================================================================"
  curl -fsS -X POST "$BASE_URL/api/recovery/plan" \
    -H 'Content-Type: application/json' \
    --data @"$file" -o "$out"
  show < "$out"
}

echo "########## 1) 跨组级联回退（recoverable） ##########"
run_demo "r1 先随 G0 回退 8->4，再沿 G1 拉 r2 回退 4->2" \
         "$DEMO_DIR/cross-group-fallback.json" "$TMP_DIR/fallback.json"

# 把返回的 continuation 直接回提原分析 API，验证续跑请求格式可被原接口接受并跑通。
echo
echo "---- 续跑请求回提 $BASE_URL/api/analyze ----"
"$PY" -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1]))["continuation"], ensure_ascii=False))' \
  "$TMP_DIR/fallback.json" > "$TMP_DIR/continuation.json"
curl -fsS -X POST "$BASE_URL/api/analyze" \
  -H 'Content-Type: application/json' --data @"$TMP_DIR/continuation.json" \
  -o "$TMP_DIR/analyzed.json"
"$PY" -c 'import json,sys; d=json.load(open(sys.argv[1])); print(json.dumps({k:d[k] for k in ("status","calls_read","blocked","cycles")}, ensure_ascii=False, indent=2))' \
  "$TMP_DIR/analyzed.json"

echo
echo "########## 2) 找不到共同恢复点（no_recovery_point） ##########"
run_demo "r0 只有第1轮后的快照，r1 只有两轮全完成的快照，无可回退交集" \
         "$DEMO_DIR/no-recovery-point.json" "$TMP_DIR/no-recovery.json"

echo
echo "########## 3) 非法快照与空等 WAIT 剔除（recoverable） ##########"
run_demo "在途快照被判非法；后缀重复 WAIT 已完成句柄被剔除并标注原行号" \
         "$DEMO_DIR/dropped-wait.json" "$TMP_DIR/dropped.json"
