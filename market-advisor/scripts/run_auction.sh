#!/bin/zsh
# -*- mode: shell-script; coding: utf-8 -*-
#
# 09:14 集合竞价盯盘 · launchd 入口
# ---------------------------------------------------------------------------
# 为什么 9:14 起：一字板次日能不能续，看的就是 9:15-9:25 那十分钟 ——
# 9:15-9:20 可撤单（假单多），9:20-9:25 不可撤（真意图），9:25 撮合成交。
# auction_watch.py --watch 会自己 sleep 到 9:15、每 30 秒抓一次、9:25:30 落盘。
#
# 盯盘清单在 config/auction_watch.json，换票只改那个文件。
# 产出：reports/auction_YYYY-MM-DD.md + data/auction_watch_YYYY-MM-DD.json
# ---------------------------------------------------------------------------

set -u

SCRIPT_DIR="${SCRIPT_DIR:-${0:A:h}}"
REPO_DIR="${REPO_DIR:-${SCRIPT_DIR:h:h}}"
for _envf in "$REPO_DIR/config/local.env" "$REPO_DIR/config/secrets.env"; do
  [ -f "$_envf" ] && source "$_envf"
done

# 东财接口走代理会间歇 502，竞价期间一次失败就错过窗口，所以强制直连
unset HTTP_PROXY HTTPS_PROXY http_proxy https_proxy ALL_PROXY all_proxy

PY="${MARKET_PY:-$REPO_DIR/.venv/bin/python3}"
[ -x "$PY" ] || { print -r -- "[FATAL] python 不存在：$PY"; exit 2; }

cd "$REPO_DIR" || exit 2
"$PY" auction_watch.py --watch
