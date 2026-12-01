#!/bin/zsh
# -*- mode: shell-script; coding: utf-8 -*-
#
# market-monitor · 一屏体检
# ============================================================================
# 回答五个问题：
#   1. 定时任务装了几个、在不在线
#   2. 工作台（8765）活着没
#   3. 今天有没有产出
#   4. 闸门是哪天的、还生效吗
#   5. 最近有没有报错
#
# 用法：scripts/status.sh            # 全量
#       scripts/status.sh -q        # 只输出异常项（给脚本用）
# ============================================================================

set -u
setopt null_glob   # 没有匹配文件时当空列表处理（否则 zsh 直接报 no matches found）
SCRIPT_DIR="${0:A:h}"
REPO_DIR="${REPO_DIR:-${SCRIPT_DIR:h}}"
MA_DIR="$REPO_DIR/market-advisor/scripts"
REPORTS="$REPO_DIR/reports"
TODAY="$(date +%Y-%m-%d)"
QUIET=0
[ "${1:-}" = "-q" ] && QUIET=1
[ -f "$REPO_DIR/config/local.env" ] && . "$REPO_DIR/config/local.env"
PORT="${WORKBENCH_PORT:-8765}"
PY="${MARKET_PY:-/opt/homebrew/anaconda3/bin/python3}"

say() { [ "$QUIET" = "1" ] && return 0; print -r -- "$*"; }
alarm() { print -r -- "  [!] $*"; }

say "======== market-monitor 体检  $(date '+%F %T') ========"
say "仓库: $REPO_DIR"

# ---- 1. 定时任务 --------------------------------------------------------
say ""
N_EXPECT=$(awk -F'\t' '!/^#/ && NF>1' "$REPO_DIR/deploy/launchd/schedule.tsv" | wc -l | tr -d ' ')
say "-- 1. 定时任务（应有 ${N_EXPECT} 个，定义见 deploy/launchd/schedule.tsv）"
N_LOADED=0
LOADED_LIST="$(launchctl list 2>/dev/null)"
for label in $(awk -F'\t' '!/^#/ && NF>1 {print $1}' "$REPO_DIR/deploy/launchd/schedule.tsv"); do
  row="$(print -r -- "$LOADED_LIST" | awk -v l="$label" '$3==l {print $1"\t"$2}')"
  if [ -n "$row" ]; then
    pid="${row%%$'\t'*}"; last="${row##*$'\t'}"
    [ "$pid" = "-" ] && pid="待触发" || pid="pid=$pid"
    say "  ✓ $label  $pid  上次退出码=$last"
    N_LOADED=$((N_LOADED+1))
  else
    alarm "$label 未安装（scripts/install_launchd.sh 可装）"
  fi
done
say "  已装 $N_LOADED 个"

# ---- 2. 工作台 ----------------------------------------------------------
say ""
say "-- 2. 工作台 :$PORT"
HTTP="$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "http://127.0.0.1:$PORT/api/dashboard" 2>/dev/null)"
if [ "$HTTP" = "200" ]; then
  say "  ✓ /api/dashboard 200"
else
  alarm "工作台无响应（HTTP=$HTTP）→ launchctl kickstart -k gui/$UID/com.marketmonitor.flask"
fi

# ---- 3. 今日产出 --------------------------------------------------------
say ""
say "-- 3. 今日产出（$TODAY）"
D_COMPACT="$(date +%Y%m%d)"
for pat in "pro_report_${D_COMPACT}_*.html"; do
  # 注意：zsh 不对变量做通配展开，必须用 ${~pat}
  n=$(ls -1 "$REPORTS"/${~pat} 2>/dev/null | wc -l | tr -d ' ')
  if [ "$n" -gt 0 ]; then
    latest=$(ls -t "$REPORTS"/${~pat} 2>/dev/null | head -1)
    say "  ✓ $pat  ${n} 个   最新: ${latest##*/}"
  else
    alarm "缺 $pat"
  fi
done

# recap（15:30 盘后复盘）与 battle_plan（15:35 闸门）按时间点产出。
# 2026-12-01 修：之前不分时段一律要求，结果每天 09:10 巡检必报两条「缺」，
# 09:10 的巡检任务因此恒为 exit 3 —— 误报会让人彻底忽略真正的异常。
NOW_HM="$(date +%H%M)"
IS_WEEKEND=0
case "$(date +%u)" in 6|7) IS_WEEKEND=1 ;; esac
if [ "$IS_WEEKEND" = "1" ]; then
  say "  · 周末不要求 recap / battle_plan（非交易日不产出）"
