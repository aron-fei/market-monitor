# 升级说明 · 2026-11-30 自包含改造

> 从「代码在仓库、密钥在 zshrc、定时任务靠 WorkBuddy 软链、日志在 /tmp」升级为
> **整个项目一个根，换机只搬仓库**。

---

## 1. 这次改了什么

### 1.1 新增（项目从此自带运行所需的一切）

| 新增 | 作用 |
| --- | --- |
| `config/local.env` + `.example` | 本机差异（Python 路径/端口），**取代 `~/.zshrc`** |
| `config/secrets.env` + `.example` | 密钥（仅 Gemini，可空），留空即跳过 |
| ~~`config/broker_config.json`~~ | 已随券商通道删除（2026-11-30 第二轮） |
| `deploy/launchd/schedule.tsv` | **定时任务唯一事实源**（8 任务 + flask） |
| `scripts/install_launchd.sh` | 读 schedule.tsv 生成/安装/卸载 plist，支持 `--dry-run` `--jobs` `--uninstall` |
| `scripts/bootstrap.sh` | 新机第一步：系统/ Python/依赖/目录/配置 七步自检，含 `--install` 自动装依赖 |
| `scripts/status.sh` | 一屏体检：任务、工作台、今日产出、闸门、报错 |
| `docs/INSTALL.md` | 从零安装手册 |
| `docs/DESIGN.md` | 页面/算法/数据源口径（从 README 下沉） |
| `docs/UPGRADE.md` | 本文件 |

### 1.2 改造（消灭写死路径与外部依赖）

| 文件 | 改法 |
| --- | --- |
| `market-advisor/scripts/run_slot.sh`<br/>`run_confirm1500.sh`<br/>`run_gate1535.sh` | `REPO_DIR=${SCRIPT_DIR:h:h}` 由脚本位置推导 + `source config/local.env / secrets.env`。原来写死 `$HOME/Work/market-monitor` |
| `market_scheduler.py` | `MARKET_MONITOR_DIR` 默认改为 `__file__` 上溯三层；`.env` 改为读 `config/secrets.env` |
| `intelligence_crawler.py` | 去掉写死的 `my-chatbot/.env`；无 `GEMINI_API_KEY` 时**退出码 0 跳过**（原来会直接退出） |
| `holdings_review.py` `confirm_gui.py` `trend_research.py` | 同上，默认路径由 `__file__` 推导 |
| `config.py` | `MARKET_ADVISOR_SCRIPT` 从 `~/.workbuddy/...` 改为仓库内 `market-advisor/scripts/market_scheduler.py` |
| `watchdog.sh` `watchdog_cron.sh` | `APP_DIR` = 脚本所在目录；`PY` 读 local.env |
| `scripts/cutover_after_close.sh` | `REPORT_DIR` 由仓库根推导 |
| `build_mechanical_recap.py` | 闸门校验改用 `asof`（原用 `source_review_date`，每天误报）；去掉「AI 版让位」表述，改为「已有则跳过，保护人工修订」 |
| `test_adr0035/0036/0056` | `sys.path` 改为 `__file__` 所在目录 |
| `tests/test_smoke.py` | 断言改为检查 `config/local.env`、`config/secrets.env` 被忽略 |
| `scripts/migrate_export.sh` / `migrate_import.sh` | 重写：bundle = `reports/ + data/ + config/ + outputs`；**不再打包 plist、不再创建 workbuddy 软链、不再改 `~/.zshrc`** |

### 1.3 清理

- 删除 `~/.workbuddy/skills/market-advisor` 软链（9 个 plist 已全部指向仓库，删后三套 selftest 与 90 项测试全绿）
- 仓库内 `.workbuddy/`（365 个文件，WorkBuddy 应用数据残留）→ `.archive/workbuddy_data_20261130/`（gitignored）
- `pushplus_token.txt`（实为说明模板，并非真实 token）→ 已随推送通道一并删除
- PushPlus token 曾从 `~/.zshrc` 搬进 `config/secrets.env`，第二轮随通道删除已清空（`~/.zshrc` 里的旧 export 未改动，已无代码读取）

### 1.4 定时任务的实际变化

`scripts/install_launchd.sh` 生成物与旧 plist 做了**逐字段语义对比**，差异只有三类，共 34 处：

