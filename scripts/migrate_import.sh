#!/bin/zsh
# -*- mode: shell-script; coding: utf-8 -*-
#
# market-monitor 跨机迁移 · 导入端（新 Mac 上运行）
# ============================================================================
# 前置：1) 新机已 git clone 仓库并 cd 进去
#       2) 旧机 scripts/migrate_export.sh 产出的 tar.gz 已传到本机
#
# 用法：
#   scripts/migrate_import.sh /path/to/market-monitor-migration_YYYYMMDD.tar.gz
#   FORCE=1 scripts/migrate_import.sh ...   # 覆盖新机已存在的 config/
#
# 做什么：
#   1. 解包并校验 MANIFEST
#   2. reports/ → <仓库>/reports（合并，不删）
#   3. data/    → <仓库>/data（合并）
#   4. config/  → <仓库>/config（已存在则跳过，FORCE=1 覆盖）
#   5. ma_outputs/ → market-advisor/scripts/outputs/
#   6. 兼容软链 ~/Work/reports → <仓库>/reports（老脚本可能引用）
#   7. 自检 + 提示后续两步（bootstrap / install_launchd）
#
# 退出码：0 全部成功 / 1 有失败项
# ============================================================================
set -u

BUNDLE="${1:-}"
REPO_DIR="${MARKET_MONITOR_DIR:-${0:A:h}/..}"
REPO_DIR="${REPO_DIR:A}"
REPORT_DIR="${REPORTS_DIR:-$REPO_DIR/reports}"
PY="${MARKET_PY:-/opt/homebrew/anaconda3/bin/python3}"
FORCE="${FORCE:-0}"
FAIL=0

note()  { print -r -- "$*" }
fail()  { print -r -- "  [FAIL] $*"; FAIL=1 }
pass()  { print -r -- "  [PASS] $*" }

[ -n "$BUNDLE" ] && [ -f "$BUNDLE" ] || { note "用法: $0 <migrate_export.sh 产出的 tar.gz>"; exit 2 }
[ -d "$REPO_DIR/market-advisor" ] || { note "FATAL: 请先 git clone 仓库（缺 market-advisor/）: $REPO_DIR"; exit 2 }

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

note "==> [1/6] 解包并校验"
tar -xzf "$BUNDLE" -C "$TMP" || { note "FATAL: 解包失败"; exit 2 }
_cands=("$TMP"/market-monitor-migration_*(N))
[ ${#_cands} -eq 1 ] || { note "FATAL: 解包后没找到唯一目录"; exit 2 }
SRC="${_cands[1]}"
[ -f "$SRC/MANIFEST.txt" ] || { note "FATAL: 不是本项目的迁移包（缺 MANIFEST.txt）"; exit 2 }
pass "MANIFEST 校验通过"

note "==> [2/6] reports → $REPORT_DIR"
mkdir -p "$REPORT_DIR"
rsync -a "$SRC/reports/" "$REPORT_DIR/" \
  && pass "报告目录恢复（$(ls "$REPORT_DIR" | wc -l | tr -d ' ') 项）" || fail "reports 恢复失败"

note "==> [3/6] data → $REPO_DIR/data"
mkdir -p "$REPO_DIR/data"
rsync -a "$SRC/data/" "$REPO_DIR/data/" && pass "data 运行时状态合并" || fail "data 合并失败"

note "==> [4/6] config → $REPO_DIR/config"
mkdir -p "$REPO_DIR/config"
if [ -f "$REPO_DIR/config/secrets.env" ] && [ "$FORCE" != "1" ]; then
  note "  [INFO] 新机已有 config/secrets.env，跳过（FORCE=1 可覆盖）"
  # 只补缺失的模板，不动私有配置
  rsync -a --ignore-existing "$SRC/config/" "$REPO_DIR/config/" 2>/dev/null
else
  rsync -a "$SRC/config/" "$REPO_DIR/config/" && pass "config 恢复（含密钥，权限收紧）"
  chmod 600 "$REPO_DIR/config/secrets.env" 2>/dev/null
  chmod 600 "$REPO_DIR/config/broker_config.json" 2>/dev/null
fi

note "==> [5/6] outputs + 老路径软链"
if [ -d "$SRC/ma_outputs" ]; then
  mkdir -p "$REPO_DIR/market-advisor/scripts/outputs"
  rsync -a "$SRC/ma_outputs/" "$REPO_DIR/market-advisor/scripts/outputs/" \
    && pass "历史提示产物恢复" || fail "outputs 恢复失败"
else
  note "  [INFO] bundle 无 outputs/"
fi
# 老脚本 ~/Work/reports 兼容软链（单根架构下报表在仓库内）
if [ -d "$HOME/Work" ]; then
  if [ -L "$HOME/Work/reports" ]; then
    pass "~/Work/reports 已是软链 → $(readlink "$HOME/Work/reports")"
  elif [ -e "$HOME/Work/reports" ]; then
    note "  [WARN] ~/Work/reports 是实体目录，未改动（老报表留在原处）"
  else
    ln -sfn "$REPORT_DIR" "$HOME/Work/reports" && pass "~/Work/reports → $REPORT_DIR"
  fi
fi

note "==> [6/6] 自检"
[ -x "$PY" ] || fail "python 不存在: $PY（装 Python 后设 MARKET_PY，见 docs/INSTALL.md §3）"
if [ -x "$PY" ]; then
  "$PY" -c 'import akshare, pandas, requests, flask' 2>/dev/null \
    && pass "基础依赖可导入" || fail "依赖不全 → scripts/bootstrap.sh --install"
  for f in reports/trade_gate.json reports/backtest_database.json data/watchlist.json; do
    [ -f "$REPO_DIR/$f" ] && pass "$f 在位" || note "  [INFO] 缺 $f（首次跑会自动生成）"
  done
fi

print ""
if [ "$FAIL" = "1" ]; then
  print "== 导入完成但有失败项 =="
  exit 1
fi
print "== 导入完成。接下来两步 =="
print "   1) scripts/bootstrap.sh            # 环境与配置自检（缺依赖会提示装法）"
print "   2) scripts/install_launchd.sh      # 按 schedule.tsv 重建 9 个定时任务"
print "   3) scripts/status.sh               # 体检"
