#!/bin/zsh
# -*- mode: shell-script; coding: utf-8 -*-
#
# market-monitor · launchd 定时任务安装器
# ============================================================================
# 唯一输入：deploy/launchd/schedule.tsv（改时间只改那个文件，不要手改 plist）
#
# 用法：
#   scripts/install_launchd.sh --dry-run        # 只生成到 deploy/launchd/out/，不动系统
#   scripts/install_launchd.sh                  # 备份旧 plist → 安装 → 重载
#   scripts/install_launchd.sh --jobs slot0925,gate1535   # 只装指定几个
#   scripts/install_launchd.sh --uninstall      # 卸载（plist 先备份）
#
# 生成物与旧机的差异只有两处，属预期：
#   1. 脚本路径 ~/.workbuddy/skills/market-advisor/scripts/ → <仓库>/market-advisor/scripts/
#   2. 日志 /tmp/market-advisor-*.log → <仓库>/reports/logs/*.log
# 其余字段（Weekday 1-5、Hour/Minute、RunAtLoad、WorkingDirectory）逐字节保持原样。
# ============================================================================

set -u

SCRIPT_DIR="${0:A:h}"                    # <仓库>/scripts
REPO_DIR="${REPO_DIR:-${SCRIPT_DIR:h}}"  # <仓库>
TSV="$REPO_DIR/deploy/launchd/schedule.tsv"
MA_DIR="$REPO_DIR/market-advisor/scripts"
LA_DIR="$HOME/Library/LaunchAgents"
LOG_DIR="$REPO_DIR/reports/logs"
OUT_DIR="$REPO_DIR/deploy/launchd/out"
STAMP="$(date +%Y%m%d_%H%M%S)"

DRY=0
UNINSTALL=0
JOBS=""

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run)   DRY=1 ;;
    --uninstall) UNINSTALL=1 ;;
    --jobs)      JOBS="${2:-}"; shift ;;
    -h|--help)   sed -n '3,22p' "$0"; exit 0 ;;
    *) echo "[FATAL] 未知参数: $1（--help 看用法）"; exit 2 ;;
  esac
  shift
done

[ -f "$TSV" ] || { echo "[FATAL] 缺 $TSV"; exit 2; }

# ---- 本机 Python（写进 flask plist）--------------------------------------
PY="/opt/homebrew/anaconda3/bin/python3"
if [ -f "$REPO_DIR/config/local.env" ]; then
  . "$REPO_DIR/config/local.env"
fi
PY="${MARKET_PY:-$PY}"

_sel() {  # 是否选中该 job
  [ -z "$JOBS" ] && return 0
  case ",$JOBS," in *",$1,"*) return 0 ;; *) return 1 ;; esac
}

_write_plist() {  # label kind time entry args flags -> 输出 plist 文本
  local label="$1" kind="$2" time="$3" entry="$4" args="$5" flags="$6"
  local tag="${label##*.}"
  local out="$LOG_DIR/${tag}.out.log" err="$LOG_DIR/${tag}.err.log"

  echo '<?xml version="1.0" encoding="UTF-8"?>'
  echo '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">'
  echo '<plist version="1.0">'
  echo '<dict>'
  echo "  <key>Label</key><string>${label}</string>"

  if [ "$kind" = "daemon" ]; then
    echo '  <key>ProgramArguments</key>'
    echo '  <array>'
    echo "    <string>${PY}</string>"
    echo "    <string>-u</string>"
    echo "    <string>${REPO_DIR}/${entry}</string>"
    echo '  </array>'
    echo "  <key>WorkingDirectory</key><string>${REPO_DIR}</string>"
  else
    echo '  <key>ProgramArguments</key>'
    echo '  <array>'
    echo '    <string>/bin/zsh</string>'
    echo "    <string>${MA_DIR}/${entry}</string>"
    [ "$args" != "-" ] && echo "    <string>${args}</string>"
    echo '  </array>'
    echo "  <key>WorkingDirectory</key><string>${MA_DIR}</string>"
    echo '  <key>StartCalendarInterval</key>'
    echo '  <array>'
    local hh="${time%%:*}" mm="${time##*:}"
    local w
    for w in 1 2 3 4 5; do
      echo '    <dict>'
      echo "      <key>Weekday</key><integer>${w}</integer>"
      echo "      <key>Hour</key><integer>$((10#${hh}))</integer>"
      echo "      <key>Minute</key><integer>$((10#${mm}))</integer>"
      echo '    </dict>'
    done
    echo '  </array>'
    echo '  <key>RunAtLoad</key><false/>'
  fi

  case ",$flags," in
    *,KeepAlive=1,*) echo '  <key>KeepAlive</key><true/>' ;;
  esac
  case ",$flags," in
    *,RunAtLoad=1,*) echo '  <key>RunAtLoad</key><true/>' ;;
  esac
  case "$flags" in
    *ProcessType=Background*) echo '  <key>ProcessType</key><string>Background</string>' ;;
  esac

  echo "  <key>StandardOutPath</key><string>${out}</string>"
  echo "  <key>StandardErrorPath</key><string>${err}</string>"
  echo '</dict>'
  echo '</plist>'
}