| 字段 | 旧 | 新 |
| --- | --- | --- |
| `ProgramArguments[1]` | `~/.workbuddy/skills/market-advisor/scripts/*.sh` | `<仓库>/market-advisor/scripts/*.sh` |
| `WorkingDirectory` | `~/.workbuddy/skills/market-advisor/scripts` | `<仓库>/market-advisor/scripts` |
| `StandardOut/ErrPath` | `/tmp/market-advisor-*.log` | `<仓库>/reports/logs/*.log` |

`Weekday 1-5`、`Hour`、`Minute`、`RunAtLoad`、`KeepAlive`、`ProcessType=Background` **全部保持原样**。

### 1.5 删除两条从未接通的通道（同日第二轮）

判断依据很直接：这两条链在实际运行里**从未产生过效果**，留着只会让人误以为"通知到了"、"单子下了"。

| 删除项 | 证据 | 处理 |
| --- | --- | --- |
| 微信推送 `send_wechat_pushplus` / `get_pushplus_token`（47 行）+ 3 处调用点 | 从未收到过推送；`WECHAT_PUSH_ENABLED` 长期为关，token 也在 shell 里 | 整段删除；`_WECHAT_THREADS` 线程池与收尾 join 一并移除 |
| 推送配置 | — | `local.env` 去掉 `WECHAT_PUSH_ENABLED`；`secrets.env` 去掉 `PUSHPLUS_TOKEN`；删 `pushplus_token.txt.example` |
| 券商下单 `broker_easytrader.py` + `config/broker_config.json` + `dispatch_orders()` 的执行分支 | Mac 上 `import easytrader` 永远失败，只打印「执行器不可用」，从未下过单 | 删文件、删分支；`dispatch_orders` 现在只写 `order_plan_<时段>.json` |

**保留**：`pending_buy_confirm` / `pending_sell_confirm` 确认单、`backtest_database.json` 50 万模拟盘、`recap_confirm.py` 盈亏核算 —— 这是选股建议的记账与准确率验证，不是下单通道。

### 1.6 顺手修掉一个真实故障（同一轮测试暴露）

`data/zt_strength_history.jsonl` 第 9 行出现**半截多字节字符**（写入被中断留下的残片）。严格 UTF-8 读法会整份失败，后果是**板块强度名次全部为空**，3 项单测直接报 `UnicodeDecodeError`。

| 修法 | 位置 |
| --- | --- |
| 读：`errors="replace"` + 含替换字符的行整行丢弃 | `zt_board_stat._read_hist` |
| 写：`flock` 串行化 + 临时文件 `os.replace` 原子替换 | `zt_board_stat._append_hist` |
| 数据：丢弃坏行，原件备份到 `.archive/zt_strength_history.jsonl.bad_20261130` | 一次性修复 |

---

## 2. 在另一台机器上同步这次改造

```bash
git pull                     # 拿代码
scripts/bootstrap.sh         # 建 config/、探测 Python、自检
vi config/secrets.env        # 填 token（可留空）
scripts/install_launchd.sh --dry-run    # 看生成物
scripts/install_launchd.sh              # 真装，旧 plist 自动备份
scripts/status.sh
```

> 老机器升级时，`~/.workbuddy/skills/market-advisor` 软链留着也无害，但 plist 不再依赖它；
> 确认新 plist 装好后可安全删除。

---

## 3. 回滚

```bash
# ① 恢复 plist（安装时自动备份）
ls .archive/plists_backup_*/            # 找到最近一次
cp .archive/plists_backup_<时间戳>/com.market*.plist ~/Library/LaunchAgents/
launchctl bootout gui/$(id -u)/com.marketadvisor.slot0925   # 逐个 bootout
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.marketadvisor.slot0925.plist

# ② 恢复代码
git revert <本次提交>

# ③ 恢复 workbuddy 软链（仅旧 plist 需要）
mkdir -p ~/.workbuddy/skills
ln -sfn ~/Work/market-monitor/market-advisor ~/.workbuddy/skills/market-advisor
```

---

## 4. 已知遗留

| 项 | 状态 | 说明 |
| --- | --- | --- |
| `~/Work/reports` 软链 | 保留 | 指向 `<仓库>/reports`，老脚本/老链接兼容用，可删 |
| `~/Work/ObsidianVault/05-决策记录ADR/` | 未迁入 | 决策文档仍在 Obsidian，未纳入仓库（体量大、含私人笔记） |
| ~~`broker_easytrader.py`~~ | 已删除 | 该通道从未真正接通，2026-11-30 整条移除 |
| `dist/` `reports_shots/` | gitignored | 历史打包与截图，不影响运行 |
