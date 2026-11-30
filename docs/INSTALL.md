# 从零安装（macOS）

> 目标：一台干净的 Mac，从 `git clone` 到 9 个定时任务全部在线、工作台能打开。
> 全程只需要终端，不需要 Homebrew、不需要 Anaconda（可选）、不需要任何桌面应用。

预计耗时：网络正常 15 分钟；首次装 akshare 依赖 5~10 分钟。

---

## 1. 你需要什么 / 不需要什么

| 需要 | 版本 | 说明 |
| --- | --- | --- |
| macOS | 12+（Monterey 及以上） | 定时任务依赖 launchd |
| Python | 3.9 ~ 3.13 | 推荐 3.11 / 3.12；本机实测 3.13.5 |
| 磁盘 | ≥ 2 GB | 依赖约 800 MB，报表与缓存会持续增长 |
| 网络 | 能访问腾讯/东财行情接口 | 国内直连，**不要挂代理** |

| 不需要 | 原因 |
| --- | --- |
| Homebrew | 可选，只是装 Python 的一种方式 |
| Anaconda | 可选，用系统 Python + venv 也行 |
| Docker / 数据库 / Node | 项目完全不用 |
| WorkBuddy 或任何桌面应用 | 定时任务由 launchd 直接调仓库内脚本 |
| 云服务器 | 全部本地跑 |

---

## 2. 拿到代码

```bash
mkdir -p ~/Work && cd ~/Work
git clone git@github.com:aron-fei/market-monitor.git market-monitor
cd market-monitor
```

克隆后应该看到这些（缺任何一个说明仓库不完整）：

```bash
ls app.py market-advisor/scripts/run_slot.sh deploy/launchd/schedule.tsv scripts/bootstrap.sh
```

### 2.1 如果 git 报 SSL 错误

国内访问 GitHub 常见三种失败，按顺序试：

| 报错 | 处置 |
| --- | --- |
| `LibreSSL SSL_connect: SSL_ERROR_SYSCALL in connection to github.com:443` | ① 换 SSH 走 443 端口（下面）；② 关掉代理再试；③ 用 `https://ghproxy.net/https://github.com/...` 镜像 |
| `Connection closed by ... port 22` | SSH 22 被封 → 改走 `ssh.github.com:443`（下面） |
| `Permission denied (publickey)` | 没配 SSH key → 用 HTTPS + Personal Access Token，或 `ssh-keygen` 后把公钥加到 GitHub |

**SSH 走 443（推荐，一次配好永久生效）**：

```bash
# 测试
ssh -T -p 443 git@ssh.github.com

# 让本仓库默认走 443（只影响这个仓库）
git config core.sshCommand "ssh -p 443 -o HostName=ssh.github.com"
git remote set-url origin git@github.com:aron-fei/market-monitor.git
git push origin master
```

**如果域名压根解析不出来**（公司 DNS / Clash fake-IP 常见）：

```bash
# 症状：ssh: Could not resolve hostname ssh.github.com
#       dscacheutil -q host -a name github.com  → 127.0.0.1
dig +short @223.5.5.5 ssh.github.com          # 用公共 DNS 查真实 IP，如 20.205.243.160
```

拿到 IP 后临时绕过（不改仓库配置，一次有效）：

```bash
git -c core.sshCommand="ssh -i ~/.ssh/id_ed25519_aronfei -o HostName=<上面查到的IP> \
  -o HostKeyAlias=ssh.github.com -o Port=443 -F /dev/null" push origin master
```

> 这是 IP 直连，GitHub 换 IP 就失效；长期方案是修好本机 DNS 或让代理放行 `ssh.github.com`。

> 注意：本仓库是**私有**的。别人要克隆，需要你先在 GitHub 仓库 Settings → Collaborators 里加他，或用 Deploy Key。

---

## 3. 装 Python（三选一）

先看有没有现成的：

```bash
which -a python3
python3 -V          # 需要 3.9 ~ 3.13
```

已经 ≥3.9 就可以跳到第 4 节。否则选一种：

### 方案 A · Miniconda（最省事，不用 Homebrew）

```bash
cd ~/Downloads
curl -O https://mirrors.tuna.tsinghua.edu.cn/anaconda/miniconda/Miniconda3-latest-MacOSX-arm64.sh
bash Miniconda3-latest-MacOSX-arm64.sh -b -p ~/miniconda3
~/miniconda3/bin/python3 -V
```

