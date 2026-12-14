#!/bin/zsh
# -*- mode: shell-script; coding: utf-8 -*-
#
# 17:35 盘后行情复盘 + 明日竞价作战计划（龙虎榜档）· launchd 入口
# ---------------------------------------------------------------------------
# 背景：这条任务原来只活在 WorkBuddy 应用内的 automation 里（17:35，龙虎榜披露
#       后跑 market_review.py），应用不开就不触发。2026-11-30 切新机、弃用
#       WorkBuddy 后它直接消失 —— 表现为 15:30 复盘报告里「battle_plan_latest.json
#       缺失」，次日「盘后作战」供票源空转。
#
# 产物（全部落在 <仓库>/reports）：
#   market_review_<日期>.md      人看的行情复盘 + 明日作战计划
#   battle_plan_<次日>.json      机器读的作战计划（ADR-0052，供票源「盘后作战」）
#   battle_plan_latest.json      固定名副本
#
# 与 15:30 策略复盘（run_slot.sh 盘后复盘）分工：
#   15:30 = 验证昨日建议 / 规则纪律 / 策略调整（人审台账）
#   17:35 = 龙虎榜披露后的行情全景 + 明日竞价作战计划（机器可读）
#
# 用法：
#   run_review1735.sh            # 正常运行（launchd 调用）
#   run_review1735.sh --date 2026-11-27   # 补跑指定日期
#   run_review1735.sh --selftest          # 离线自检
#
# 退出码：0 成功 / 非 0 失败
# ---------------------------------------------------------------------------

set -u

SCRIPT_DIR="${SCRIPT_DIR:-${0:A:h}}"          # <仓库>/market-advisor/scripts
REPO_DIR="${REPO_DIR:-${SCRIPT_DIR:h:h}}"     # <仓库>
for _envf in "$REPO_DIR/config/local.env" "$REPO_DIR/config/secrets.env"; do
  [ -f "$_envf" ] && source "$_envf"
done

PY="${MARKET_PY:-$(command -v python3)}"
[ -x "$PY" ] || { print -r -- "[FATAL] 找不到可用的 Python：$PY"; exit 2; }

# 报告目录：默认仓库内，与 config.py 同口径；REPORTS_DIR 可覆盖
export REPORTS_DIR="${REPORTS_DIR:-$REPO_DIR/reports}"
mkdir -p "$REPORTS_DIR" "$REPO_DIR/reports/logs"

# 绕过代理（行情源直连），与 market_review.py 内部策略一致
unset HTTP_PROXY HTTPS_PROXY http_proxy https_proxy ALL_PROXY all_proxy

cd "$REPO_DIR" || exit 2
LOG="$REPO_DIR/reports/logs/review1735.log"
print -r -- "===== $(date '+%F %T') 17:35 行情复盘开始 =====" | tee -a "$LOG"

"$PY" -u market_review.py "$@" 2>&1 | tee -a "$LOG"
RC=${pipestatus[1]}

if [ "$RC" = "0" ] && [[ " $* " == *" --selftest "* ]]; then
  print -r -- "===== $(date '+%F %T') 自检通过（未产出报告）=====" | tee -a "$LOG"
elif [ "$RC" = "0" ]; then
  # 复盘闭环补刀（2026-12-12）：龙虎榜 17:35 才披露，15:12 那轮 review_core 的 C 池
  # 必然是空的。这里用「已披露的龙虎榜」重跑一次三池计划，同日文件覆盖，
  # 把事件池（净买榜）补齐 —— 否则 C 池永远只有 A/B 两池在跑。
  _rc_date="$(date +%Y%m%d)"
  case " $* " in *" --date "*) _rc_date="$(print -r -- "$*" | sed -n 's/.*--date \([0-9]\{8\}\).*/\1/p')" ;; esac
  [ -z "$_rc_date" ] && _rc_date="$(date +%Y%m%d)"
  # 龙虎榜体检（2026-12-12）：分档算"净买多少才值得跟"，日报第六节引用。
  # 放在补 C 池之前，同一份龙虎榜数据只取一次；失败不阻断后续步骤。
  print -r -- "----- $(date '+%F %T') 龙虎榜体检（分档期望值）-----" | tee -a "$LOG"
  "$PY" -u lhb_profile.py --days 20 2>&1 | tee -a "$LOG"
  # 游资/席位维度复盘（2026-12-14）：把「哪只票被净买」升级成「哪个游资买了什么」。
  # 外号映射见 config/seat_alias.json（社区归纳，非官方）；失败不阻断后续补 C 池。
  print -r -- "----- $(date '+%F %T') 游资席位复盘 -----" | tee -a "$LOG"
  "$PY" -u lhb_seats.py "$_rc_date" 2>&1 | tee -a "$LOG"
  # 游资存续追踪（2026-12-14）：从"今天谁买了"进到"这个游资还在不在、待了几天"。
  # 单席位历史要走 300+ 页分页，第一次全量约 15 分钟，之后走 data/lhb_seat_hist 缓存。
  # 个股地图自动挑「连板最高的 3 只 + 成交 10 亿以上换手最高的 2 只」，失败不阻断补 C 池。
  print -r -- "----- $(date '+%F %T') 游资存续追踪 -----" | tee -a "$LOG"
  "$PY" -u lhb_track.py "$_rc_date" 2>&1 | tee -a "$LOG"
  # 次日竞价盯盘清单（2026-12-14）：当日封单额度 TOP10 写进 config/auction_watch.json，
  # 次日 09:14 的 run_auction.sh 直接读它 —— 换票不用改代码。失败不阻断补 C 池。
  print -r -- "----- $(date '+%F %T') 次日竞价盯盘清单（封单 TOP10）-----" | tee -a "$LOG"
  "$PY" -u auction_pick.py "$_rc_date" 2>&1 | tee -a "$LOG"
  print -r -- "----- $(date '+%F %T') 复盘闭环：用龙虎榜补 C 池（源日期 $_rc_date）-----" | tee -a "$LOG"
  "$PY" -u review_core.py --plan "$_rc_date" 2>&1 | tee -a "$LOG"
  print -r -- "----- $(date '+%F %T') C 池补齐结束 rc=${pipestatus[1]} -----" | tee -a "$LOG"
  print -r -- "===== $(date '+%F %T') 完成（battle_plan_latest.json 已刷新）=====" | tee -a "$LOG"
else
  print -r -- "===== $(date '+%F %T') 失败 rc=$RC =====" | tee -a "$LOG"
fi
exit "$RC"
