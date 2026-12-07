# market-monitor · A 股龙头战法自动决策系统

一台 Mac、零外部应用、零云服务，每天 9 个时点自动跑完「抓行情 → 算强度 → 出决策 → 落报告 → 写次日闸门」。

**自包含**：代码、定时任务定义、脚本、报表、配置全部在仓库内。除了 Python，不依赖任何桌面应用（不需要 WorkBuddy）。

**每台机器一份独立实例**：clone 下来就是你自己的一套 —— 代码共享，数据（报表 / 账本 / 配置 / venv）永远不进 git。
你怎么跑都不会影响别人，别人怎么跑也影响不到你。详见 [docs/INSTALL.md §9](docs/INSTALL.md)。

| 想做的事 | 看这里 |
| --- | --- |
| 在自己机器上跑起来 | [docs/INSTALL.md](docs/INSTALL.md)（三步） |
| 部署到公网给人看 | [docs/DEPLOY_PUBLIC.md](docs/DEPLOY_PUBLIC.md)（登录 / 只读两种形态） |
| 参与贡献 / 提 PR | [CONTRIBUTING.md](CONTRIBUTING.md) |
| 设计取舍与铁律 | [ARCHITECTURE.md](ARCHITECTURE.md) · [docs/DESIGN.md](docs/DESIGN.md) |
| 安全边界 | [SECURITY.md](SECURITY.md) |

---

## 1. 它是什么 / 不是什么

| 是 | 不是 |
| --- | --- |
| 本地 Flask 工作台（`:8765`），8 组视图看全天盘面 | 不是实盘交易系统，**不下任何真实委托** |
| 6 个时段自动报告 + 15:00 确认兜底 + 15:35 闸门 + 15:30 复盘 | 不是云服务，不需要服务器、数据库、Docker |
| 50 万模拟盘记账，严格 T+1 口径 | 不接券商、不下单（只会产出 `order_plan_*.json` 与确认单，成交由人手工记） |
| 涨跌停/连板/炸板全部用 akshare 股池**实数**口径 | 不用估算值、不编造传闻、缺失就标 `--` |

---

## 2. 架构总览

```mermaid
flowchart TB
    subgraph SRC["① 数据源 · 外部只读"]
        direction LR
        S1["腾讯行情<br/>qt.gtimg.cn<br/>全A / 指数 / 五档"]
        S2["东财 akshare<br/>涨停池 / 概念板块 / 日K"]
        S3["快讯 + 第三方快照<br/>财经快讯 / GJD 基准"]
    end

    subgraph ING["② 采集层 · 只负责取数和降级"]
        direction LR
        I1["data_fetcher.py<br/>行情/宽度/涨速"]
        I2["theme_board.py<br/>题材反向索引"]
        I3["news_catalyst.py<br/>真实催化"]
        I4["gjd_etf.py<br/>长钱流向"]
    end

    subgraph ENG["③ 计算与决策 · 项目大脑"]
        direction LR
        E1["zt_board_stat.py<br/>板块强度/连板梯队/晋级率"]
        E2["sprite.py<br/>首板雷达 L0/L1/L2"]
        E3["market_scheduler.py<br/>时段决策与派单"]
        E4["review_deep + review_gate<br/>复盘 → 次日闸门"]
    end

    subgraph PROD["④ 产出 · 全部落在仓库内"]
        direction LR
        P1["reports/pro_report_*.html<br/>时段报告"]
        P2["reports/trade_gate.json<br/>次日闸门"]
        P3["reports/backtest_database.json<br/>50万模拟盘"]
        P4["reports/recap_*.md<br/>盘后复盘"]
        P5["Mac 弹窗<br/>只读闪卡"]
    end

    subgraph VIEW["⑤ 呈现层"]
        V1["app.py · Flask :8765"]
        V2["templates/workbench.html"]
    end

    SRC --> ING --> ENG --> PROD
    PROD --> VIEW
    ENG --> VIEW
    P2 -. "反向约束次日全部派单<br/>仓位上限 / 只数 / 禁做风格" .-> ENG
```

**这张图的核心是那根虚线**：今天 15:35 生成的闸门，会硬性约束明天的所有派单。它不是装饰，是整个系统「不追高、不逆势」的执行机制——闸门说最多 3 只、总仓 40%，代码就只派 3 只、40%。

### 一个交易日的完整时序

