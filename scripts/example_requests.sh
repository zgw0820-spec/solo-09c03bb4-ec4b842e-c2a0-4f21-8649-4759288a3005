#!/usr/bin/env bash
# 对运行中的服务（默认 http://localhost:8000）依次请求三个场景。
# 用法： BASE_URL=http://localhost:8000 bash scripts/example_requests.sh
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="${PYTHON:-python3}"

pretty() {
  "$PY" -c 'import json,sys; d=json.load(sys.stdin);
print(json.dumps({k:d.get(k) for k in ("status","calls_read","blocked","cycles","absent_finished")}, ensure_ascii=False, indent=2))'
}

echo "===== 1) 正常推进：目录入口（容器内 /data/samples/normal） ====="
curl -fsS -X POST "$BASE_URL/api/analyze/dir" -F path=samples/normal | pretty

echo "===== 2) 跨组互等：multipart 文件上传入口 ====="
curl -fsS -X POST "$BASE_URL/api/analyze/files" \
  -F "groups_file=@$ROOT/samples/cross-group/groups.txt" \
  -F "rank_files=@$ROOT/samples/cross-group/rank_r0.txt" \
  -F "rank_files=@$ROOT/samples/cross-group/rank_r1.txt" \
  -F "rank_files=@$ROOT/samples/cross-group/rank_r2.txt" | pretty

echo "===== 3) 遗漏发起：JSON 入口（等价于 samples/missing-initiator） ====="
curl -fsS -X POST "$BASE_URL/api/analyze" -H 'Content-Type: application/json' -d '{
  "groups": {"G0": ["r0", "r1"]},
  "plans": {
    "r0": [
      {"type": "IBARRIER", "group": "G0", "handle": "h0"},
      {"type": "WAIT", "handle": "h0"}
    ],
    "r1": []
  }
}' | pretty
