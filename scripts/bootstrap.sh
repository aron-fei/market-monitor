#!/bin/zsh
# -*- mode: shell-script; coding: utf-8 -*-
#
# market-monitor · 环境自检与初始化（新机第一步就跑这个）
# ============================================================================
# 用法：
#   scripts/bootstrap.sh            # 检查 + 建目录 + 生成配置模板（不改系统）
#   scripts/bootstrap.sh --check    # 只检查，不写任何文件
#   scripts/bootstrap.sh --install  # 缺依赖时用清华镜像自动 pip 安装
#
# 退出码：0 全部就绪 / 1 有阻塞项（输出里标 [FAIL]）
# ============================================================================

set -u

SCRIPT_DIR="${0:A:h}"
REPO_DIR="${REPO_DIR:-${SCRIPT_DIR:h}}"
MA_DIR="$REPO_DIR/market-advisor/scripts"
CHECK_ONLY=0
DO_INSTALL=0
for a in "$@"; do
  case "$a" in
    --check)   CHECK_ONLY=1 ;;
    --install) DO_INSTALL=1 ;;
    -h|--help) sed -n '3,14p' "$0"; exit 0 ;;
  esac
done

FAIL=0
ok()   { print -r -- "  [PASS] $*" }
bad()  { print -r -- "  [FAIL] $*"; FAIL=1 }
info() { print -r -- "  [INFO] $*" }

print -r -- "== market-monitor bootstrap =="
print -r -- "  仓库根: $REPO_DIR"

# ---- 1. 系统 -------------------------------------------------------------
print -r -- "-- 1/7 系统"
[ "$(uname -s)" = "Darwin" ] && ok "macOS $(sw_vers -productVersion)" || bad "非 macOS（本项目定时任务依赖 launchd）"
[ -d "$MA_DIR" ] && ok "market-advisor/scripts 存在" || bad "缺 $MA_DIR（仓库不完整？）"

# ---- 2. Python ----------------------------------------------------------
print -r -- "-- 2/7 Python"
[ -f "$REPO_DIR/config/local.env" ] && . "$REPO_DIR/config/local.env"
# BOOTSTRAP_PY 可强制指定基础解释器：新机 Python 太新、依赖没有预编译包时，
# brew install python@3.13 之后用 BOOTSTRAP_PY=/opt/homebrew/bin/python3.13 重跑。
PY="${BOOTSTRAP_PY:-${MARKET_PY:-}}"
if [ -z "$PY" ] || [ ! -x "$PY" ]; then
  for c in /opt/homebrew/anaconda3/bin/python3 "$HOME/anaconda3/bin/python3" \
           "$HOME/miniconda3/bin/python3" /opt/homebrew/bin/python3 /usr/bin/python3; do
    [ -x "$c" ] && PY="$c" && break
  done
fi
if [ -z "$PY" ] || [ ! -x "$PY" ]; then
  bad "找不到 python3。装法见 docs/INSTALL.md §3（Miniconda 最省事）"
else
  PVER="$("$PY" -c 'import sys;print("%d.%d"%sys.version_info[:2])' 2>/dev/null)"
  ok "python $PVER  $PY"
  awk -v v="$PVER" 'BEGIN{split(v,a,".");exit !(a[1]>3 || (a[1]==3 && a[2]>=9))}' \
    && ok "版本 ≥ 3.9" || bad "版本过低（需 3.9+，推荐 3.11/3.12）"
  # 3.14+ 太新时部分库还没有预编译包；requirements 已写下限，通常能取到新版轮子，
  # 万一还是报 No matching distribution，用 BOOTSTRAP_PY 指到 python@3.13 重跑。
  awk -v v="$PVER" 'BEGIN{split(v,a,".");exit !(a[1]>3 || (a[1]==3 && a[2]>=14))}' \
    && info "Python 较新（$PVER）：装依赖失败时见 docs/INSTALL.md §8（可 BOOTSTRAP_PY 指到 3.13）"
fi

