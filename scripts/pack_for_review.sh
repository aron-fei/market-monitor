#!/usr/bin/env bash
# -*- mode: shell-script; coding: utf-8 -*-
#
# 生成「可外发」的干净快照（zip）——给第三方审阅 / 离线分析用
# ---------------------------------------------------------------------------
# 为什么需要它：
#   scripts/export_public.sh 负责「开源发布」，用 git archive HEAD 只导出被跟踪
#   的文件，天然排除 config/secrets.env 与全部运行时数据 —— 这条路是安全的。
#   但「把当前工作目录原样打一个 zip 发给别人」是最常见的误操作，而 zip 打包
#   **不看 .gitignore**：config/secrets.env 会被一起打包带走。
#   本脚本提供第二条安全通道：同样从 git archive HEAD 起步，再脱敏 + 自检，
#   最后才打成 zip。
#
# 用法：
#   scripts/pack_for_review.sh                    # → ~/Desktop/market-monitor-snapshot-<日期>.zip
#   scripts/pack_for_review.sh /tmp/mm.zip        # 指定输出文件
#
# 产出的 zip 里保证没有：
#   config/secrets.env、config/local.env、data/access_key.json、
#   任何 /Users/<用户名>/ 或 /home/<用户名>/ 绝对路径、脱敏清单里的个人标识
#
# 说明：仓库其它脚本用 zsh，本脚本刻意用 bash（macOS 自带 bash 3.2 可直接跑，
#       且语法更保守，便于在任意机器上执行）。
# ---------------------------------------------------------------------------

set -u
shopt -s nullglob

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
TARGET="${1:-$HOME/Desktop/market-monitor-snapshot-$(date +%Y%m%d).zip}"

# ---- 0. 前置检查：必须是 git 仓库且有提交 --------------------------------
if ! git -C "$REPO_DIR" rev-parse --verify HEAD >/dev/null 2>&1; then
  printf '%s\n' "[FATAL] $REPO_DIR 不是有提交的 git 仓库，无法安全导出（没有 HEAD 就无从知道哪些文件是安全的）"
  exit 2
fi

STAGE="$(mktemp -d "${TMPDIR:-/tmp}/mm-snapshot.XXXXXX")"
trap 'rm -rf "$STAGE"' EXIT

# ---- 1. 只导出被 git 跟踪的文件 -----------------------------------------
# 关键：git archive HEAD 只含跟踪文件 → config/secrets.env、data/、reports/、
# .archive/ 等未跟踪/被忽略的内容天然不会进入快照。
mkdir -p "$STAGE"
git -C "$REPO_DIR" archive HEAD | tar -x -C "$STAGE" || {
  printf '%s\n' "[FATAL] git archive 失败"; exit 1; }

# ---- 2. 剔除只对本机作者有意义的内部工作稿 ------------------------------
PRUNE=(
  docs/health_check_*
  docs/cutover_*
  docs/kaipanla_*
  fix_rj_position_*.py
)
for pat in "${PRUNE[@]}"; do
  for f in "$STAGE"/$pat; do
    rm -rf "$f"
    printf '%s\n' "  [剔除] ${f#"$STAGE"/}"
  done
done

# ---- 3. 脱敏：本机家目录 / 个人标识 -------------------------------------
# sed -i 的写法 BSD(macOS) 与 GNU(Linux) 不同，这里探测一次，后面统一用 $SED_INPLACE。
if sed --version >/dev/null 2>&1; then
  SED_INPLACE="sed -i"          # GNU sed
else
  SED_INPLACE="sed -i ''"       # BSD sed（macOS 自带）
fi
export SED_INPLACE

find "$STAGE" -type f -print0 |
  xargs -0 -I{} /bin/sh -c 'case "$0" in
      *.png|*.jpg|*.jpeg|*.gif|*.ico|*.pdf|*.zip|*.gz|*.whl|*.woff*) exit 0 ;;
    esac
    if command -v file >/dev/null 2>&1; then
      case "$(file -b --mime "$0" 2>/dev/null)" in
        *binary*) exit 0 ;;
      esac
    fi
    $SED_INPLACE -E -e "s#/Users/[A-Za-z0-9._-]+#~#g" \
      -e "s#/home/[A-Za-z0-9._-]+#~#g" "$0"' {} 2>/dev/null

