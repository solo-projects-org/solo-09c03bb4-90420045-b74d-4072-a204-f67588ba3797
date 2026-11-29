#!/usr/bin/env bash
# 零值压缩演示：报 0（不占明细行）、查缺日、全零月档默认选取与按号复取。
# 用法：scripts/demo-zero.sh [base_url]   （默认 http://127.0.0.1:8000）
set -euo pipefail
BASE="${1:-http://127.0.0.1:8000}"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# 2026-08 修订1：模式日 1-20 一批（多数为 0，4 的倍数为非零），21-30 另一批补齐；
# 修订2：30 天全 0；另备一条 0 → 正值的冲突请求。
python3 - "$WORK" <<'PY'
import json, sys
work = sys.argv[1]
part1 = [{"day": d, "rain_mm": (d if d % 4 == 0 else 0)} for d in range(1, 21)]
part2 = [{"day": d, "rain_mm": (d if d % 4 == 0 else 0)} for d in range(21, 31)]
payloads = {
    "zero_part1": {"revision": 1, "records": part1},
    "zero_part2": {"revision": 1, "records": part2},
    "zero_rev2":  {"revision": 2, "records": [{"day": d, "rain_mm": 0}
                                               for d in range(1, 31)]},
    "zero_conflict": {"revision": 2,
                      "records": [{"day": 5, "rain_mm": 6},
                                  {"day": 12, "rain_mm": 2}]},
}
for name, obj in payloads.items():
    with open(f"{work}/{name}.json", "w") as f:
        json.dump(obj, f)
PY

post() {  # post <title> <payload-file>
  echo; echo "### $1"
  curl -sS -X POST "$BASE/api/v1/months/2026/8/batches" \
    -H 'Content-Type: application/json' -d @"$WORK/$2.json" | python3 -m json.tool \
    --no-ensure-ascii
}

show_daily() {  # show_daily <title> <query> —— 日量只打印前 4 天与末 2 天
  echo; echo "### $1"
  curl -sS "$BASE/api/v1/daily?$2" | python3 -c '
import json, sys
d = json.load(sys.stdin)
days = d["days"]
n = len(days)
if n > 6:
    days = days[:4] + [{"...": "共 %d 天，中间从略" % n}] + days[-2:]
d["days"] = days
print(json.dumps(d, ensure_ascii=False, indent=2))
'
}

echo "== 0) 服务健康检查 =="
curl -sS "$BASE/healthz" | python3 -m json.tool

post "1) 修订1 第一批：模式日 1-20，其中多数报 0（0 只记入修订位图）" zero_part1

echo; echo "### 2) 查缺日：修订1 已报 20 天（含报过的 0），仍缺模式日 21-30"
curl -sS "$BASE/api/v1/months/2026/8" | python3 -m json.tool --no-ensure-ascii

show_daily "3) 补齐前取数：该月无完整修订 → 缺报，日量为 null" \
  "start=2026-08-01&end=2026-08-31"

post "4) 修订1 第二批：补报模式日 21-30（含 0）→ 补齐 30 天" zero_part2

show_daily "5) 补齐后取数：修订1 供数，报过的 0 输出 0 毫米" \
  "start=2026-08-01&end=2026-08-31"

post "6) 修订2：整月 30 天全报 0（不产生任何明细行）→ 完整修订" zero_rev2

show_daily "7) 默认取数：全零修订2 参与最高完整修订选择，月总量 0" \
  "start=2026-08-01&end=2026-08-31"

show_daily "8) 按号复取全零月档（revision=2）" \
  "start=2026-08-01&end=2026-08-31&revision=2"

show_daily "9) 按号复取旧版修订1" \
  "start=2026-08-01&end=2026-08-31&revision=1"

echo; echo "### 10) 同版同日 0 → 正值（模式日5 改 6、12 改 2）→ 409 整批退回"
curl -sS -o "$WORK/rej.json" -w "HTTP %{http_code}\n" \
  -X POST "$BASE/api/v1/months/2026/8/batches" \
  -H 'Content-Type: application/json' -d @"$WORK/zero_conflict.json"
python3 -m json.tool --no-ensure-ascii < "$WORK/rej.json"

echo; echo "### 11) 原值重报（修订2 模式日5 仍报 0）→ 幂等接受"
python3 - "$WORK" <<'PY'
import json, sys
with open(f"{sys.argv[1]}/resubmit.json", "w") as f:
    json.dump({"revision": 2, "records": [{"day": 5, "rain_mm": 0}]}, f)
PY
curl -sS -X POST "$BASE/api/v1/months/2026/8/batches" \
  -H 'Content-Type: application/json' -d @"$WORK/resubmit.json" | \
  python3 -m json.tool --no-ensure-ascii

echo; echo "### 12) 整理进度：残留零值明细行应为 0"
curl -sS "$BASE/api/v1/maintenance/compaction" | python3 -m json.tool