> Intel 机器把 `MacOSX-arm64` 换成 `MacOSX-x86_64`。

### 方案 B · Anaconda（体积大但自带科学计算栈）

```bash
curl -O https://mirrors.tuna.tsinghua.edu.cn/anaconda/archive/Anaconda3-2024.10-1-MacOSX-arm64.sh
bash Anaconda3-2024.10-1-MacOSX-arm64.sh -b -p ~/anaconda3
```

### 方案 C · Homebrew

```bash
/bin/bash -c "$(curl -fsSL https://gitee.com/cunkai/HomebrewCN/raw/master/Homebrew.sh)"
brew install python@3.12
```

> **Homebrew 的 python 会拒绝 pip 直装**（PEP 668）：
>
> ```
> error: externally-managed-environment
> ✗ × This environment is externally managed
> ```
>
> 这不是权限问题，也不是你没装对。`scripts/bootstrap.sh` 检测到 `EXTERNALLY-MANAGED` 标记后，
> 会自动在仓库内建 `.venv/`、用 venv 的解释器装依赖，并把 `MARKET_PY` 写回 `config/local.env`。
> 你不用手动加 `--break-system-packages`，也不需要改 Homebrew 配置。

### 选完把路径告诉项目

```bash
# 编辑 config/local.env（没有就从模板复制）
cp config/local.env.example config/local.env
# 把 MARKET_PY 改成你的解释器绝对路径，例如：
# MARKET_PY=/Users/你的用户名/miniconda3/bin/python3
```

`scripts/bootstrap.sh` 也会自动探测 anaconda/miniconda/brew 三种路径；走到 venv 方案时会把
`MARKET_PY` 自动改成 `<仓库>/.venv/bin/python3`（launchd、`run_slot.sh`、`status.sh` 都读这一项）。

---

## 4. 装依赖

```bash
scripts/bootstrap.sh            # 先体检，看缺什么
```

输出里若出现 `[FAIL] 缺依赖: akshare pandas ...`，两种装法：

```bash
# 方式一（推荐）：脚本代装，用清华镜像
scripts/bootstrap.sh --install

# 方式二：手动
PY=$(grep '^MARKET_PY=' config/local.env | cut -d= -f2)
$PY -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple \
    -r market-advisor/scripts/requirements.txt
$PY -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt
```

**可选的 AI 增强**（不装照样跑，相关功能自动跳过）：

```bash
$PY -m pip install python-dotenv google-genai
```

### 4.1 已经被 PEP 668 拒过一次？手动走 venv

如果上面手动命令报 `externally-managed-environment`，等价于 bootstrap 自动做的事：

```bash
cd ~/Work/market-monitor
/opt/homebrew/bin/python3 -m venv .venv                          # 一次性
.venv/bin/python3 -m pip install -U pip
.venv/bin/python3 -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple \
    -r market-advisor/scripts/requirements.txt
.venv/bin/python3 -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt

# 让全项目都用 venv（这一行别漏，否则脚本还去找系统 python）
sed -i '' "s|^MARKET_PY=.*|MARKET_PY=$PWD/.venv/bin/python3|" config/local.env
```

验证：`scripts/status.sh` 顶部会显示实际使用的解释器；`grep MARKET_PY config/local.env` 应指向 `.venv`。

---

## 5. 初始化配置

`scripts/bootstrap.sh` 已自动完成：

- 建目录 `reports/` `reports/logs/` `data/` `config/`
- 生成 `config/local.env`（Python 路径、端口）
- 生成 `config/secrets.env`（密钥，chmod 600）

唯一可填的密钥是 Gemini，**可以留空**：

```bash
vi config/secrets.env
# GEMINI_API_KEY=你的key        ← 留空 = 跳过 AI 题材检索，其余照常
```

确认被 git 忽略（必须输出 `忽略`）：

```bash
git check-ignore -v config/secrets.env
```

---

## 6. 装定时任务

```bash
# ① 先预演：只生成到 deploy/launchd/out/，系统零改动
scripts/install_launchd.sh --dry-run
plutil -p deploy/launchd/out/com.marketadvisor.slot0925.plist   # 看看生成对不对

# ② 确认无误再真装（旧 plist 自动备份到 .archive/plists_backup_<时间戳>/）
scripts/install_launchd.sh

# ③ 只想装一个
scripts/install_launchd.sh --jobs flask
```

验证 11 个任务在线：

