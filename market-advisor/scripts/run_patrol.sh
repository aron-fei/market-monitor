#!/bin/zsh
# -*- mode: shell-script; coding: utf-8 -*-
#
# 09:10 调度链路健康巡检 · launchd 入口
# ---------------------------------------------------------------------------
# 背景：原 WorkBuddy 里有一条「调度链路健康巡检（四时段+10:40）」09:10 automation，
#       用来在开盘前发现「昨天某时段静默没跑」。弃用 WorkBuddy 后这条巡检没了，
#       失败就只剩日志里一行，没人看 —— 2026-11-30 的 akshare 版本事故正是这种
#       「exit=0 但报告没出」的静默失败，跑一整天都没人发现。
#
# 做法：复用 scripts/status.sh -q（只输出 [!] 异常行，正常时零输出）。
#       有异常 → 打印 + 桌面通知弹窗；无异常 → 静默退出，不打扰。
#
# 用法：
#   run_patrol.sh           # 正常运行（launchd 09:10 调用）
#   run_patrol.sh -v        # 连正常项一起打印（人工排障用）
#
# 退出码：0 一切正常 / 3 发现异常（异常内容见输出与弹窗）
# ---------------------------------------------------------------------------

set -u

SCRIPT_DIR="${SCRIPT_DIR:-${0:A:h}}"          # <仓库>/market-advisor/scripts
REPO_DIR="${REPO_DIR:-${SCRIPT_DIR:h:h}}"     # <仓库>
for _envf in "$REPO_DIR/config/local.env" "$REPO_DIR/config/secrets.env"; do
  [ -f "$_envf" ] && source "$_envf"
done

LOG_DIR="$REPO_DIR/reports/logs"
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/patrol0910.log"

STATUS="$REPO_DIR/scripts/status.sh"
[ -x "$STATUS" ] || { print -r -- "[FATAL] 缺 $STATUS"; exit 2; }

if [ "${1:-}" = "-v" ]; then
  OUT="$("$STATUS" 2>&1)"
else
  OUT="$("$STATUS" -q 2>&1)"
fi

print -r -- "===== $(date '+%F %T') 09:10 巡检 =====" >> "$LOG"
print -r -- "$OUT" >> "$LOG"

# 判定只看异常行（[!] 前缀）；正常信息行不触发告警
ALARMS="$(print -r -- "$OUT" | grep -E '\[!\]')"
if [ -z "$ALARMS" ]; then
  exit 0
fi

print -r -- "$ALARMS"

# 桌面通知：取前 3 条异常做摘要，避免通知过长
BRIEF="$(print -r -- "$ALARMS" | head -3 | sed 's/^[[:space:]]*//' | tr '\n' ';')"
[ -n "$BRIEF" ] && osascript -e "display notification \"${BRIEF//\"/\'}\" with title \"market-monitor 巡检异常\" sound name \"Basso\"" >/dev/null 2>&1
exit 3
