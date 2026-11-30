#!/bin/zsh
# -*- mode: shell-script; coding: utf-8 -*-
#
# 生成「可公开」的干净快照 —— 给开源仓库用，私密工作仓不受任何影响
# ---------------------------------------------------------------------------
# 为什么需要它：
#   私有工作仓里有大量只对作者本人有意义的东西 —— 体检报告、换机计划、
#   逐次验证截图、一次性修仓脚本、以及带本机用户名的路径。这些留在私有仓
#   无妨，但开源出去既没价值又暴露个人信息。
#
#   所以不删私有仓的任何东西；而是从 HEAD 导出一份「白名单快照」，
#   过滤 + 脱敏后在新目录里 git init 成**单提交**仓库 —— 历史不带任何旧路径。
#
# 用法：
#   scripts/export_public.sh                    # → ~/Desktop/market-monitor-public
#   scripts/export_public.sh /tmp/mm-public     # 指定输出目录
#   FORCE=1 scripts/export_public.sh            # 目录已存在时覆盖
#
# 导出后：
#   cd <输出目录> && git remote add origin <你的新仓库> && git push -u origin main
# ---------------------------------------------------------------------------

set -u
setopt null_glob          # 剔除清单里某个模式没有命中时不要报错

SCRIPT_DIR="${0:A:h}"
REPO_DIR="${SCRIPT_DIR:h}"
TARGET="${1:-$HOME/Desktop/market-monitor-public}"

if [ -e "$TARGET" ]; then
  if [ "${FORCE:-0}" = "1" ]; then
    rm -rf "$TARGET"
  else
    print -r -- "[FATAL] 目标已存在：$TARGET"
    print -r -- "        覆盖请用：FORCE=1 $0 ${1:-}"
    exit 2
  fi
fi

# ---- 1. 只导出被 git 跟踪的文件（运行时产物天然不在内）------------------
mkdir -p "$TARGET"
git -C "$REPO_DIR" archive HEAD | tar -x -C "$TARGET" || {
  print -r -- "[FATAL] git archive 失败"; exit 1; }

# ---- 2. 剔除只对本机作者有意义的内部工作稿 -----------------------------
# 说明：这些文件在私有仓里保留，仅在公开快照中剔除。
PRUNE=(
  docs/health_check_*                 # 本机体检报告（含路径与解释器）
  docs/cutover_*                      # 换机/切割计划与试运行清单
  docs/kaipanla_*                     # 第三方站点调研抓取
  docs/m*-verify                       # 逐次 UI 验证截图（开发过程物）
  docs/*差异分析*                      # 内部双入口差异分析
  fix_rj_position_*.py                # 一次性修仓脚本（含个人持仓）
  scripts/watch_open_workbench.sh.retracted_*
)
for pat in $PRUNE; do
  for f in "$TARGET"/$~pat; do
    rm -rf "$f"
    print -r -- "  [剔除] ${f#$TARGET/}"
  done
done

# ---- 3. 脱敏：本机家目录 / 个人标识 ------------------------------------
# 3.1 任何 /Users/<name>/ 或 /home/<name>/ 统一成 ~
# 对所有文本文件生效（含 local.env.example / Dockerfile 这类无扩展名或 .example 文件；
# 只跳过明显的二进制，避免把图片改坏）
find "$TARGET" -type f -print0 |
  xargs -0 -I{} /bin/sh -c 'case "$0" in
      *.png|*.jpg|*.jpeg|*.gif|*.ico|*.pdf|*.zip|*.gz|*.whl|*.woff*) exit 0 ;;
    esac
    case "$(file -b --mime "$0" 2>/dev/null)" in
      *binary*) exit 0 ;;
    esac
    /usr/bin/sed -i "" -E -e "s#/Users/[A-Za-z0-9._-]+#~#g" \
      -e "s#/home/[A-Za-z0-9._-]+#~#g" "$0"' {} 2>/dev/null

# 3.1b 上面会把 "# MARKET_PY=/Users/你的用户名/..." 这类**文档示例**也改成 ~，
# 这是想要的效果（示例不应带真实用户名）。原先按扩展名过滤的那版已废弃。

# 3.2 个人标识（账号 / 主机名 / 邮箱域名）
#     清单放在 config/public_scrub.txt（**不入库**，因为清单本身就写着真实标识），
#     每行 "正则=替换"。脚本本身不含任何个人字符串，公开出去也不泄露。
SCRUB_FILE="$REPO_DIR/config/public_scrub.txt"
if [ -f "$SCRUB_FILE" ]; then
  n=0
  while IFS= read -r line; do
    case "$line" in ''|'#'*) continue ;; esac
    pat="${line%%=*}"; rep="${line#*=}"
    [ -z "$pat" ] && continue
    find "$TARGET" -type f -print0 |
      xargs -0 -I{} /bin/sh -c '
        case "$0" in *.png|*.jpg|*.jpeg|*.gif|*.ico|*.pdf|*.zip|*.gz|*.whl) exit 0 ;; esac
        /usr/bin/sed -i "" -E -e "s#$1#$2#g" "$0"' {} "$pat" "$rep" 2>/dev/null
    n=$((n+1))
  done < "$SCRUB_FILE"
  print -r -- "  [脱敏] 套用 $(grep -vc '^#' "$SCRUB_FILE" 2>/dev/null | tr -d ' ') 条规则"
else
  print -r -- "  [提示] 未找到 config/public_scrub.txt，只做家目录归一化"
  print -r -- "        需要替换账号/邮箱时：cp config/public_scrub.txt.example config/public_scrub.txt 再填"
fi

# ---- 4. 单提交仓库（不带任何历史）--------------------------------------
cd "$TARGET" || exit 1
git init -q
git add -A
git -c user.name="market-monitor" -c user.email="noreply@example.com" \
    commit -q -m "market-monitor: initial public release

A股龙头战法自动决策工作台（行情看板 / 定时报告 / 模拟盘复盘）。
单机自包含部署：bootstrap.sh → install_launchd.sh。
运行时数据不入库，每台机器各一份。"
git branch -M main

# ---- 5. 自检：确认没有残留的个人信息 ----------------------------------
print -r -- ""
print -r -- "== 自检：敏感串扫描 =="
# 扫描用的模式来自私有清单，脚本本身不写任何真实标识
_scan=()
if [ -f "$SCRUB_FILE" ]; then
  while IFS= read -r line; do
    case "$line" in ''|'#'*) continue ;; esac
    _scan+=("${line%%=*}")
  done < "$SCRUB_FILE"
fi
_scan+=('/Users/[A-Za-z0-9._-]+/' '/home/[A-Za-z0-9._-]+/')   # 兜底：任何绝对家目录

LEFT=""
for pat in $_scan; do
  hit="$(grep -rIl -E "$pat" . 2>/dev/null --exclude-dir=.git | head -3)"
  [ -n "$hit" ] && LEFT="$LEFT
$pat → $hit"
done
if [ -z "$LEFT" ]; then
  print -r -- "  ✓ 未发现个人标识 / 绝对家目录"
else
  print -r -- "  [!] 仍有命中，请人工确认：$LEFT"
fi

print -r -- ""
print -r -- "== 完成 =="
print -r -- "  目录：$TARGET"
print -r -- "  文件：$(git ls-files | wc -l | tr -d ' ') 个   提交：$(git rev-list --count HEAD) 个"
print -r -- ""
print -r -- "  下一步："
print -r -- "    cd $TARGET"
print -r -- "    git remote add origin <你的新仓库地址>"
print -r -- "    git push -u origin main"