```bash
launchctl list | grep -E "marketadvisor|marketmonitor"   # 应该有 9 行
scripts/status.sh
```

**卸载**（换机 / 排障时）：

```bash
scripts/install_launchd.sh --uninstall
```

---

## 7. 首次验证

```bash
# 工作台（首次启动约 20~30 秒，要预热行情）
scripts/status.sh
curl -s http://127.0.0.1:8765/api/dashboard | head -c 200

# 三套零副作用自检
market-advisor/scripts/run_slot.sh --selftest
market-advisor/scripts/run_gate1535.sh --selftest
$PY market-advisor/scripts/build_mechanical_recap.py --selftest

# 90 项回归
$PY -m pytest -q tests
```

全部通过 = 装好了。`scripts/status.sh` 里允许出现的两条提示：

- `[!] 缺 recap_<今天>.md` —— 15:30 才生成，开盘前看是正常的
- `[!] 缺 pro_report_*` —— 首个时段（09:25）没到，正常

**想在装完当天就确认整条链路能出东西**（空账本首跑，不等到下一个交易时段）：

```bash
market-advisor/scripts/run_slot.sh 14:40 --force   # --force 绕过时段窗口，真跑一次
ls -lt reports | head                              # 应看到 pro_report_*.html / order_plan_1440.json
```

首次跑会自动把 `reports/backtest_database.json` 初始化成 50 万起始资金。干净 clone 实测：报告正常产出、账本初始化、日志零报错。

---

## 8. 常见失败处置

| 现象 | 原因 | 处置 |
| --- | --- | --- |
| `bootstrap.sh` 报 `[FAIL] 找不到 python3` | 没装或路径没写进 local.env | 第 3 节装 Python，把 `MARKET_PY` 填进 `config/local.env` |
| `error: externally-managed-environment` | Homebrew python 的 PEP 668 限制（不是权限问题） | 直接跑 `scripts/bootstrap.sh`，会自动建 `.venv` 并改 `MARKET_PY`；手写见 §4.1 |
| `No matching distribution found for numpy==2.1.3`（并列出 1.x 一串版本） | 你用的是系统自带的 `/usr/bin/python3`（3.9），版本太老，新版 numpy/pandas 不支持 | 别用系统 python 手装。直接 `scripts/bootstrap.sh --install`，它用 3.11+ 的解释器建 `.venv` 装依赖。已经手装过的一律忽略，运行环境是 `.venv` |
| `pandas 2.2.3` 之类编译到一半失败 / 提示 `Requires-Python >=3.10` | 同上，解释器太老 | 同上 |
| Homebrew Python 3.14+ 上依赖装不上（提示要源码编译、缺 wheel） | 太新的 Python 还没有对应预编译包 | `brew install python@3.13` 后：`BOOTSTRAP_PY=/opt/homebrew/bin/python3.13 scripts/bootstrap.sh --install`（脚本会把旧 `.venv` 改名 `.venv.bak.*` 并重建） |
| 所有时段都**出不来报告**，`reports/slot_runner.log` 写「行情未就绪（连续 3 次探测沪深成交额均为 0）」 | akshare 装成了 1.20+，它删掉了本项目在用的 11 个函数（`stock_zh_a_hist` / `stock_zh_index_spot_sina` / `tool_trade_date_hist_sina` …），探针取不到数据就静默判「未就绪」 | `scripts/bootstrap.sh --install`（会自动降级到 1.18.x），或手动 `$PY -m pip install 'akshare>=1.18.21,<1.19'` |
| 17:35 `market_review_*.md` 里主力资金 / 板块 / 龙虎榜整段写「数据缺失」，日志有 `[WARN] 未安装 curl_cffi` | 东财 WAF 按 TLS 指纹拦截 python-requests；本项目靠 curl_cffi 伪装 Chrome 指纹才能取数 | `$PY -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple 'curl_cffi>=0.11'`（Python 3.15 有 cp315 wheel，无需编译） |
| `ModuleNotFoundError: akshare` | 依赖装在别的解释器里 | 用 `$PY -m pip` 装，`$PY` 必须是 `config/local.env` 里那个（走 venv 时是 `<仓库>/.venv/bin/python3`） |
| 工作台白屏 / 接口 500 | 见 `reports/logs/flask.err.log` | 常见是缺数据文件，首次跑会自动生成 |
| `launchctl bootstrap` 返回 `Input/output error 5` | bootout 后标签未释放 | 等 1~2 秒重试；`install_launchd.sh` 已内置 3 次重试 |
| 任务装着但到点不跑 | 机器睡眠 / 任务被 unload | `scripts/status.sh` 看 `上次退出码`；`sudo pmset -g` 确认没强制睡眠 |
| 涨跌停家数全是 0 | 竞价快照写了伪冰点 | `market-advisor/scripts/run_gate1535.sh` 重建；详见 SKILL.md Pitfalls |
| 报告出了但零派单 | 闸门仓位为 0 或候选池空 | 打开 `/api/dispatch_diag`，它直接告诉你卡在哪一步 |
| 弹窗不出现 | 机器睡眠 / 未登录 / 任务由终端手动跑 | 报告与闸门照常生成；要提醒就保持登录并让 launchd 触发 |
| `SSL_ERROR_SYSCALL` 拉不动行情 | 挂着代理 | 项目启动时会自清代理变量；确认系统代理已关 |
| 中文乱码 / UnicodeEncodeError | locale 是 C | 脚本已强制 `PYTHONUTF8=1`；手动跑时 `export LANG=en_US.UTF-8` |

