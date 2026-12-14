#!/bin/zsh
# -*- mode: shell-script; coding: utf-8 -*-
#
# 复盘闭环 · launchd 包装器（2026-12-11 新增）
#
# 每天 15:12（收盘后 7 分钟）一条龙：
#   ① settle  —— 对账：昨天写的 if-then 今天兑现了没（触发/收益/止损）
#   ② collect —— 情绪六件套落盘（盘中不写，这里已收盘）
#   ③ plan    —— 次日三池（触发价/买法/止损/仓位/失效条件）
#
# 为什么是 15:12 而不是 15:30：
#   15:30 的 recap 要吃「今日计划对账」的结论，账必须先算完。
#   龙虎榜 17:35 才披露，所以 C 池（事件池）在 15:12 这一轮基本为空，
#   17:35 的 review1735 会再跑一次 plan，把 C 池补齐（同日文件覆盖，不会重复）。
set -u
ROOT="/Users/felix/Workbat/market-monitor-company"
PY="$(sed -n 's/^MARKET_PY=//p' "$ROOT/config/local.env" 2>/dev/null | head -1)"
[ -z "${PY:-}" ] && PY="/opt/homebrew/anaconda3/bin/python3"
LOG="$ROOT/reports/logs/review_core.log"
mkdir -p "$(dirname "$LOG")"
export PYTHONUTF8=1 LANG=en_US.UTF-8
cd "$ROOT" || exit 2

exec >>"$LOG" 2>&1
echo "==== [$(date '+%F %T')] review_core 开始 ===="
"$PY" review_core.py --daily
rc=$?
echo "==== [$(date '+%F %T')] review_core 结束 exit=$rc ===="
exit $rc