```mermaid
sequenceDiagram
    autonumber
    participant L as launchd
    participant S as run_slot.sh
    participant G as 次日闸门<br/>trade_gate.json
    participant M as market_scheduler.py
    participant R as reports/
    participant W as 工作台 :8765

    L->>S: 09:25 早盘
    S->>G: 读当日闸门（仓位/只数/禁做风格）
    S->>M: 跑 09:25 时段
    M->>M: 全A帧 + 涨停池 + 题材强度 + 首板雷达
    M->>R: pro_report_*.html + order_plan
    M-->>W: 弹窗提醒

    Note over L,M: 10:40 是唯一卖出决策点（SELL_STAGES）
    L->>S: 10:40 / 11:40 / 13:40 / 14:40
    S->>M: 依次跑四个时段（买侧只在前三段）
    M->>R: 各自报告与派单

    L->>S: 15:00 兜底确认
    S->>M: confirm（幂等，重复触发零副作用）
    M->>R: 确认单写进 50 万模拟盘

    L->>S: 15:30 盘后复盘
    S->>M: 完整复盘报告
    S->>R: recap_YYYY-MM-DD.md（机械拼装，零 AI）

    L->>S: 15:35 闸门生成
    S->>W: 取收盘快照（zt/dt/ratio/zb）
    S->>R: 写 trade_gate.json（约束下一交易日）
    Note over S,R: 若与工作台快照对不上 → --force 重建，仍不符则报警
```

---

## 3. 目录结构：一个根，一眼能定位

```
market-monitor/
├── app.py                    工作台入口（Flask，8765）           ← 有问题先看这里
├── config.py                 全部阈值与映射（唯一配置常量处）
├── *.py                      39 个领域模块（见下表，平铺在根，按职责命名）
│
├── market-advisor/           自动决策链（独立子系统）
│   ├── SKILL.md              决策链自身的规则书 / 口径铁律
│   └── scripts/
│       ├── market_scheduler.py   调度主程序（时段/选股/派单/落报告）
│       ├── run_slot.sh           时段包装器（launchd 调它）
│       ├── run_confirm1500.sh    15:00 兜底确认
│       ├── run_gate1535.sh       15:35 闸门（含与工作台对表）
│       ├── build_mechanical_recap.py  盘后复盘（零 AI）
│       ├── review_gate.py        闸门生成器
│       └── test_adr*.py          ADR 决策的回归锁（各 15~39 项断言）
│
├── deploy/launchd/
│   └── schedule.tsv          ★ 定时任务唯一事实源（改时间只改这里）
│
├── scripts/                  运维脚本（人手动跑的）
│   ├── bootstrap.sh          新机第一步：环境自检 + 建目录 + 生成 config
│   ├── install_launchd.sh    按 schedule.tsv 生成并安装 9 个定时任务
│   ├── status.sh             一屏体检（任务/工作台/产出/闸门/报错）
│   ├── migrate_export.sh     跨机导出（reports + data + config）
│   ├── migrate_import.sh     跨机导入
│   ├── rotate_logs.sh        日志切割（DRY_RUN 默认）
│   └── prune_caches.py       缓存淘汰（DRY_RUN 默认）
│
├── config/                   ★ 本机配置与密钥（*.env 不入库）
│   ├── local.env             本机 Python 路径 / 端口
│   ├── secrets.env           GEMINI_API_KEY（唯一可选项，留空即跳过）
│   └── *.example             模板（入库）
│
├── reports/                  全部产出（gitignored，每个时点都往这写）
│   ├── pro_report_*.html     时段报告
│   ├── trade_gate.json       次日闸门
│   ├── trade_gate_applied.json  次日早盘写回「今日生效版」
│   ├── backtest_database.json   50 万模拟盘
│   ├── recap_*.md            盘后复盘
│   ├── slot_status.json      各时段运行状态
│   └── logs/                 launchd 的 stdout/stderr
│
├── data/                     行情缓存与状态（gitignored，可重建）
├── tests/                    90 项回归（pytest）
├── templates/ static/        前端
├── docs/                     INSTALL / UPGRADE / 口径与页面说明 / 历史体检
└── .archive/                 历史备份（gitignored）
```

**三个「先看这里」**：目录乱不乱不重要，出问题能不能 30 秒定位才重要。

| 症状 | 第一个该看的文件 |
| --- | --- |
| 工作台白屏 / 接口 500 | `reports/logs/flask.err.log` → `app.py` |
| 某时段没出报告 | `reports/slot_status.json` → `reports/logs/slot0925.err.log` |
| 报告有但零派单 | `/api/dispatch_diag` → `reports/order_plan_*.json` |
| 今天全天空仓没派单 | `reports/trade_gate.json` 的 `position_cap_pct` |
| 涨跌停数字不对 | `zt_board_stat.py`（必须 akshare 实数口径） |