# ---- 2.1 PEP 668：受管 Python 自动改走仓库内 venv -------------------------
# Homebrew 装的 python3（3.12+）在 stdlib 里放了 EXTERNALLY-MANAGED 标记，pip 直装会被拒：
#   error: externally-managed-environment
# 这不是权限问题，是 PEP 668 的设计。对策：在仓库内建 .venv，切解释器，并把
# MARKET_PY 写回 config/local.env —— 之后 run_slot.sh / launchd / status.sh 全都跟着用 venv。
# （MM_PEP668_PROBE 仅用于特殊布局/本地验证：指向的文件存在即视为受管）
VENV_DIR="$REPO_DIR/.venv"
PEP668=0
if [ -n "${MM_PEP668_PROBE:-}" ] && [ -e "${MM_PEP668_PROBE}" ]; then
  PEP668=1
else
  _pep_mark="$("$PY" -c "import os,sysconfig;print(os.path.join(sysconfig.get_path('stdlib'),'EXTERNALLY-MANAGED'))" 2>/dev/null)"
  [ -n "$_pep_mark" ] && [ -e "$_pep_mark" ] && PEP668=1
fi
if [ "$PEP668" = "1" ]; then
  # 已有 .venv 但基础 Python 换了版本（例如 3.15 装不上依赖、改用 python@3.13）→ 重建，
  # 否则会一直复用那个装不上 wheel 的旧 venv。旧目录改名保留，不直接删。
  _vver=""
  if [ -x "$VENV_DIR/bin/python3" ]; then
    _vver="$("$VENV_DIR/bin/python3" -c 'import sys;print("%d.%d"%sys.version_info[:2])' 2>/dev/null)"
  fi
  if [ -n "$_vver" ] && [ "$_vver" != "$PVER" ]; then
    info "已有 .venv 是 Python $_vver，与当前 $PVER 不一致 → 重建（旧目录留作 .venv.bak.$_vver）"
    mv "$VENV_DIR" "$VENV_DIR.bak.$_vver" 2>/dev/null || rm -rf "$VENV_DIR"
  fi
  if [ -x "$VENV_DIR/bin/python3" ]; then
    info "受管 Python（PEP 668）→ 复用已有 .venv（Python $_vver）"
    PY="$VENV_DIR/bin/python3"
  elif [ "$CHECK_ONLY" = "1" ]; then
    info "受管 Python（PEP 668），需要 .venv —— 直接跑一次 scripts/bootstrap.sh 会自动创建"
  else
    info "受管 Python（PEP 668），在仓库内创建 .venv（不污染系统 Python）"
    if "$PY" -m venv "$VENV_DIR"; then
      PY="$VENV_DIR/bin/python3"
      ok "已建 .venv：$PY"
    else
      bad "建 .venv 失败；手动执行：$PY -m venv .venv"
    fi
  fi
fi

# ---- 3. 依赖 ------------------------------------------------------------
print -r -- "-- 3/7 依赖"
DEPS="akshare pandas numpy requests flask bs4 lxml openpyxl curl_cffi"
MISS=""
for m in ${=DEPS}; do
  if "$PY" -c "import $m" 2>/dev/null; then
    :
  else
    MISS="$MISS $m"
  fi
done
if [ -z "$MISS" ]; then
  ok "基础依赖齐全（akshare/pandas/numpy/requests/flask/bs4/lxml/openpyxl/curl_cffi）"
