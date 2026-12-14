#!/usr/bin/env bash
# 数据契约验证入口（第 1 层：让"发现问题"变成可执行的事）
#
#   bash scripts/verify.sh          → 离线契约 + 真实取数，全绿 exit 0
#   bash scripts/verify.sh --offline → 只跑离线部分（不联网，适合 CI/断网）
#
# 失败时写 reports/verify_alert.json（第 2 层巡检 agent 的输入），成功则清掉残留告警。
set -uo pipefail
cd "$(dirname "$0")/.." || exit 2

MODE="${1:-}"
# 解释器解析顺序：显式 MARKET_PY → 仓库 venv → Homebrew anaconda → 系统 python3
# （必须真的能 import pytest，否则会把"没装 pytest"误报成"契约失败"）
PY=""
for cand in "${MARKET_PY:-}" ./.venv/bin/python /opt/homebrew/anaconda3/bin/python3 python3; do
  [ -n "$cand" ] || continue
  if "$cand" -c "import pytest" >/dev/null 2>&1; then PY="$cand"; break; fi
done
if [ -z "$PY" ]; then
  echo "[verify] 找不到带 pytest 的解释器：请设置 MARKET_PY，或 pip install pytest" >&2
  exit 3
fi

mkdir -p reports
LOG="reports/verify.log"
if [ "$MODE" = "--offline" ]; then
  LIVE_VAL=""
  ARGS="tests/test_data_contract.py -q --tb=short -k TestReportContract"
else
  LIVE_VAL="1"
  ARGS="tests/test_data_contract.py -q --tb=short"
fi

{
  echo "===== $(date '+%Y-%m-%d %H:%M:%S') verify start (py=$PY mode=${MODE:-full}) ====="
  env LIVE="$LIVE_VAL" "$PY" -m pytest $ARGS 2>&1
} | tee -a "$LOG"
rc=${PIPESTATUS[0]}

if [ "$rc" -ne 0 ]; then
  "$PY" - "$LOG" <<'PY'
import json, os, sys
from datetime import datetime

log = sys.argv[-1]
tail = open(log, encoding="utf-8", errors="ignore").read()[-4000:]
payload = {
    "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    "status": "fail",
    "repro": "bash scripts/verify.sh",
    "detail": "reports/verify.log",
    "tail": tail,
}
with open("reports/verify_alert.json", "w", encoding="utf-8") as f:
    json.dump(payload, f, ensure_ascii=False, indent=2)
print("[verify] ❌ 契约未通过 → 已写 reports/verify_alert.json")
PY
else
  rm -f reports/verify_alert.json
  echo "[verify] ✅ 契约全部通过"
fi

exit $rc