---

## 9. 多机 / 多人部署

**没有"主从"或"绑定机器"这回事。** 每台机器 clone 一份，就是一份完全独立、可自我运转的实例；
谁的机器跑，产物就只落在谁的磁盘上。别人 clone 你的仓库去跑，不会碰到你的报表、账本、端口。

### 9.1 什么共享，什么不共享

| 内容 | 位置 | 是否进 git | 说明 |
| --- | --- | --- | --- |
| 代码、配置模板、调度定义、文档 | 仓库根 / `config/*.example` / `deploy/launchd/schedule.tsv` | ✅ 是 | 唯一的共享物，靠 git 同步 |
| 报表、账本、确认单、日志 | `reports/` | ❌ 否 | 每台机器各自的成绩单，从 50 万开始，互不相干 |
| 运行时缓存与状态 | `data/`（除少量静态字典） | ❌ 否 | 2026-11-30 起 `data/resonance_*.json*` 也已移出版本控制——它们以前被跟踪，谁跑完 push 就会覆盖别人的历史 |
| 本机配置（解释器路径、端口、密钥） | `config/local.env`、`config/secrets.env` | ❌ 否 | 每台机器一份，chmod 600 |
| Python 环境 | `<仓库>/.venv/` | ❌ 否 | 每台机器自己建，互不影响 |

所以：**N 台机器 = N 份独立数据 + 1 份共享代码**，天然不打架。唯一需要人工约定的是——同一台机器的同一时段别开两个调度器（比如 launchd 和手动脚本同时跑），那会自己跟自己抢。

### 9.2 新机器上跑起来（三步，不涉及任何别的机器）

```bash
git clone git@github.com:aron-fei/market-monitor.git
cd market-monitor
scripts/bootstrap.sh --install      # 建 venv、装依赖、生成 config/local.env、自检
scripts/install_launchd.sh          # 装 11 个定时任务 + 启动工作台
zsh scripts/status.sh               # 一屏体检
```

新克隆的仓库没有 `reports/`、没有 `data/` 的运行时文件——`config.py` 会自动建目录，
账本为空时按 50 万初始化，无需任何手工准备。

想开第二个实例做实验（同一台机器）：`WORKBENCH_PORT=8766` 或写进那个副本的 `config/local.env`，
端口错开即可，两边数据也各在各的目录里。

### 9.3 换机（把一份已有成绩单搬到新机）

同一时间只让一处跑调度链，否则会得到两份都自称权威的账本，事后无法合并。

```bash
# ① 老机：先停调度链（否则导出的是跑到一半的状态）
scripts/install_launchd.sh --uninstall

# ② 老机：导出运行状态（reports/ + data/ + config/ 打成一个 tar.gz）
scripts/migrate_export.sh                       # 默认落到 ~/Desktop
#    然后把 tar.gz 传到新机（AirDrop / scp 都行）

# ③ 新机：导入（合并式，不删已有文件）
scripts/migrate_import.sh ~/Downloads/market-monitor-migration_20261130.tar.gz

# ④ 新机：装调度链
scripts/install_launchd.sh
```

从零开始、不需要老账单时跳过 ②③，直接在新机 `bootstrap.sh --install` + `install_launchd.sh`。

只想在某台机器看盘、不参与调度：`scripts/install_launchd.sh --jobs flask`（只装工作台）。