---

## 4. 九个时点

定义在 `deploy/launchd/schedule.tsv`，周一至周五：

| 时间 | 任务 | 干什么 | 产物 |
| --- | --- | --- | --- |
| 09:25 | slot0925 | 早盘：竞价 + 首板雷达 + 主线判断 | `pro_report_*_0925.html` |
| 10:40 | slot1040 | **唯一卖出决策点**（`SELL_STAGES`） | 卖单派发 |
| 11:40 | slot1140 | 午盘复盘与仓位梳理 | `pro_report_*_1140.html` |
| 13:40 | slot1340 | 午后强势票布局（唯一买入窗口） | 买单派发 |
| 14:40 | slot1440 | 尾盘：定次日重点，派生 15:00 兜底进程 | `pro_report_*_1440.html` |
| 15:00 | confirm1500 | 兜底写库（幂等） | 确认单进模拟盘 |
| 15:30 | slot1530 | 盘后复盘（机械拼装，零 AI） | `recap_YYYY-MM-DD.md` |
| 15:35 | gate1535 | 生成次日闸门 + 与收盘快照对表 | `trade_gate.json` |
| 常驻 | flask | 工作台 | `:8765` |

---

## 5. 安装（新 Mac 从零开始）

完整手册见 **[docs/INSTALL.md](docs/INSTALL.md)**（含三种 Python 装法、清华镜像、七类常见失败）。最短路径：

```bash
# 1. 拿代码
git clone git@github.com:aron-fei/market-monitor.git ~/Work/market-monitor
cd ~/Work/market-monitor

# 2. 环境自检（探测 Python、检查依赖、建目录、生成 config/）
scripts/bootstrap.sh

# 3. 依赖缺失时（会自动用清华镜像）
scripts/bootstrap.sh --install

# 4. 预演定时任务（不碰系统，产物在 deploy/launchd/out/）
scripts/install_launchd.sh --dry-run

# 5. 正式安装 11 个任务 + 启动工作台
scripts/install_launchd.sh

# 6. 体检
scripts/status.sh
```

**只需要**：macOS + Python 3.9~3.13 + `requirements.txt` 里的包。
**不需要**：Homebrew（可选）、Anaconda（可选）、Docker、数据库、Node、WorkBuddy、任何桌面应用。

---

## 6. 配置与密钥：一个文件说完

| 要改什么 | 改哪里 | 说明 |
| --- | --- | --- |
| Python 路径 / 端口 | `config/local.env` | `scripts/bootstrap.sh` 自动生成 |
| Gemini key（可选） | `config/secrets.env` | **留空 = 跳过 AI 题材检索，主链路照跑** |
| 定时任务时间 / 增删任务 | `deploy/launchd/schedule.tsv` | 改完跑 `scripts/install_launchd.sh` |
| 策略阈值（闸门/强度权重） | `config.py` | 全部常量集中于此 |
| 工作台访问密钥 | `data/access_key.json` 或 `WORKBENCH_KEY` | 回环免密，手机/LAN 需 `?k=` |

三条硬规则：

1. **密钥只进 `config/secrets.env`**（chmod 600 + gitignore），任何源码里不得出现 token。
2. **不读 `~/.zshrc`**：本机差异全部收在 `config/local.env`，换机不用改 shell 配置。
3. **不写死用户路径**：所有路径由「脚本所在位置」或 `__file__` 推导，仓库整体搬到任意目录都能跑。

---

## 7. 日常运维

```bash
scripts/status.sh              # 一屏体检：11 个任务 / 工作台 / 今日产出 / 闸门 / 报错
scripts/status.sh -q           # 只输出异常项
scripts/install_launchd.sh --jobs flask      # 只重装某一个任务
scripts/install_launchd.sh --uninstall       # 全部卸载（plist 先备份到 .archive/）
tail -f reports/logs/flask.err.log           # 工作台日志
tail -f reports/slot_runner.log              # 时段执行日志
```

**依赖的日志位置**：全部在 `reports/logs/`（不再散落 `/tmp`，重启不丢、随仓库迁移）。

---

## 8. 口径铁律（违反即错）