SCRUB_FILE="$REPO_DIR/config/public_scrub.txt"
if [ -f "$SCRUB_FILE" ]; then
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in ''|'#'*) continue ;; esac
    pat="${line%%=*}"; rep="${line#*=}"
    [ -z "$pat" ] && continue
    find "$STAGE" -type f -print0 |
      xargs -0 -I{} /bin/sh -c '
        case "$0" in *.png|*.jpg|*.jpeg|*.gif|*.ico|*.pdf|*.zip|*.gz|*.whl) exit 0 ;;
        $SED_INPLACE -E -e "s#$1#$2#g" "$0"' {} "$pat" "$rep" 2>/dev/null
  done < "$SCRUB_FILE"
  printf '%s\n' "  [脱敏] 套用 $(grep -vc '^#' "$SCRUB_FILE" 2>/dev/null | tr -d ' ') 条个人标识规则"
else
  printf '%s\n' "  [提示] 未找到 config/public_scrub.txt，只做家目录归一化"
fi

# ---- 4. 打 zip ----------------------------------------------------------
rm -f "$TARGET"
mkdir -p "$(dirname "$TARGET")"
(cd "$STAGE" && zip -qr -X "$TARGET" .) || {
  printf '%s\n' "[FATAL] zip 失败"; exit 1; }

# ---- 5. 自检：快照里绝不能出现的东西 ------------------------------------
printf '\n%s\n' "== 自检 =="
FAIL=0

# 5.1 不该存在的文件
for pat in "config/secrets.env" "config/local.env" "data/access_key.json" "*.pem" "*.key"; do
  hit="$(cd "$STAGE" && find . \( -path "./$pat" -o -name "$pat" \) 2>/dev/null | head -3)"
  if [ -n "$hit" ]; then
    printf '%s\n' "  [!] 命中敏感文件 $pat → $hit"
    FAIL=1
  fi
done

# 5.2 不该出现的硬编码密钥
#     只认「行首赋值 + 20 位以上密钥状字符」的真凭证，避开注释行与文档示例。
#     文档里的 "# GEMINI_API_KEY=你的key" 这类说明不算命中。
hit="$(grep -rInE '^[[:space:]]*(export[[:space:]]+)?[A-Za-z_][A-Za-z0-9_]*(KEY|SECRET|TOKEN|PASSWORD|PASSWD)[A-Za-z0-9_]*[[:space:]]*=[[:space:]]*[A-Za-z0-9/+-]{16,}' "$STAGE" 2>/dev/null \
       | grep -viE '(your|example|placeholder|xxxx|changeme|replace|dummy|<|你的|示例)' \
       | grep -vE '\(' | head -3)"
if [ -n "$hit" ]; then
  printf '%s\n' "  [!] 疑似硬编码密钥 → $hit"
  FAIL=1
fi

# 5.2b 已知密钥格式定向检查（Google / GitHub / AWS / OpenAI 前缀）
hit="$(grep -rIl -E '(AIza[0-9A-Za-z_-]{30,}|sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{30,}|AKIA[0-9A-Z]{16})' "$STAGE" 2>/dev/null | head -3)"
if [ -n "$hit" ]; then
  printf '%s\n' "  [!] 命中已知格式的密钥 → $hit"
  FAIL=1
fi

# 5.3 绝对家目录
hit="$(grep -rIl -E '/(Users|home)/[A-Za-z0-9._-]+/' "$STAGE" 2>/dev/null | head -3)"
if [ -n "$hit" ]; then
  printf '%s\n' "  [!] 仍有绝对家目录 → $hit"
  FAIL=1
fi

if [ "$FAIL" = "0" ]; then
  printf '%s\n' "  ✓ 未发现密钥文件 / 硬编码密钥 / 绝对家目录"
else
  printf '\n%s\n' "  [FATAL] 自检未通过，快照已生成但**不要外发**：$TARGET"
  exit 1
fi

printf '\n%s\n' "== 完成 =="
printf '%s\n' "  快照：$TARGET"
printf '%s\n' "  大小：$(du -h "$TARGET" | cut -f1)"
printf '%s\n' "  文件：$(cd "$STAGE" && find . -type f | wc -l | tr -d ' ') 个"
printf '\n%s\n' "  提醒：这是**代码快照**，不含运行时数据（data/ reports/ 账本与缓存）。"
printf '%s\n' "        如果对方需要看报表产物，用 scripts/migrate_export.sh 单独导出。"