else
  # --install 模式下先不判死：这条只是"现场缺什么"，装完要复查再下结论。
  # （2026-11-30 修：原实现先 bad 再装，装成功了 FAIL 仍然是 1，最后自检被跳过、退出码 1）
  if [ "$DO_INSTALL" = "1" ]; then
    info "缺依赖:$MISS → 走自动安装"
  else
    bad "缺依赖:$MISS"
  fi
  if [ "$DO_INSTALL" = "1" ]; then
    print -r -- "  → 用清华镜像安装…"
    # 两份清单都要装：MA 那份给调度链（akshare/pandas…），根那份补 flask 等工作台依赖。
    # 2026-11-30 修：原来只装 MA 那份，新机缺 flask，工作台起不来。
    "$PY" -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple \
      -r "$MA_DIR/requirements.txt" && ok "调度链依赖安装完成" || bad "调度链依赖安装失败（看上面报错；No matching distribution 见 docs/INSTALL.md §8）"
    if [ -f "$REPO_DIR/requirements.txt" ]; then
      "$PY" -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple \
        -r "$REPO_DIR/requirements.txt" && ok "工作台依赖安装完成（flask 等）" || bad "工作台依赖安装失败（看上面报错；No matching distribution 见 docs/INSTALL.md §8）"
    else
      info "根 requirements.txt 不存在，跳过工作台依赖"
    fi
    # 复查：真的都能 import 才算过（pip 说成功不等于能 import）
    MISS2=""
    for m in ${=DEPS}; do
      "$PY" -c "import $m" 2>/dev/null || MISS2="$MISS2 $m"
    done
    if [ -z "$MISS2" ]; then
      ok "依赖复查通过（9 项全部可 import）"
    else
      bad "补装后仍缺:$MISS2"
    fi
  else
    info "补装命令（两份都要）："
    print -r -- "    $PY -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r market-advisor/scripts/requirements.txt"
    print -r -- "    $PY -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt"
  fi
fi
# 可选项：缺失只降级，不算失败
for m in dotenv google.genai; do
  "$PY" -c "import $m" 2>/dev/null && info "可选依赖 $m 已装" || info "可选依赖 $m 未装（相关 AI 功能自动跳过，不影响主链路）"
done

# ---- 3.1 akshare 版本守卫 ------------------------------------------------
# akshare 1.20 起移除了本项目在用的 11 个函数（stock_zh_a_hist / stock_zh_a_spot /
# stock_zh_index_spot_sina / tool_trade_date_hist_sina …）。装上 1.20 不会报错，
# 只会所有时段都判「行情未就绪」，报告一张都出不来 —— 2026-11-30 新机就栽在这。
_akver="$("$PY" -c 'import akshare;print(akshare.__version__)' 2>/dev/null || echo "")"
if [ -z "$_akver" ]; then
  :  # 上面已经报过缺依赖，这里不重复刷屏
else
  case "$_akver" in
    1.18.*) ok "akshare $_akver（与代码兼容）" ;;
    *)
      if [ "$DO_INSTALL" = "1" ]; then
        info "akshare $_akver 不兼容（1.20 起删了 11 个本项目在用的函数）→ 自动降到 1.18.x"
        if "$PY" -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple \
             "akshare>=1.18.21,<1.19" >/dev/null 2>&1; then
          ok "已降到 akshare $("$PY" -c 'import akshare;print(akshare.__version__)' 2>/dev/null)"
        else
          bad "akshare 降级失败，手动执行：$PY -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple 'akshare>=1.18.21,<1.19'"
        fi
      else
        bad "akshare $_akver 不兼容（需 1.18.x）：$PY -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple 'akshare>=1.18.21,<1.19'"
      fi
      ;;
  esac
fi

# ---- 4. 目录 ------------------------------------------------------------
print -r -- "-- 4/7 目录"
if [ "$CHECK_ONLY" = "1" ]; then
  for d in reports reports/logs data config; do
    [ -d "$REPO_DIR/$d" ] && ok "$d/ 存在" || info "$d/ 缺失（--check 模式不创建）"
  done
else
  for d in reports reports/logs data config; do
    mkdir -p "$REPO_DIR/$d" && ok "$d/ 就绪"
  done
fi

# ---- 5. 配置 ------------------------------------------------------------
print -r -- "-- 5/7 配置与密钥"
if [ "$CHECK_ONLY" = "1" ]; then
  [ -f "$REPO_DIR/config/local.env" ] && ok "config/local.env 存在" || info "config/local.env 缺失"
  [ -f "$REPO_DIR/config/secrets.env" ] && ok "config/secrets.env 存在" || info "config/secrets.env 缺失"