elif [ "$NOW_HM" -lt 1540 ]; then
  say "  · recap（15:30）/ battle_plan（15:35）未到点，暂不检查"
else
  for pat in "recap_${TODAY}.md" "battle_plan_latest.json"; do
    n=$(ls -1 "$REPORTS"/${~pat} 2>/dev/null | wc -l | tr -d ' ')
    if [ "$n" -gt 0 ]; then
      latest=$(ls -t "$REPORTS"/${~pat} 2>/dev/null | head -1)
      say "  ✓ $pat  ${n} 个   最新: ${latest##*/}"
    else
      alarm "缺 $pat（15:40 之后仍无 → 盘后复盘或闸门没跑成）"
    fi
  done
fi

# ---- 4. 闸门 ------------------------------------------------------------
say ""
say "-- 4. 闸门 trade_gate.json"
GATE="$REPORTS/trade_gate.json"
if [ -f "$GATE" ]; then
  QUIET="$QUIET" "$PY" - "$GATE" <<'PYEOF'
import json, os, sys, datetime
_Q = os.environ.get("QUIET") == "1"
def info(s):
    if not _Q:
        print(s)
g = json.load(open(sys.argv[1], encoding="utf-8"))
eff = str(g.get("asof") or "?")
sig = g.get("stage_signals") or {}
zt, dt = sig.get("zt"), sig.get("dt")
info("  约束交易日: %s   依据复盘日: %s" % (eff, g.get("source_review_date")))
info("  zt=%s dt=%s ratio=%s zb=%s  max_board=%s" % (
    zt, dt, sig.get("ratio"), sig.get("zb_rate"), sig.get("max_board")))
info("  仓位上限: 总仓 %s%% / 单票 %s%% / 最多 %s 只" % (
    g.get("position_cap_pct"), g.get("single_pos_cap_pct"), g.get("max_picks")))
today = datetime.date.today().strftime("%Y-%m-%d")
# 闸门语义：15:35 跑完后，写的是「下一个交易日」的约束。
# 所以 eff > today 是正常的（已经滚到明天了），只有 eff < today 才是真过期。
if eff == "?":
    print("  [!] 闸门里没有 asof 字段 → 文件不完整，跑 run_gate1535.sh --force 重建")
elif eff < today:
    print("  [!] 约束交易日 %s 早于今天 → 今日闸门缺失，跑 run_gate1535.sh 补" % eff)
elif eff > today:
    info("  · 约束交易日已滚到下一交易日（%s），正常" % eff)
# 注意：0 是合法值（跌停 0 家 = 强势），只有在「字段缺失」时才算异常
if zt is None or dt is None:
    print("  [!] 涨跌停字段缺失（None）→ 疑似快照不完整，需 --force 重建")
PYEOF
else
  alarm "闸门文件不存在"
fi

# ---- 5. 最近错误 --------------------------------------------------------
say ""
say "-- 5. 最近错误（各任务 stderr 末行）"
ERRN=0
for f in "$REPORTS"/logs/*.err.log; do
  [ -f "$f" ] || continue
  # tr '\r' '\n'：日志里的 tqdm 进度条用回车覆盖同一行，不转换会把整行体检标题顶掉
  last="$(tail -c 2000 "$f" 2>/dev/null | tr '\r' '\n' | grep -v '^[[:space:]]*$' | grep -vE '^[0-9]+%\||it/s\]$' | tail -1)"
  if [ -n "$last" ]; then
    say "  ${${f:t}:r}: ${last[1,110]}"
    ERRN=$((ERRN+1))
  fi
done
[ "$ERRN" = "0" ] && say "  ✓ 无 stderr 输出"

# ---- 6. 运行状态文件 ----------------------------------------------------
say ""
say "-- 6. 状态文件"
for f in slot_status.json gate_status.json; do
  if [ -f "$REPORTS/$f" ]; then
    say "  $f: $(tail -c 300 "$REPORTS/$f" | tr -d '\n' | cut -c1-140)"
  else
    alarm "缺 $f"
  fi
done
say ""
say "======== 体检结束 ========"
