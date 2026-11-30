#!/bin/zsh
# -*- mode: shell-script; coding: utf-8 -*-
#
# market-monitor 跨机迁移 · 导出端（旧 Mac 上运行）
# ============================================================================
# 分工原则（2026-11-30 自包含改造）：
#   · 代码       → 走 git（clone 即可，不进 bundle）
#   · 定时任务   → 走 deploy/launchd/schedule.tsv（导入端 install_launchd.sh 重建，不进 bundle）
#   · 运行状态   → reports/ + data/（进 bundle）
#   · 本机配置   → config/（进 bundle，含密钥；bundle 本身别乱传）
#
# 用法：
#   scripts/migrate_export.sh                  # 打包到 ~/Desktop
#   scripts/migrate_export.sh /path/to/out.tar.gz
#
# bundle 结构：
#   reports/    ← 闸门 / 模拟盘账户 / 历史报告 / logs
#   data/       ← 运行时状态（排除可重建的 K 线缓存）
#   config/     ← local.env、secrets.env、broker_config.json、pushplus_token.txt
#   ma_outputs/ ← market-advisor/scripts/outputs（历史提示产物，可无）
#   MANIFEST.txt
#
# 退出码：0 成功 / 2 环境异常
# ============================================================================
set -u

REPO_DIR="${MARKET_MONITOR_DIR:-${0:A:h}/..}"
REPO_DIR="${REPO_DIR:A}"
REPORT_DIR="${REPORTS_DIR:-$REPO_DIR/reports}"
STAMP="$(date +%Y%m%d)"
OUT="${1:-$HOME/Desktop/market-monitor-migration_${STAMP}.tar.gz}"

for c in tar rsync; do
  command -v "$c" >/dev/null 2>&1 || { print "FATAL: 缺少 $c"; exit 2; }
done
[ -d "$REPORT_DIR" ] || { print "FATAL: 报告目录不存在 $REPORT_DIR"; exit 2; }
[ -d "$REPO_DIR/data" ] || { print "FATAL: 仓库 data/ 不存在（REPO_DIR=$REPO_DIR）"; exit 2; }
[ -d "$REPO_DIR/config" ] || { print "FATAL: 仓库 config/ 不存在（先跑 scripts/bootstrap.sh）"; exit 2; }

STAGE="$(mktemp -d)/market-monitor-migration_${STAMP}"
mkdir -p "$STAGE"

print "==> [1/5] 运行状态 reports/  ($REPORT_DIR)"
mkdir -p "$STAGE/reports"
rsync -a --exclude='.slot_lock_*' --exclude='.gate_lock_*' "$REPORT_DIR/" "$STAGE/reports/"
print "     $(du -sh "$STAGE/reports" | cut -f1) / $(ls "$STAGE/reports" | wc -l | tr -d ' ') 项"

print "==> [2/5] 运行时 data/（排除可重建缓存）"
mkdir -p "$STAGE/data"
rsync -a --exclude='bottom_kline_cache' --exclude='fut_kline_cache.json' \
      --exclude='*cache*' --exclude='*.bak_*' "$REPO_DIR/data/" "$STAGE/data/"
print "     $(du -sh "$STAGE/data" | cut -f1)"

print "==> [3/5] 本机配置与密钥 config/（bundle 内含密钥，注意传输安全）"
mkdir -p "$STAGE/config"
rsync -a "$REPO_DIR/config/" "$STAGE/config/"
for f in "$STAGE/config"/*(N); do
  case "${f:t}" in
    *.example) print "     模板 ${f:t}";;
    *) print "     私有 ${f:t}";;
  esac
done

print "==> [4/5] 历史提示产物 outputs/（可无）"
if [ -d "$REPO_DIR/market-advisor/scripts/outputs" ]; then
  rsync -a "$REPO_DIR/market-advisor/scripts/outputs/" "$STAGE/ma_outputs/"
  print "     $(du -sh "$STAGE/ma_outputs" | cut -f1)"
else
  print "     [INFO] 无 outputs/，跳过"
fi

print "==> [5/5] MANIFEST + 打包"
cat > "$STAGE/MANIFEST.txt" <<EOF
market-monitor 迁移包 ${STAMP}（自包含架构版）
- reports/    → 新机 <仓库>/reports（rsync 合并，不删已有）
- data/       → 新机 <仓库>/data（合并）
- config/     → 新机 <仓库>/config（已存在则不覆盖，FORCE=1 可强改）
- ma_outputs/ → 新机 <仓库>/market-advisor/scripts/outputs/
【新机上要自己做的两件事】
- 装 Python 3.9+ 与依赖：见 docs/INSTALL.md §3，或 scripts/bootstrap.sh --install
- 重建定时任务：scripts/install_launchd.sh（定义在 deploy/launchd/schedule.tsv）
【不打包】
- 代码（git clone 即可）· launchd plist（由 schedule.tsv 重新生成）
- ~/.ssh（git push 用，安全起见不打包）
EOF

tar -czf "$OUT" -C "${STAGE:h}" "market-monitor-migration_${STAMP}"
print ""
print "== 导出完成: ${OUT}（$(du -h "$OUT" | cut -f1)）=="
print "   新机：git clone 仓库 → scripts/migrate_import.sh ${OUT:t}"