else
  if [ ! -f "$REPO_DIR/config/local.env" ]; then
    cat > "$REPO_DIR/config/local.env" <<ENVEOF
# market-monitor 本机配置（bootstrap 生成，可手改；不入库）
MARKET_PY=${PY:-/opt/homebrew/anaconda3/bin/python3}
WORKBENCH_PORT=8765
ENVEOF
    ok "已生成 config/local.env"
  else
    ok "config/local.env 已存在（不覆盖）"
  fi
  if [ ! -f "$REPO_DIR/config/secrets.env" ]; then
    cat > "$REPO_DIR/config/secrets.env" <<ENVEOF
# market-monitor 密钥（本机私有；留空 = 该功能自动跳过）
GEMINI_API_KEY=
ENVEOF
    chmod 600 "$REPO_DIR/config/secrets.env"
    info "已生成 config/secrets.env（全部可空；GEMINI 留空则跳过 AI 题材检索）"
  else
    ok "config/secrets.env 已存在（不覆盖）"
  fi
  chmod 600 "$REPO_DIR/config/secrets.env" 2>/dev/null
  # 走到 venv 时把解释器落进配置：run_slot.sh / launchd 的 flask / status.sh 都读 MARKET_PY，
  # 否则建了 .venv 却没人用（表现为「依赖装了还是 ModuleNotFoundError」）。
  if [ "$PY" = "$VENV_DIR/bin/python3" ] && [ -f "$REPO_DIR/config/local.env" ]; then
    grep -q '^MARKET_PY=' "$REPO_DIR/config/local.env" \
      && sed -i '' "s|^MARKET_PY=.*|MARKET_PY=$PY|" "$REPO_DIR/config/local.env" \
      || print -r -- "MARKET_PY=$PY" >> "$REPO_DIR/config/local.env"
    info "config/local.env 的 MARKET_PY 已指向 .venv"
  fi
fi

# ---- 6. 自检 ------------------------------------------------------------
print -r -- "-- 6/7 组件自检"
if [ "$CHECK_ONLY" = "1" ] || [ "$FAIL" = "1" ]; then
  info "--check 或存在阻塞项，跳过分组件自检"
else
  "$MA_DIR/run_slot.sh" --selftest >/tmp/mm_bootstrap_slot.log 2>&1 && ok "run_slot 自检通过" || { bad "run_slot 自检失败：/tmp/mm_bootstrap_slot.log"; }
  "$MA_DIR/run_gate1535.sh" --selftest >/tmp/mm_bootstrap_gate.log 2>&1 && ok "run_gate1535 自检通过" || { bad "run_gate1535 自检失败：/tmp/mm_bootstrap_gate.log"; }
  "$PY" "$MA_DIR/build_mechanical_recap.py" --selftest >/tmp/mm_bootstrap_recap.log 2>&1 && ok "机械复盘自检通过" || { bad "机械复盘自检失败：/tmp/mm_bootstrap_recap.log"; }
  "$PY" -m pytest -q "$REPO_DIR/tests" >/tmp/mm_bootstrap_tests.log 2>&1 && ok "单测通过" || { info "单测未过或有失败（详见 /tmp/mm_bootstrap_tests.log，不影响启动）"; }
fi

# ---- 7. 下一步 ----------------------------------------------------------
print -r -- "-- 7/7 下一步"
if [ "$FAIL" = "1" ]; then
  print -r -- "  有阻塞项，先按上面 [FAIL] 逐条处理（docs/INSTALL.md §7 有常见失败处置）"
  exit 1
fi
print -r -- "  1) 启动工作台:  $PY -u app.py   →  http://127.0.0.1:8765"
print -r -- "  2) 预演定时任务: scripts/install_launchd.sh --dry-run"
print -r -- "  3) 正式安装:     scripts/install_launchd.sh"
print -r -- "  4) 体检:         scripts/status.sh"
exit 0
