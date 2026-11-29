#!/usr/bin/env bash
# 供数接口演示：分批补报 → 补齐前后取数 → 整批退回 → 按修订号复取。
# 用法：scripts/demo.sh [base_url]   （默认 http://127.0.0.1:8000）
set -euo pipefail
BASE="${1:-http://127.0.0.1:8000}"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# 造演示数据：2026-03 模式日量 (d*7)%23，分 1-20 / 21-30 两批；另备冲突批与修订2
python3 - "$WORK" <<'PY'
import json, sys
work = sys.argv[1]
model = [(d * 7) % 23 for d in range(1, 31)]
payloads = {
    "part1":    {"revision": 1, "records": [{"day": d, "rain_mm": model[d-1]} for d in range(1, 21)]},
    "part2":    {"revision": 1, "records": [{"day": d, "rain_mm": model[d-1]} for d in range(21, 31)]},
    "conflict": {"revision": 1, "records": [{"day": 5, "rain_mm": 999}, {"day": 12, "rain_mm": 1}]},
    "rev2":     {"revision": 2, "records": [{"day": d, "rain_mm": 3} for d in range(1, 31)]},
}
for name, obj in payloads.items():
    with open(f"{work}/{name}.json", "w") as f:
        json.dump(obj, f)
PY

post() {  # post <name> <payload-file>
  echo; echo "### $1"
  curl -sS -X POST "$BASE/api/v1/months/2026/3/batches" \
    -H 'Content-Type: application/json' -d @"$WORK/$2.json" | python3 -m json.tool
}

show_daily() {  # show_daily <title> <query> —— 日量只打印前 3 天与末 2 天
  echo; echo "### $1"
  curl -sS "$BASE/api/v1/daily?$2" | python3 -c '
import json, sys
d = json.load(sys.stdin)
days = d["days"]
n = len(days)
if n > 5:
    days = days[:3] + [{"...": "共 %d 天，中间从略" % n}] + days[-2:]
d["days"] = days
print(json.dumps(d, ensure_ascii=False, indent=2))
'
}

echo "== 0) 服务健康检查 =="
curl -sS "$BASE/healthz" | python3 -m json.tool

post "1) 第一批：2026-03 修订1 报模式日 1-20（未补齐）" part1

show_daily "2) 补齐前取数：默认查询 → 缺报标明，日量为 null" \
  "start=2026-03-01&end=2026-03-31"

post "3) 第二批：修订1 补报模式日 21-30 → 补齐 30 天" part2

show_daily "4) 补齐后取数：默认查询 → 用修订1 供数，月总量等于原档" \
  "start=2026-03-01&end=2026-03-31"

echo; echo "### 5) 同版同日异值（模式日5 改为 999）→ 409 整批退回，原供数照常"
curl -sS -o "$WORK/rej.json" -w "HTTP %{http_code}\n" \
  -X POST "$BASE/api/v1/months/2026/3/batches" \
  -H 'Content-Type: application/json' -d @"$WORK/conflict.json"
python3 -m json.tool --no-ensure-ascii < "$WORK/rej.json"

post "6) 修订2 整月另报（每天 3mm），与修订1 各自独立" rev2

show_daily "7) 默认取数 → 自动改用最高的完整修订（修订2）" \
  "start=2026-03-01&end=2026-03-31"

show_daily "8) 凭修订号复取完整旧版（revision=1）" \
  "start=2026-03-01&end=2026-03-31&revision=1"

show_daily "9) 短范围取数（03-10..03-20）与整月切片一致" \
  "start=2026-03-10&end=2026-03-20"

echo; echo "### 10) 查看 2026-03 各修订存档情况"
curl -sS "$BASE/api/v1/months/2026/3" | python3 -m json.tool