1. **涨跌停家数一律 akshare 股池实数口径**：`zt_count` / `dt_count`，统计用 `*_all` 全量池，不用截断池、不用 breadth 估算。
2. **0 是合法值**：跌停 0 家 = 强势，判空一律 `is None`，禁止 `if not x`（会把 0 当缺失）。
3. **报告仓位 = 派单仓位**（ADR-0049）：报告写多少仓，派单就必须是多少，不允许两套口径。
4. **缺失标 `--`，不标 0**：拿不到就显示未知，绝不伪装成「没有」。
5. **闸门是硬约束**：`position_cap_pct` / `max_picks` / `deny_styles` 由 15:35 生成，次日全部派单必须遵守。
6. **复盘不编观点**：机械版只拼装落盘数据，AI 分析是可选增强，没配密钥就不做。

更细的页面结构、板块强度算法、首板三层漏斗、GJD 资金面口径见 **[docs/DESIGN.md](docs/DESIGN.md)**。

---

## 9. 换电脑 / 迁移

```bash
# 旧机
scripts/migrate_export.sh                    # → ~/Desktop/market-monitor-migration_YYYYMMDD.tar.gz

# 新机
git clone git@github.com:aron-fei/market-monitor.git ~/Work/market-monitor
cd ~/Work/market-monitor
scripts/migrate_import.sh <bundle.tar.gz>    # 恢复 reports/ data/ config/
scripts/bootstrap.sh                         # 装依赖 + 自检
scripts/install_launchd.sh                   # 重建 11 个任务
```

分工原则：**代码走 git，定时任务走 schedule.tsv，运行状态走 bundle**。
换机时 plist 不需要打包——它由 `schedule.tsv` 现场生成，用户名不同也不会带错路径。

> 两台机器都能装、都能跑，**同一时间只让一处跑调度链**（否则两份报表、两份模拟盘各算各的，闸门互相覆盖）。
> 换机就是：老机 `scripts/install_launchd.sh --uninstall`，新机 `scripts/install_launchd.sh`。

---

## 10. 验证

```bash
PY=$(grep '^MARKET_PY=' config/local.env | cut -d= -f2)   # 解释器以 config/local.env 为准
# （旧写法 ~/.py-detect 在仓库里并不存在，新机器照抄会拿到空变量）

$PY -m pytest -q tests                       # 90 项回归
market-advisor/scripts/run_slot.sh --selftest
market-advisor/scripts/run_gate1535.sh --selftest
$PY market-advisor/scripts/build_mechanical_recap.py --selftest
$PY market-advisor/scripts/test_adr0056_escape_gate.py   # 及各 test_adr*.py

scripts/status.sh                            # 全绿才算交付
```

---

## 11. 设计决策（为什么要这么绕）

| 决策 | 原因 | 代价 |
| --- | --- | --- |
| launchd 而非应用内自动化 | 应用退出 = 任务全停（2026-11 连续三天复盘断档即此因） | 需要 plist，用 schedule.tsv 统一生成 |
| 闸门约束次日派单 | 盘中情绪容易追高，用前一日收盘结论做硬约束 | 闸门错了会错一整天 → 15:35 必须与快照对表 |
| 机械复盘取代 AI 复盘 | AI 不可用时复盘就断档，宁可少观点不能断数据 | 复盘无主观观点，只有事实拼装 |
| 单根目录（报表进仓库） | 报表散在 `~/Work/reports` 时换机必漏 | 仓库体积变大（reports/ gitignore 掉） |
| 强度用绝对刻度不用 min-max | min-max 每天都有满分板块，「持续火爆」失去意义 | 阈值要人工校准 |

---

## 12. 文档索引

| 文档 | 内容 |
| --- | --- |
| [docs/INSTALL.md](docs/INSTALL.md) | 从零安装：Python 三种装法、镜像、七类失败处置 |
| [docs/UPGRADE.md](docs/UPGRADE.md) | 2026-11-30 自包含改造清单与回滚 |
| [docs/DESIGN.md](docs/DESIGN.md) | 页面结构、板块强度算法、首板三层漏斗、GJD 口径、数据源表 |
| [ARCHITECTURE.md](ARCHITECTURE.md) | 模块职责表、运行拓扑、状态文件谁写谁读、排障速查 |
| [market-advisor/SKILL.md](market-advisor/SKILL.md) | 决策链规则书（口径铁律、时点语义、历史坑） |

---

## 许可

MIT，见 [LICENSE](LICENSE)。本项目是行情展示与策略研究的工具代码，**不构成投资建议**；
每个实例的数据与结论都属于运行它的人。