mkdir -p "$LOG_DIR" "$OUT_DIR"

n_ok=0; n_skip=0; FAILN=0
while IFS=$'\t' read -r label kind time entry args flags; do
  case "$label" in ''|\#*) continue ;; esac
  _sel "${label##*.}" || { n_skip=$((n_skip+1)); continue; }

  if [ "$UNINSTALL" = "1" ]; then
    local_bak="$REPO_DIR/.archive/plists_backup_${STAMP}"
    mkdir -p "$local_bak"
    if [ -f "$LA_DIR/$label.plist" ]; then
      cp "$LA_DIR/$label.plist" "$local_bak/"
      launchctl bootout "gui/$UID/$label" 2>/dev/null
      rm -f "$LA_DIR/$label.plist"
      echo "[卸载] $label（原 plist 备份: .archive/plists_backup_${STAMP}/）"
      n_ok=$((n_ok+1))
    else
      echo "[跳过] $label 未安装"
    fi
    continue
  fi

  _write_plist "$label" "$kind" "$time" "$entry" "$args" "$flags" > "$OUT_DIR/$label.plist"
  plutil -lint "$OUT_DIR/$label.plist" >/dev/null || { echo "[FATAL] $label plist 语法错误"; exit 2; }

  if [ "$DRY" = "1" ]; then
    echo "[DRY] 生成 $OUT_DIR/$label.plist"
    n_ok=$((n_ok+1))
    continue
  fi

  mkdir -p "$REPO_DIR/.archive/plists_backup_${STAMP}"
  [ -f "$LA_DIR/$label.plist" ] && cp "$LA_DIR/$label.plist" "$REPO_DIR/.archive/plists_backup_${STAMP}/"
  cp "$OUT_DIR/$label.plist" "$LA_DIR/$label.plist"
  # bootout 后 launchd 释放标签有延迟，直接 bootstrap 会偶发 "Input/output error" → 重试 3 次
  launchctl bootout "gui/$UID/$label" 2>/dev/null
  _i=1
  while [ "$_i" -le 3 ]; do
    sleep 1
    if launchctl bootstrap "gui/$UID" "$LA_DIR/$label.plist" 2>/dev/null; then
      echo "[装好] $label"
      n_ok=$((n_ok+1))
      break
    fi
    _i=$((_i+1))
  done
  if [ "$_i" -gt 3 ]; then
    echo "[FAIL] $label 三次 bootstrap 均失败 → launchctl print gui/$UID/$label 查原因"
    FAILN=$((FAILN+1))
  fi
done < "$TSV"

echo
if [ "$UNINSTALL" = "1" ]; then
  echo "== 卸载完成：$n_ok 个 =="
elif [ "$DRY" = "1" ]; then
  echo "== DRY-RUN：生成 $n_ok 个到 deploy/launchd/out/（系统未改动）=="
  echo "   下一步：diff -u ~/Library/LaunchAgents/<label>.plist deploy/launchd/out/<label>.plist"
else
  echo "== 安装完成：$n_ok 个（跳过 $n_skip，失败 $FAILN）=="
  echo "   自检：zsh scripts/status.sh   （status.sh 是 zsh 脚本，bash 跑不了）"
  [ "$FAILN" -gt 0 ] && exit 1
fi
