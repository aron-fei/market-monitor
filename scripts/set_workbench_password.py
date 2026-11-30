#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""设置工作台登录口令（写进 config/secrets.env，不入库）。

用法：
    python3 scripts/set_workbench_password.py                 # 交互式输入，不回显
    python3 scripts/set_workbench_password.py --user felix    # 顺便改用户名
    python3 scripts/set_workbench_password.py --check         # 只看当前是否已配置

为什么不用明文：secrets.env 会被备份、会被 cat、会出现在截图里。
这里只写 pbkdf2 哈希；口令本身不落盘、不进 shell history（交互输入）。
"""
import argparse
import getpass
import os
import re
import stat
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SECRETS = REPO / "config" / "secrets.env"
sys.path.insert(0, str(REPO))

import workbench_auth as wauth  # noqa: E402


def _read(path):
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _upsert(text, key, value):
    """覆盖同名行，没就追加。保留文件里其它行和注释。"""
    pat = re.compile(r"^\s*" + re.escape(key) + r"\s*=.*$", re.M)
    line = "%s=%s" % (key, value)
    if pat.search(text):
        return pat.sub(line, text, count=1)
    return (text.rstrip("\n") + "\n" if text.strip() else "") + line + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", default=None, help="登录用户名（默认 admin）")
    ap.add_argument("--check", action="store_true", help="只检查当前配置")
    args = ap.parse_args()

    text = _read(SECRETS)
    cur = re.search(r"^\s*WORKBENCH_PASSWORD_HASH\s*=\s*(\S+)", text, re.M)
    cur_user = re.search(r"^\s*WORKBENCH_USER\s*=\s*(\S+)", text, re.M)

    if args.check:
        print("配置文件：%s（%s）" % (SECRETS, "已存在" if SECRETS.exists() else "不存在"))
        print("用户名  ：%s" % (cur_user.group(1) if cur_user else "admin（默认）"))
        print("口令    ：%s" % ("已配置哈希 ✓" if cur else "未配置 —— 外部访问仍需 ?k= 访问密钥"))
        return 0

    user = (args.user or (cur_user.group(1) if cur_user else "admin")).strip() or "admin"
    pwd = getpass.getpass("新口令（输入不回显）：")
    if len(pwd) < 10:
        print("[拒绝] 口令太短，至少 10 位。", file=sys.stderr)
        return 2
    if pwd != getpass.getpass("再输一次："):
        print("[拒绝] 两次不一致。", file=sys.stderr)
        return 2

    encoded = wauth.hash_password(pwd)
    text = _upsert(text, "WORKBENCH_USER", user)
    text = _upsert(text, "WORKBENCH_PASSWORD_HASH", encoded)
    SECRETS.parent.mkdir(parents=True, exist_ok=True)
    SECRETS.write_text(text, encoding="utf-8")
    os.chmod(SECRETS, stat.S_IRUSR | stat.S_IWUSR)   # 600

    print("已写入 %s（权限 600）" % SECRETS)
    print("用户名：%s" % user)
    print()
    print("生效方式：重启工作台（换口令会让所有旧会话立即失效）")
    print("  launchctl kickstart -k gui/$(id -u)/com.marketmonitor.flask")
    return 0


if __name__ == "__main__":
    sys.exit(main())
