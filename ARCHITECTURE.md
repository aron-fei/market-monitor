# market-monitor 项目地图（ARCHITECTURE.md）

> 2026-11-30 自包含版。目标：**一眼定位**——报表在哪、脚本在哪、配置在哪、
> 出问题先看哪。克隆下来即同结构，不依赖任何仓库外资产（安装见 docs/INSTALL.md）。

---

## 1. 单根架构总图

```
~/Work/market-monitor/            ← 唯一项目根（git 仓库 market-monitor）
├── app.py                        # Flask 工作台 :8765（launchd 常驻）
├── config.py                     # 全项目统一路径/参数基准（路径从这里取，别处不写死）
├── ~40 个业务 .py                # 平铺模块，按 §2 功能分组理解
├── market-advisor/               # 调度链（launchd 直接指向这里）
│   ├── SKILL.md                  # 调度链使用手册 + Pitfalls 铁律
│   └── scripts/                  # market_scheduler.py 主调度器 + run_*.sh 包装器
├── config/                      # ★ 本机配置与密钥（*.env 不入库，模板入库）
│   ├── local.env                #   Python 路径 / 端口
│   └── secrets.env              #   GEMINI_API_KEY（唯一可选项，留空即跳过）
├── deploy/launchd/
│   └── schedule.tsv             # ★ 9 个定时任务的唯一事实源
├── reports/                      # ★ 所有报表/闸门/账户/日志（gitignored 运行时状态）
├── data/                         # 行情抓取缓存 + watchlist 等状态（gitignored 为主）
├── scripts/                      # 运维脚本：bootstrap / install_launchd / status / 迁移
├── tests/                        # 集成测试（root 各模块）+ market-advisor/scripts/test_adr*.py
├── docs/                         # INSTALL / UPGRADE / DESIGN / 历史体检与截图
├── templates/ static/            # Flask 页面
├── wechat-miniprogram/           # 小程序端
└── .archive/                     # 历史备份坟场（本地保留，git 不跟踪）

仓库外仅剩 2 个挂点（都是「入口」不是「资产」）：
  ~/Work/reports                    → 软链指向仓库 reports/（老链接兼容；
                                     2026-12-04 起全仓已无代码引用，删前请跑
                                     grep -rn 'BASE.parent / "reports"' --include=*.py . 确认）
  ~/Library/LaunchAgents/com.market* → 9 个 plist（由 schedule.tsv 生成，可随时重建）
```

**WorkBuddy 依赖已于 2026-11-30 彻底移除**：不再有 `~/.workbuddy/skills/market-advisor`
软链，也不再有任何代码/配置从该路径取东西（详见 docs/UPGRADE.md）。

**为什么平铺 .py 不再拆子目录**：所有模块互相平级 import，拆子目录要重写全部
import + Flask 模板解析路径，收益却只是「目录好看」。定位问题靠本文件 §2 的
职责表，不靠文件夹名。若未来要拆，须安排在周末无交易日，全量跑 tests/。

---

## 2. 模块职责表（root 平铺 .py 按功能分组）

| 分组 | 文件 | 职责 |
|---|---|---|
| **工作台** | app.py | Flask :8765 监控台首页/全部 API |
| | dispatch_diag.py | 时段派单诊断（为什么派/没派这只票） |
| | log_util.py | 统一日志工具 |
| | daemon_launcher.py | 手动拉起后台抓取线程的入口 |
| **行情抓取** | data_fetcher.py | 后台线程+内存缓存主抓取器（akshare/腾讯） |
| | board_rank.py | 腾讯板块榜（涨速数据源） |
| | overseas_fetcher.py | 港股/美股隔夜/外盘 |
| | futures_fetcher.py | 期货行情 |
| | news_catalyst.py | 新闻催化层（首板雷达 L0 因子） |
| | watchlist.py | 自选股池 + DK 操盘线 |
| | gjd_etf.py | 国家队 ETF 资金面跟踪 |
| | zt_board_stat.py | 板块强度榜/涨停晋级率 |
| **建议引擎群** | advisor.py | 时段操作建议主引擎 |
| | mood_engine.py | 操盘心法量化规则 |
| | theme_arb.py / theme_board.py / theme_picker.py | 题材联动套利/细分板块/首板推票 |
| | sprite.py | 短线精灵·异动雷达 M7 |
| | bottom_surge.py / bottom_radar.py | 底部放量扫描 M8 |
| | firstboard_setup.py | 首板蓄势形态评分 ADR-0053 |
| | genzhuang_scan.py | 跟庄建仓全市场扫描 |
| | resonance.py | 跟庄×底部双信号共振 ADR-0055 |
| | linkage.py | 联动观察 M4 |
| | fut_advisor.py / futures_strategy.py | 期货超短顾问 M6/策略 M5 |
| | strategy_router.py | 多策略路由 ADR-0051（四模式分发） |
| **复盘与闸门** | review.py | 建议持久化+准确率 |
| | review_deep.py | 六引擎复盘 ADR-0039 |
| | review_gate.py | ★ 复盘闸门 ADR-0040（T日结论→T+1交易约束表） |
| | recap_confirm.py | 操作确认单盈亏核算 |
| | market_review.py | 盘后综合行情复盘（15:30 slot 用） |
| **组合与账户** | portfolio.py / portfolio.json | 持仓+实时估值 |
| | position_watch.py | 持仓实时跟踪+异动弹窗 M9 |
| **实时指令台** | pulse.py | ★ 盘中指令引擎：涨停→归因（题材/快讯/龙虎榜/板块地位）→结论（可打/观察/等回封）+ 触发价/止损/仓位；板块轮动（新启动/加速/降温/补涨）；持仓二次裁决（板块强不砍坑、板块弱先减半、-7% 硬止损）。纯函数，单测 32 条 |
| **情报与题材** | theme_index.py | ★ 题材索引（东财 datacenter `RPT_F10_CORETHEME_BOARDTYPE` 全量 5673 只 / 1031 题材，20h 后台重建）。**push2 概念/行业成分接口在本机长期不通，别再回去调**；`match_names(concept_only=True)` 供情报侧用，避免"汽车/钢铁"这类行业名把行业级消息整板块挂进关注池 |
| | intel_sentinel.py | ★ 市场信息排头兵（2026-12-12）：财联社/东财/同花顺/新浪快讯 + 新闻联播 + 宏观日历 6 源 → L1/L2/L3 分级 + 利好利空判定 → 题材 → 关注池；关注池个股**加速放量**（5 分钟涨幅/量比/1 分钟涨速/临板）即语音 + 直接落待确认买入单。周末无实时快照不铺候选，避免瞎选 |
| **进化环** | evo.py | ★ 闭环最后一环（2026-12-12）：sprite 每帧把 tier≥启动的候选按**当日峰值**留一条（含分项因子）→ 15:05 落全市场快照 → 次日回填 close_ret/high_ret/zt_again → 阈值扫描 + 漏报解剖 + 因子区隔度 → `data/evo_report.json`（前端「进化看板」）。**只读不写 config**：降阈值/改权重只出建议，样本 ≥60 且单调才谈自动 |
| **一次性运维** | apply_manual_sell.py / fix_rj_position_20261021.py | 历史手工修账（留档，勿日常运行） |

`market-advisor/scripts/` 内：market_scheduler.py（★ 350KB 主调度器，选股/派单/
派单/账本/逃生阀全在这）、run_slot.sh /
run_gate1535.sh / run_confirm1500.sh（launchd 包装器）、build_mechanical_recap.py
（零 AI 机械复盘）、test_adr*.py（调度链回归测试）、holdings_review.py /
intelligence_crawler.py / confirm_gui.py / popup_gui.py 等
调度链配套。

---

## 3. 运行拓扑（launchd 9 任务）

| 时间 | plist | 干什么 | 产物在 reports/ |
|---|---|---|---|
| 常驻 | com.marketmonitor.flask | app.py 工作台 :8765 | — |
| 09:25 | slot0925 | 早盘选股+首单派单 | pro_report_*_0925.html, slot_status.json |
| 10:40 | slot1040 | 唯一卖出决策点 | pro_report_*_1040.html |
| 11:40 | slot1140 | 午盘报告 | pro_report_*_1140.html |
| 13:40 | slot1340 | 午后报告 | pro_report_*_1340.html |
| 14:40 | slot1440 | 尾盘报告 | pro_report_*_1440.html |
| 15:00 | confirm1500 | 操作确认单 | recap_confirm_*.json |
| 15:30 | slot1530 | 盘后复盘（尾部钩子：机械版 recap） | review_*.json, recap_YYYY-MM-DD.md |
| 15:35 | gate1535 | ★ 复盘闸门生成 | trade_gate.json, gate_status.json |

所有 plist 最终执行的都是 `<仓库>/market-advisor/scripts/`；日志写在
`<仓库>/reports/logs/*.log`。plist 由 `scripts/install_launchd.sh` 读
`deploy/launchd/schedule.tsv` 生成——**改时间/增删任务只改 tsv，不要手改 plist**。

## 4. 状态与数据文件（reports/ 内，坏了丢哪找哪）

| 文件 | 是什么 | 谁写 | 谁读 |
|---|---|---|---|
| trade_gate.json | ★ 次日交易闸门（cap/hard_block/max_picks） | gate1535 | 09:25 调度器、工作台 |
| backtest_database.json | ★ 模拟盘账户（每笔假设成交） | 各 slot | recap_confirm、工作台 |
| strategy_state.json | ★ 龙头/主线延续状态（跨日） | 各 slot | 调度器 |
| slot_status.json | 各时段执行状态 | run_slot.sh | 诊断 |
| gate_status.json | 闸门生成状态/四项对表 | run_gate1535.sh | 诊断 |
| slot_runner.log / confirm1500_runner.log | 各链路运行日志 | run_*.sh | ★ 排障第一入口 |
| logs/*.out.log / logs/*.err.log | launchd 捕获的 stdout/stderr（11 个任务各一对） | launchd | ★ 进程级报错看这里 |
| recap_YYYY-MM-DD.md | 每日复盘（机械拼装，零 AI，唯一来源） | slot1530 尾部钩子 | 人 |
| pro_report_*.html | 各时段报告（460+，可定期清理旧档） | 各 slot | 人 |

### 情报哨兵落盘

| 文件 | 内容 | 坏了怎么办 |
|---|---|---|
| `data/intel_state.json` | items（情报流）/clues（题材线索）/watch（关注池）/signals（今日加速信号）/fired（去重）/src_state（6 源源状态） | 删除即重建，最多丢当天信号去重记录 |
| `data/theme_index.json` | 题材索引缓存（5673 只 / 1031 题材） | 删了下次启动或 20h 过期自动重建（约 10s） |
| `reports/pending_buy_confirm_盘中_<日期>.json` | 指令台「可打」自动生成的待确认买入单（可打直出，不再止步排单池） | 确认台读取；确认后 rename 为 `.confirmed.json` |

---

## 5. 故障排查速查表（症状 → 第一眼看哪）

| 症状 | 先看 |
|---|---|
| 某时段报告没出 | `launchctl list | grep market`（exit code）→ tail reports/slot_runner.log → slot_status.json |
| 派单数/仓位不对 | reports/trade_gate.json（闸门内容）→ dispatch_diag.py → market_scheduler.py 对应段 |
| 次日没有闸门 | gate_status.json → tail slot_runner.log 的 1535 段 → 手跑 run_gate1535.sh |
| 工作台打不开 | curl :8765/api/health → launchctl kickstart flask → app.py 报错看 plist 重定向 |
| 弹窗没出现 | 机器睡眠 / 未登录 / 手动跑了脚本 → 报告与闸门照常生成（推送通道已于 2026-11-30 移除，不要再找 token） |
| git push 失败：`Could not resolve hostname ssh.github.com` | 本机 DNS 把 github 解析成 127.0.0.1（公司 DNS / Clash fake-IP）→ 用公共 DNS 查 IP 后 `-o HostName=<IP> -o HostKeyAlias=ssh.github.com` 临时绕过（见 docs/INSTALL.md §2.1） |
| 定时任务路径不对 | 不要手改 plist：改 deploy/launchd/schedule.tsv 后跑 scripts/install_launchd.sh |
| 换机后不知道缺什么 | `scripts/bootstrap.sh` → `scripts/status.sh`，两屏之内定位 |

## 6. 项目铁律（违反必出事故）

1. **涨跌停家数一律 akshare 股池实数**（zt_count/dt_count），统计用 *_all 全量池，
   不用截断池，不用 breadth 估算（11-26 recap 177→43 事故）。
2. **0 值语义 = 禁止开仓**，判定必须 `is None`，不能 if truthiness（10-21 炸板率、
   11-27 逃生阀两起同型事故）。
3. **报告仓位 = 派单仓位**（ADR-0049），必须走 _gate_position_text，不得直写分档建议。
4. 改调度链代码直接改仓库 `market-advisor/scripts/`；~~workbuddy 软链~~ 已于 2026-11-30 删除。
   **strategy_router 已于 2026-12-04 收敛为仓库根单份**（`market-advisor/scripts/` 下的副本已删除）：
   任何入口 `import strategy_router` 都解析到 `<仓库根>/strategy_router.py`，靠
   `market_scheduler.py` 注入 `_REPO_DIR` 到 `sys.path` 保证。**不要再造副本** ——
   2026-12-04 审查实测双副本已漂移（根副本缺 ADR-0052「盘后作战」源，工作台口径与真实派单不一致）。
5. REPORTS_DIR 默认 = 仓库根/reports；如需外置，用环境变量覆盖，不要改代码写死。
6. **密钥只在 `config/secrets.env`**（chmod 600 + gitignore）。源码里不得出现 token，
   也不得依赖 `~/.zshrc` 的环境变量。
7. **路径不得写死用户目录**：一律由脚本位置或 `__file__` 推导，保证仓库搬到任何目录都能跑。
8. **模拟盘与确认单是"成绩单"，不是下单通道，不得删除**（2026-11-30 用户拍板留）。
   `backtest_database.json` + `pending_*_confirm` + `recap_confirm.py` 记的是这套战法两个多月的
   实际表现（截至 11-30：65 份买入确认、18 份卖出确认、12 笔已完成，50 万 → 47.9 万），
   同时是 `build_order_plan()` 计算可用资金的唯一来源。删了等于把成绩和资金口径一起抹掉。
   要精简只删"对外通道"（推送、券商委托），不要动账本。
9. **运行时状态一律不入库，每台机器各一份**（2026-11-30）。
   `reports/`（报表/账本/确认单/日志）、`data/` 下的缓存与回测账本、`config/local.env`、
   `config/secrets.env`、`.venv/` 全部 gitignore。git 里只放代码、模板、调度定义、文档。
   原因：这些文件一旦被跟踪，任何人 clone 后跑一次再 push，就会覆盖掉别人的历史数据——
   代码可以共享，数据不能共享。判据很简单：**"这台机器独有的东西"就不该进 git。**

## 7. 新机引导（15 分钟）

1. `git clone <你的仓库地址> ~/Work/market-monitor`
2. `scripts/bootstrap.sh`（探测 Python / 查依赖 / 建目录 / 生成 config/）
3. 缺依赖 → `scripts/bootstrap.sh --install`；填密钥 → `config/secrets.env`
4. 旧机有状态要走过来 → `scripts/migrate_export.sh` → 拷 bundle → `scripts/migrate_import.sh <bundle>`
5. `scripts/install_launchd.sh --dry-run` → 确认 → `scripts/install_launchd.sh`
6. `scripts/status.sh` 全绿即完成。详见 docs/INSTALL.md。

## 8. 本地残留说明

`.archive/`（git 不跟踪）里是历史归档：~180 个 .bak_* 备份、2026-11-27 的 workbuddy
旧实体副本、2026-11-30 归档的仓库内 `.workbuddy/` 应用数据（workbuddy_data_20261130）、
cutover 快照、plist 安装前备份（plists_backup_*）。确认稳定运行 2 周后可整体删除。

## 界面契约（2026-12-12 收敛）

**界面只留两页**，其余全部转后台：

| 页 | 内容 | 说明 |
|---|---|---|
| 📡 盯盘 | 盘中指令台（可打/排单/待确认单）+ 冲刺雷达 + **大盘指数/板块资金** + 异动流 | 打板时只盯这一页 |
| 📋 复盘 | 复盘闭环（六件套/三池/对账）+ 板块强度/连板天梯/炸板跌停 + 进化看板 + **账本索引** | 收盘后看这一页 |

转后台（线程照跑、账照记、界面不占位）：情报哨兵、持仓管理、自选股池、GJD ETF、
底部放量、龙头候选、题材套利、跨市场联动、时段报告、操盘心法、派单诊断明细。

**记账承诺**：`/api/ledgers` 把每个后台模块的账本摊开（文件名 / 记什么 / 记录数 / 最后更新 / 写入方），
复盘页底部「账本索引」直接读它。链路是 `signal_events`（信号）→ `evo_report`（进化）→
`review_plans`（计划）→ `pending_*_confirm`（执行），任何一笔能追到单。

新增后台模块时，必须在 `app.py::_LEDGERS` 里登记一条，否则视为"无账可查"，不允许上线。

### 大盘 · 板块资金（/api/market_pan）

盯盘页第二块卡，2026-12-12 并入。指数取新浪 `stock_zh_index_spot_sina`（上证/深成/创业板/科创50/沪深300/中证1000），
板块资金取同花顺 `stock_fund_flow_industry|concept(symbol="即时")`（净额已是亿元），按主力净额排序取流入前 6、流出前 5，
带涨跌幅与领涨股。前端 30s 轮询，后端 `_cached` 60s，失败回吐上一次并标 `index_err`/`sector.err`。

**不要改用东财 `stock_zh_index_spot_em` / `stock_sector_fund_flow_rank` 做这块的实时源**：本机实测
`push2.eastmoney.com` 在 5 分钟内被拉 3 次即 `RemoteDisconnected`，且断连后同一进程内持续失败。
东财口径仍用于板块涨幅榜等兜底，但那类是有缓存、低频的。

指数强弱标签由「开盘缺口 + 当前在日内区间的位置」推：低开走强/高开走强/高开走弱/低开走弱/窄幅震荡/冲高回落。
一句话给盯盘的人定位今天环境，不用自己看六个数字。

### 时段建议体系退场（2026-12-12）

五时段推票表、策略罗盘、派单诊断退出盯盘页（`.adv-panel` 整体 `display:none`，DOM 与接口保留）。
原因：这套是**滞后产出**，与「实时看盘 + 实时归因 + 待确认单」的主线冲突；盘中的操作指令统一走
指令台 → 冲刺雷达 → 语音播报 → 待确认单这一条链。策略罗盘的 60s 计算也降为「隐藏时不计算、10 分钟一次」。

## 资源预算：后台线程与定时任务的去留（2026-12-12 清理）

界面收敛到两页后，按「有没有界面入口 / 有没有策略消费方」两条标准逐个过了一遍。
判断依据不是"看起来有用"，而是**谁在读它的输出**。

### 关掉的

| 名称 | 原频率 | 关的理由 |
|---|---|---|
| launchd `slot0925/1040/1140/1340/1440/1530` | 每交易日 6 次 | 时段推票体系的产出源，界面已不看；每次全市场选股 + 生成 50KB HTML |
| launchd `patrol0910` | 每交易日 1 次 | 一直失败（exit 3，`FileNotFoundError: anaconda3/bin/python3`），从未产出过有效文件 |
| `futures_fetcher` | 6s | 期货行情，界面无入口、无策略消费方 |
| `futures_strategy` | 8s | 期货四因子打分，同上 |
| `fut_advisor` | 6s | 期货超短顾问（主力探测 + 分时 + 7×24 快讯），同上 |

`config.FUTURES_ENABLED = False` 是总开关，代码全部保留，改 True 就回来。
launchd 用 `launchctl bootout` 卸了，plist 文件仍在 `~/Library/LaunchAgents/`，
要恢复就 `launchctl bootstrap`。

### 降频的

| 名称 | 原 | 现 | 理由 |
|---|---|---|---|
| 港股行情 | 6s | 60s | 界面无入口；只在盘中「外盘映射」归因偶发要用 |
| 美股行情 | 8s | 120s | 同上，延迟源本来就不需要高频 |
| `strategy-v2`（题材标签 + 昨日涨停基线） | 60s | 盘中 180s / 其余 900s | 这两个数据一天只变几十次，60s 是白打东财涨停池 |
| `evo-close` | 120s | 300s | 只在 15:05 干一件活，其余时间是空转检查 |
| 策略罗盘计算 | 60s | 隐藏不跑 + 10 分钟兜底 | 时段建议已退场 |
| flask 日志 | 无上限（12MB / 15MB） | >8MB 自动截断轮转 | launchd 追加写没有轮转，长期只涨不落 |

### 保留的（都有明确消费方，不是"留着看看"）

| 名称 | 频率 | 谁在读 |
|---|---|---|
| `market_data`（A股全市场） | 20s | 指令台、冲刺雷达、异动流、板块榜全部基于它 |
| `sprite` | 20s | 首板雷达 / 异动事件流 / 进化留痕 |
| `brank` 板块榜 | 12s | 板块涨速、短线精灵板块脉冲 |
| `tboard` 细分题材索引 | 缓存过期才建 | 盘中归因的题材标签 |
| `theme_index` | 缓存过期才建 | 题材成分 / 题材套利 |
| `gjd` 国家队 ETF | 低频 | 写次日闸门 cap（约束源） |
| `pwatch` 持仓盯盘 | 交易时段 | 卖出侧建议 → 待确认卖单 |
| `advisor` 盘中归档 | 20s（内部 60s 限频） | `data/reviews/*.json`，账本索引里的 reviews |
| `intel_sentinel` | — | 情报线索 → 语音 + 待确认单；账在 `data/intel_state.json` |
| launchd `confirm1500` | 15:00 | 收盘确认单对账 |
| launchd `gate1535` | 15:35 | 次日闸门 `trade_gate.json` → cap |
| launchd `review1735` | 17:35 | 复盘稿 |
| launchd `reviewcore` | 15:12 | 次日三池 + 计划对账 |
| launchd `verify` | 4 次/日 | 数据契约验证，发现数据断流 |

## 港美股实时行情撤掉（2026-12-12）

> 这里撤的是「逐笔行情推送」；港美分开的**盘面解读**见文末《港美股分开看（2026-12-12 定稿）》。
> `#ovs-line` 单条消息条已被 `#ovs-grid` 两卡取代（DOM 保留、默认 hidden，作兜底）。

港美股实时行情（`overseas_fetcher`，6s/8s）整体停用：`config.MULTI_MARKET_ENABLED = False`。
理由不是"省一点"，而是这两个模块对打板的价值只有一条——**隔夜外盘发生了什么**，
而实时报价本身没有用武之地（A 股不会因为纳指跳 0.1% 而变盘）。

替代物是 `/api/overseas`：复用情报哨兵的快讯池，按 `OVERSEAS_NEWS_KEYWORDS`
（美联储/制裁/关税/费半/英伟达/中概/A50 等）筛，再剔掉纯政治八卦
（`_OVERSEAS_NOISE`：辞职/大选/约谈/民调…）。输出 6 条以内 + 题材映射，
在盯盘页顶部显示一条窄带；交易日 09:20–09:50 若最高级别 ≥3，语音播一次，每交易日仅一次。

**这里踩过一个坑**：一开始用 `geo == "us"` 做筛选条件，结果 6 条里 4 条是
「以驻美大使辞职」「鲁比奥将离职」这类噪音——`geo` 判的是"文本提到美国"，不是"与A股策略相关"。
现在只认关键词命中 + 噪音黑名单，实测回去只剩真消息。

## 待确认单：出单闸门（2026-12-14 定稿，血案产物）

**事故**：12-14 开盘 15 分钟（09:30–09:44）情报哨兵连出 **44 张待确认买入单**，
关注池 60 只踩中 73%。其中 **四川长虹 600839** 09:30 冲 +2.0%、量比 5.6 被判定「加速」
出了单，随后一路大跌 —— 那张单如果照做就是亏钱。44 张 × 平均 3 万 ≈ 130 万，
而账户可用现金只有 50 万，**根本不可执行**。

**根因不是 bug，是规则**：旧判据只看绝对涨幅（5 分钟 ≥1.5% + 量比 ≥2），
开盘前几分钟全市场都在涨，等于没筛；且「命中即出单」，没有排序、没有上限。

**现在四道闸（`intel_sentinel.accel_signal` / `tick`）**：

| 闸 | 规则 | 常量 |
|---|---|---|
| ① 开盘噪声区 | 09:30–09:35 只跑判定不出单 | `ACCEL_WARMUP_MIN=5` |
| ② 相对强度 | 当日涨幅必须**跑赢上证 ≥1 个点** | `ACCEL_REL_EDGE=1.0` |
| ③ 量价门槛 | 5 分钟 ≥2.5% **且** 量比 ≥3.0（强加速 5 分钟 ≥3.0 且 1 分钟还在涨） | `ACCEL_CHG5=2.5` / `ACCEL_VOL_RATIO=3.0` |
| ④ 名额 | 单轮最多 3 单（按 `5分钟×2 + 量比×0.5 + 1分钟涨速×3 + 涨幅×0.3` 排序）；单日最多 8 单 | `CONFIRM_MAX_PER_TICK=3` / `CONFIRM_MAX_PER_DAY=8` |

- 单日 8 单 × 约 3 万 ≈ 24 万，卡在 50 万现金的可执行范围内（口径：不做总敞口超配）。
- 被按住不出的票**不写 fired、不进事件流**，下一轮若更强会重新参与排序；日志打
  `[intel] 命中 N 只，只出前 3 单，其余按住：…`，可回溯"为什么没买"。
- 历史脏单已归档：`reports/pending_buy_confirm_盘中_2026-12-14.voided-44noise.bak`
  （改名带 `.bak` 后缀，不再被 `/api/confirm/pending` 的 glob 命中，但内容原样保留可查账）。

**语音控制入口**：原来藏在 `display:none` 的短线精灵面板里（`data-section="sprite"` 整块 hidden），
找不着。现在首屏常驻一条 `#voice-bar`（港美卡下方、冲刺雷达上方）：开关 / 测试语音 /
级别（只提醒关注股、关注+活跃异动、全部异动）/ 弹窗兜底。所有操作确认仍只走「确认台 + 语音」。

## 竞价因子：0% → 开始补（2026-12-14）

**结论先写**：在这之前，竞价数据在策略里的占比是 **0**。系统没有 09:15–09:25 的竞价存档，
`app.py` 里自己写着「竞价倍数列 M1 降级（无竞价归档），以高开幅度/量比/距涨停代理抢筹」。

**4 只票的实测（2026-12-14 10:19）**：

| 票 | 竞价开盘涨幅 | 全天换手 | 量比 | 封单(手) | 结果 |
|---|---|---|---|---|---|
| 浙大网新 600797 | **+9.96%（开=涨停）** | 1.36% | 0.89 | 1,803,590 | 一字封死，全天未开 |
| 九安医疗 002432 | **+10.00%（开=涨停）** | 0.68% | 0.73 | 133,542 | 一字封死，全天未开 |
| 五洲新春 603667 | +8.15% | 9.90% | 6.95 | 129,998 | 冲板→炸板→回封，烂板 |
| 杭电股份 603618 | +0.73% | 1.44% | 1.82 | 114 | 从未涨停（最高 22.20 / 涨停 23.98） |

**真正的病根不是权重，是池子**：`pick_candidates` 里有 `if pct >= 9.7: continue` ——
**已涨停的票被主动踢出关注池**。于是：
- 竞价一字板永远进不了池（它们 09:25 就已经 +9.9%），系统永远看不到「一直封着」的强票；
- 能进池的只剩「还没封的次强票」，也就是**封板概率最低的那一档**——五洲新春、兆威机电全是这一路。

两个缺陷叠加，结果就是：抓到的都是烂板，抓不到真封。

**已做**：
1. `accel_signal` 加「不破竞价开盘价」：`price < open*0.995` 直接否决。
   五洲新春 10:05 出单时 59.53 < 开盘 60.01，按新规则这张单不会出。
2. 新线程 `_auction_worker`：每个交易日 09:26–09:38 抓第一帧全 A 落盘
   `data/auction/YYYYMMDD.json`（open_pct / 竞价额 / 竞价换手 / 量比 / 封单 / `limit_open` 是否一字）。
   今天已事后回填关注池 60 只（`note` 标明回填，只需 open_pct/limit_open 准确）。

**已定（用户 2026-12-14 拍板）：一字要提示 + 出单，他要挂涨停价排队打。**

## 封板通道：一字排队单 + 同题材替代（2026-12-14）

`intel_sentinel.sealed_tick()`，交易日内 09:25–09:45 跑一次（`_sealed_day` 去重），
落 `data/sealed_YYYYMMDD.json` 可复盘。与 `tick()` 是两条并行漏斗：

| 漏斗 | 输入 | 出什么 | 额度 |
|---|---|---|---|
| `tick()` 加速 | 关注池里**还没封**的票 | 按建议价买入确认单 | 单轮 3 / 单日 8 |
| `sealed_tick()` 封板 | 全 A 里**已封板**（`pct≥9.5` 且 `现价=涨停价`） | **涨停价排队单**（`is_limit_up=True`） | 单日 3 张，且不占上面 8 单额度 |

**为什么必须单开通道**：`pick_candidates` 有 `pct >= 9.7: continue`，一字票 09:25 就 +9.9%，
永远进不了关注池 —— 系统结构性地只看得到"还没封的次强票"，也就是封板概率最低那一档。

**排序**：一字（`|今开-涨停价|<0.011`）优先，其次按**封单厚度** = 买一挂单金额 / 流通市值（%）。

**替代观察（打不进买什么）**：每只封板票派生最多 2 只同题材替代，进关注池池首、
`state="sub"`、前端标「替代」。题材选取（`pick_seal_themes` + `theme_strength`）：
1. 丢掉「行业」类（计算机 359 只这种粗归类）；
2. 丢掉资金/财报/指数类伪题材（`SUB_THEME_NOISE`：新高、市净率、央国企改革、融资融券…）；
3. 候选按**今天题材热度**排序（`n5` = 成分里涨超 5% 的家数，需 ≥ `SUB_THEME_N5=2`），
   不按"成分数最少"——西安饮食最窄的是「地摊经济」30 只，但今天在动的是「旅游酒店」，
   按成分数会替到赛力斯/宗申动力这种八竿子打不着的票。
4. 替代票门槛：红盘、成交额 ≥1 亿、量比 ≥1.5、未封板。

**踩过的坑（都已修）**：
- 排队单原先写成 `session="竞价"` 独立文件 → 确认台只读"最新一个文件"，两个文件互相遮挡。
  现统一写 `盘中` 文件，用 `is_limit_up` 区分，`_today_confirm_count` 也只数非排队单。
- 关注池常年 60 只满额，替代票 `append` 到尾部会被 `WATCH_MAX` 直接截掉 → 改为插池首；
  且 `_update_watch` 重建池时必须带上 `state=="sub"`（否则刷新线程一覆盖就没了）。
- 前端弹窗 key 只用了文件名，同一文件里**新增条目不会重弹** → key 加上 buy/sell 条目数。
- 确认台弹出即语音播报（`spSpeak`，受语音条开关 `p.voice` 控制），文案含"涨停价排队"。

**2026-12-14 实测（10:44 补跑，09:25 已过所以是回填）**：出 3 张排队单
（浙大网新 8.94 / 西安饮食 10.05 / 中恒电气 23.64，各 30 手），派生 6 只替代；
其中替代票**鑫宏业 301310 当天 7.5% 加速，被 `tick()` 自动出单** —— "打不进买替代"闭环跑通。

## 铁律：确认台是所有策略的唯一落盘点（2026-12-15 用户定稿）

**任何策略、任何信号，最终都必须落成「待确认单」进确认台，不许另开推送/报告出口。**
复盘选票、竞价晋级、封板排队、加速信号、指令台「可打」，全部汇到同一处
`reports/pending_buy_confirm_盘中_<日期>.json`，由人点确认才写库。
判据只有一条：**用户今天要动手的东西，必须在这个列表里看得见、且顺序对。**

由此派生三条硬约束：

1. **复盘要能影响确认台的顺序**。昨日封单 TOP10 在 `data/auction_live.json` 里有
   `score / verdict / level`；`sealed_tick` 排序改为
   `(-复盘档位, 一字, -封单厚度)`，档位 `strong=3 / good=2 / mid=1`。
   即：昨天复盘选出、今早判「强晋级/可晋级/有分歧」的票，必须压过当日随机封板的票。
   出单 note 前缀 `【复盘TOP10·强晋级84】`，用户在确认台一眼看到来源。
2. **坏数据不许进确认台**。已出两次事故，都是同一个模式 —— 把"没数据"当成"没抛压"：
   - 09:25:13 抢跑扫描，`turnover=0 / vr=0 / one_word=false` 的空壳被当封板票出单
     （神州信息、华新精科 09:30 双双炸板）；
   - 09:35:44 一次抓取全失败，`auction_live.json` 被覆写成「全部抓取失败」，TOP10 并集当场变瞎。
   现口径：换手与量比同时为 0 → 判未回填、不采信、不锁 `_sealed_day`，下一轮重扫；
   `write_live` 全失败时**保留上一份文件不覆盖**。
3. **两个池子的口径必须显式可查**。竞价台 = 昨日封单 TOP10（回答"还能不能晋级"）；
   封板通道 = 当日已封板（回答"今天谁能排队"）。二者是并集关系，不是替代关系。

## 竞价关注池：预期门槛 → 弹提示（2026-12-15）

竞价台原来只盯「昨日封单 TOP10」，是**纯被动**口径：昨天封得最死的十只，今天看不看都在里面；
而复盘真正结论里的票（抱团主线、退潮四候选、彩田路被套的老核心）常常一只都进不去。

现在加一层**手工关注池** `config/auction_extra.json`（进库，不被 `auction_pick.py` 每日覆盖）：

| 字段 | 作用 |
|---|---|
| `expect_pct` | 竞价涨幅**向上**门槛（%）。**事前写死，事后不改** |
| `expect_down` | 竞价涨幅**向下破位**门槛（负数，2026-12-16 加）。**同样事前写死** |
| `expect_note` | 为什么定这个门槛（次日复盘用来打自己脸） |
| `tag` | 归类：抱团主线 / 分离候选 / 彩田路被套 / 退潮核心 / 跌停反转 / 科创50调入 |
| `prev_amt` | 基准日成交额，只用来算竞价量比 |

规则：

1. 竞价 9:15–9:30 涨幅 **≥ `expect_pct` 弹「超预期」**、**≤ `expect_down` 弹「破位」**
   （页面 toast + 浏览器桌面通知 + 语音），**每票每方向每天只弹一次**，落 `data/auction_alerts_<日期>.json`。
   去重键是 `code#dir`：竞价里价格会来回摆，先破位再拉过门槛是两个真信号，不能互相吞掉。
2. **9:30 之后不判弹**。9:30 后的价格是开盘价，再叫「竞价超预期」是骗自己。
3. **门槛只看涨幅，不掺综合分**。竞价时可观测的只有价格和量能；封单/连板是昨日残值，
   拿它卡「今天强不强」会自相矛盾。
4. 同一只票同时在 TOP10 与关注池时，保留 TOP10 的封单/连板数据，只补预期字段。
5. 弹窗必须能被验证 —— 每条 alert 带 `expect_pct` / `expect_down` / `pct` / `dir`，次日复盘直接对账，
   这是「确认台质量打分」在竞价这一环的入口。
6. **为什么要向下门槛**：像「英伟达暂停四款合规 AI 芯片对华出货」这种利多利空都能解释的消息，
   只设向上门槛等于只盯一半 —— 补进来的五只科创票大概率低开，向上门槛一条都不会响，监控等于没补。
   破位就是「利空被定价」这件事唯一的可观测证据。


## 确认台卡片：当日分时 + 5 日线（2026-12-16）

确认台弹出的每张单原来只有建议价和建议手数，看不到这只票**现在是往上还是往下、有没有破 5 日线**，
人得另开行情软件查一遍，几秒钟的窗口就过去了。现在每张卡片下方直接带一条分时：

| 层 | 实现 |
|---|---|
| 接口 | `GET /api/timeline?code=003032.SZ` → `timeline.build()` |
| 分时源 | 腾讯 `web.ifzq.gtimg.cn/appstock/app/minute/query`（与 recap_confirm.py 同一套） |
| 日 K 源 | 腾讯 `proxy.finance.qq.com/ifzqgtimg/.../newfqkline/get`，**必须不复权** |
| 缓存 | 进程内 20 秒（同票连点不重复打接口） |

三条口径（改了等于换一套结论，别乱动）：

1. **今日那根日 K 不进 MA5**。盘中它是实时价，拿它算基准等于用现价判断现价。
2. **「站上 5 日线」= 现价 > 前 4 日收盘均值**。因为 `现价 > (S4+现价)/5 ⟺ 4·现价 > S4 ⟺ 现价 > S4/4`，
   这个临界价不随价格抖动，画成水平虚线即可，判定与常规看盘软件完全等价。
3. **均价 = 累计成交额 / 累计成交量**，不是分时价算术平均。

卡片内（小图，不点也能看）：分时线 + 昨收虚影 + 5 日线虚影 + 一行结论
`↗/↘ 涨幅 ｜ 站上/破 5日线 x%（临界价） ｜ 均价上/下方 ｜ 较建议价 x%`。
点一下开大图：分时 + 均价黄线 + 昨收/5 日线虚线（带价签）+ 分钟量柱，打开期间每 12 秒自刷新。
「较建议价」是这张单的锚 —— 现价已跌破建议价，就说明当初那个价买不到、这单得重新判断。


## 已知缺陷：出单通道与涨停断链（2026-12-16 诊断，部分已修）

**2026-12-16 14:40 已落地第一批**（用户批「该加就加」）：炸板次数改由事件流兜底、
第 2 次及以后的回封不再判「可打」、天量换手（成交额/流通 ≥30%）强制降为「观察」、
`counts` 改按全集统计。细节见诊断文档第 9 节，用例 `tests/test_zt_events_gate.py`。
下面 A/B/C/D 仍未动。

用户盘中核对确认台 09:36–09:43 的 8 张单：出单后 6 跌 2 涨，双杰电气 −4.96%、长盈精密 −3.14%，
出单价距当日最高只差 0.2%；而当日涨停 7 只（电科芯片/智度股份/华之杰/千里科技/国光电器/金圆股份/思特奇）
一只都没出单。完整证据见 `docs/diagnosis-dispatch-20261216.md`。三条断层：

1. **涨停票不在关注池**。池子只由「消息线索 → 题材 → 个股」派生，`tick()` 循环是 `for w in self._watch`，
   不在池 = 永不判加速。当日 7 只涨停与 60 只池子比对，命中 0。
2. **封板通道一天只跑一次**。`sealed_tick()` 有 `_sealed_day` 锁（`intel_sentinel.py:725`）+ 09:25–09:45 窗口
   （`:728`）。当天 09:25:15 抓了 3 只竞价一字（换手 0.0，快照未回填）把 `SEAL_MAX_PER_DAY=3` 额度用光，
   09:30–09:52 真封板的 7 只全天无第二次机会。**实现与「覆盖盘中封板」的设计意图不符，属 bug。**
3. **时间错位**。`ACCEL_WARMUP_MIN=5` 使 09:35 前不出单，5 只涨停封在 09:30–09:33，比开闸还早。

根因在方向：`pick_candidates` 的 `pct >= 9.7: continue` 专挑「还没涨的低位票」，而 `accel_signal`
要 5 分钟涨 2.5% 才触发——低位票满足它只能靠资金脉冲，于是出单即顶；订单分
`score = chg5*2 + vr*0.5 + speed*3 + pct*0.3` 全是瞬时斜率，没有题材地位权重。

待改 A/B/C（封板滚动出单 / 题材地位闸 / 追高保护）见诊断文档第 5 节，2026-12-16 用户选定「先只留诊断」，
代码未动。

## 公司电脑：只做访问端（2026-12-12）

公司网络有访问审计，所以公司机不再直连任何行情接口，也不跑本地服务：

- `com.marketmonitor.flask`（本地 flask）已卸载 —— 公司机没有任何行情进程
- `confirm1500 / gate1535 / review1735 / reviewcore` 四个复盘任务已卸载 —— 这些都要打行情接口
- 新增 `com.marketmonitor.tunnel`：`ssh -N -L 127.0.0.1:8765:127.0.0.1:8765 felix@100.76.183.86`
  公司机浏览器访问 `http://127.0.0.1:8765/?k=<口令>`，实际连的是家里那台

效果：公司网里的对外连接只有一条到家里机（Tailscale 内网地址）的 SSH，
不出现东财/新浪/同花顺/腾讯任何域名。代价是**家里必须常开**，家里关机公司就看不到。

恢复本地服务：`launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.marketmonitor.flask.plist`
（plist 都还在，只是没装载）；隧道停用：`launchctl bootout gui/$(id -u)/com.marketmonitor.tunnel`。

## 指数迷你分时（sparkline，2026-12-12）

指数 chip 里那条线不是前端临时拼的，是服务端持续采样出来的：

- `_pan_sample_worker`：交易时段（09:30–11:30 / 13:00–15:00，工作日）**30s 采一帧**，
  其余时段 10 分钟一帧只为不断档。数据源仍是新浪 `stock_zh_index_spot_sina`。
- `_PAN_HIST`：`code -> [(HHMM, price)]`，**按分钟去重**（前端轮询和 worker 撞在同一分钟只覆盖不追加，
  否则 30s 采样会把线画成锯齿）。上限 700 点，前端拿全天。
- `_pan_hist_save / _pan_hist_load`：每帧落盘 `data/pan_hist/YYYYMMDD.json`（6 指数 × 240 点，几十 KB），
  重启 flask 不丢当天曲线。**曾经踩过**：不落盘的话每次重启曲线从 0 开始，看起来像数据缺失。
- 缓存分三层：指数块 25s（`_PAN_IDX_CACHE`）、板块 180s（`_PAN_SEC_CACHE`）、整体响应 20s。
  **注意别用 `_cached()` 包指数块** —— 它会吞异常返回 stale，`index_err` 永远出不来，测试也没法注入失败。
- 前端 `_panSpark(canvas, arr, base)`：昨收虚线做基准，线色按「末值 vs 昨收」分红/绿，带淡色面积。
  **点数 < 6 或整段波动 < 0.02% 时不画线**，显示「走势累积中 N 帧」—— 一条贴底的平线会被误读成跌停贴底。

改动模板后必须 `launchctl kickstart -k`：`jinja_env.auto_reload = True` 实测在同一 mtime 秒内不生效，
出现过「文件已改、响应还是旧的」的假象（`curl | grep` 验证不到就直接重启进程）。

## advisor 盘中线程关闭（2026-12-12）

`config.ADVISOR_AUTO = False` → `app.py` 不再 `adv.start()`。它每 20s 全市场重算一次，
唯一产出是收盘归档 `data/reviews/YYYY-MM-DD.json`。关掉后：

- `/api/advisor` 路由保留（打开老页面时手动算一次，不再后台跑）
- `review.py: _account_review` 的卖出侧改从 **position_watch** 取（`SELL_ALL` → 卖出，`SELL_HALF` → 减仓），
  它算出来的 action 才是真会落到待确认卖单上的东西；归档文件存在时仍优先读归档（历史 76 份可查）
- `data/reviews/` 不再增长，账本索引里该行会定格在 76 份

## verify 频率（2026-12-12）

`com.marketmonitor.verify.plist` 从 5 个时刻（10:55/11:55/13:55/14:55/15:55）压到 **15:50 一次**。
收盘后数据齐全，盘中反复跑只是重复拉接口。

## 主程序放哪：家里 vs 阿里云（2026-12-12 结论）

**主程序留家里，阿里云只做出入口 + 异地备份 + 健康哨兵，不做第二副本。**

依据：
- 单副本原则（已定）：76 份复盘、`data/` 面板历史、`evo_params` 都在家里，双写必然对不上
- 家里 M5 Pro / 24G，`sleep 0`、`disksleep 0`、`womp 1`，uptime 2 天、load 2.3，跑 6 个采样线程毫无压力
- 阿里云要跑全市场 20s 快照 + 6 个线程，2C2G 会 OOM，得 2C4G 起；且云 IP 对东财风控更敏感
- 行情链路：家里宽带直连新浪/同花顺，比「家里→云→行情」少一跳

阿里云该做的三件事：① nginx/Tailscale 反代到 `100.76.183.86:8765` + basic auth（手机免装 Tailscale 也能看）；
② 每天 15:40 `rsync data/` 异地备份保留 30 天；③ 每分钟探 `/api/health`，连续 3 次失败发告警。

唯一没自动化的一步：`sudo pmset autorestart 1`（断电恢复后自动开机），需要本机密码。

## 港美股分开看（2026-12-12 定稿）

三个市场的分工不同，一条消息条糊在一起是错的。现在 `#ovs-grid` 两栏：左美股、右港股。

| 市场 | 角色 | 真正要回答的问题 |
|---|---|---|
| 美股 | 全世界资金的风向标 | 昨晚哪个板块在涨，映射到 A 股哪个题材，开盘往哪找票 |
| 港股 | 中国核心资产的定价场 | 腾讯/阿里这些 A 股买不到的票，跌出性价比没有，今天有没有催化 |
| A 股 | 国产替代 + 风口题材 + 游资炒作 | 主线是谁、谁在封板 |

**美股（左栏，1.12fr）**——`overseas_fetcher.us_overnight()`，`/api/us_overnight`，300s 缓存。
- 指数：道指/纳指/标普/纳指100/费半。
- 板块：ETF 代理 16 个（SMH/SOXX 半导体、XLK 科技、IGV 软件、BOTZ 机器人、URA 核电铀、
  LIT 锂电、TAN 光伏、ITA 军工、XLV 医药、XBI 生物、GDX 黄金、COPX 铜、XLE 能源、
  KWEB 中概、FXI 中国大盘）。一次 qt 批量请求，**不走东财全市场**（本机 5 分钟 3 次即断连）。
- **主题传导链** `config.US_THEMES` 8 组，这是这张卡的核心，不是板块涨幅：
  量子科技 QTUM/IONQ/RGTI → 量子通信；核电聚变 OKLO/SMR/NNE → 核电核聚变；
  虚拟货币 COIN/MSTR/MARA → 数字货币；AI安全 CRWD/PANW/FTNT → 网络安全；
  商业航天 RKLB/ASTS/LUNR → 卫星互联网；稀土锂矿 MP/LAC/ALB → 稀土锂矿；
  AI应用 PLTR/AI/NOW → AI应用信创；光模块 COHR/LITE/AAOI → 光模块CPO。
  规则：**至少 2 只成分有数据才算「主题在动」**（单票暴涨会伪造方向）；
  主题均涨幅绝对值 ≥ `US_THEME_MIN_PCT=2.0` 才进榜，按 |pct| 降序取前 4，前端显示前 3。
- 龙头 `US_LEADERS` 51 只（含中概 BABA/PDD/JD/NIO/XPEV/LI），涨前 8、跌前 4。
- `US_THEME_MAP`（ETF 板块 → A 股题材）与 `US_THEMES` 都是人工维护表，**改它才改得了落地质量**。
- 底部「开盘指向」= 这张卡唯一的输出：强侧取板块榜第一 → 对应 A 股题材（先找票），
  弱侧取跌幅最大的主题 → 对应 A 股题材（先不碰）。看得懂这句就够了，上面几行只是它的依据。

**港股（右栏，0.88fr）**——三段，`/api/hk_core`（60s）+ `/api/hk_solo`（60s）。

① 核心资产 `config.HK_CORE` 10 只：腾讯 00700、阿里 09988、美团 03690、小米 01810、
京东 09618、网易 09999、百度 09888（文心/萝卜快跑）、快手 01024（可灵）、中芯 00981、华虹 01347。
每只带一句 logic。**性价比判断**由 `hk_core_positions()` 每天算一次落盘 `data/hk_core_pos.json`：
52 周（250 交易日）最高/最低、20 日均线、回撤 `dd`、`ma20_pos`。走新浪 `ak.stock_hk_daily`。
状态标签 `_hk_core_state(dd, ma_pos)`：深跌转强（dd≥30% 且站上 20 日线，**红字=机会**）/
深跌未稳（dd≥30% 且破 20 日线）/高位强势（dd<10% 且在上）/高位回落/中位震荡。
**显示顺序固定按 config**（一眼看到腾讯阿里），不按涨幅排；第 5 位补一只「深跌转强」的机会票。

② 新闻异动 `_hk_core_news(n=3)`：复用情报哨兵池（`_intel_pool()` 合并内存快照 + `data/intel_state.json`
全量 209 条，按正文前 60 字去重），锚词 `HK_CORE_NEWS_KEYWORDS` 只放公司名 + 港股语境
（阿里/腾讯/小米/美团/京东/网易/百度/快手/中芯/华虹/平头哥/通义/混元/文心/可灵/港股/恒生/南向）。
**坑**：放过「大模型/回购/分拆」这类泛词，捞进「大模型企业探路具身智能」这种无关新闻，已剔除。
另加时间过滤：只留最近两天（`at` 的 MM-DD 字符串比），老新闻挂上来会误读成今天有催化。

③ 独立标的 `config.HK_SOLO` 21 只（A 股买不到）：MiniMax 00100、智谱 02513、地平线 09660、
优必选 09880、速腾聚创 02498、黑芝麻 02533、老铺黄金 06181、泡泡玛特 09992、蜜雪 02097、
古茗 01364、布鲁可 00325、小米、零跑、小鹏、理想、蔚来、阿里、美团、快手、携程、美图。
异动 = **涨幅 ≥ 6% 且成交额 ≥ 0.3 亿**（4% 在普涨日全红，高亮失效）。
首次出现 pct≥8% 且有量时语音播一次（每票每天一次，localStorage `hk_spoken_<date>`）。
「通」标记人工维护，最终以券商实际可买为准（`stock_hk_ggt_components_em` 被东财断连，不能动态取）。

前端：`#ovs-grid` 在消息条下方、指令台之上；轮询 美股 300s / 港股两卡 60s。

## 判决与通道：第二批整改（2026-12-16 收盘后）

上一节记的是诊断；这一节记的是**已经改到代码里**的口径。改完的必要条件是：
`pytest tests -q` 全绿 + 重启工作台 + `/api/pulse` 线上输出核对。诊断细节见
`docs/diagnosis-dispatch-20261216.md` 第 10 节。

| 项 | 落在哪 | 口径（一句话） |
|---|---|---|
| 打板价 | `data_fetcher.fetch_pools` → `pulse.build` | 涨停池补 `price`；`trig` **直接取 price**（不再乘涨幅），`stop_price = trig×0.93` |
| 打分 | `pulse.py` | `20 厚度 / 30 封板质量 / 25 题材 / 15 地位 / 10 消息`；`SCORE_BUY=65` |
| 薄封闸 | `pulse._seal_thickness` | 封单占流通 < 1.0% 不给「可打」（电科芯片 0.64% 就是这么被拦的） |
| 封板通道 | `intel_sentinel.sealed_tick` | 09:25–14:30 每 30s 滚动；盘中额度 4 / 竞价一字额度 2；每票每天一次；占流通 <0.8% 不出单 |
| 追高保护 | `intel_sentinel.chase_guard` | 5 分钟涨 ≥4% 且距当日高点回落 ≥1.5% → 不出单 |
| 题材地位闸 | `intel_sentinel.theme_rank_gate` | 题材内涨停 ≥3 家时只放行涨幅前 3，跟风不追 |
| 闸门分级 | `intel_sentinel.load_gate` | `hard_block` → 加速单停、排队单 `lots=0` 且标题带【闸门·手动确认】 |
| 确认台走弱 | `app._mark_pending_weak` + `_rowBuy` | 现价跌破建议价 2% → 行头红标「📉 已走弱 x%（现价 y）」 |
| 炸板反查 | `zt_events.reconcile` | 每 5 分钟给「封着但事件流零炸板」的票拉分时，连续 ≥2 分钟破板才补记（`src=reconcile`） |

**为什么打板价这一项必须先修**：它空着的时候，确认台上每张单的建议价都是我手写的；
2026-12-16 我把国光电器的跌停价 9.11 当成了涨停价（实际 11.13）。价格字段是链式上游，
空一格，下游的止损、仓位、复盘对账全部失真。

## 卖出也由策略负责（2026-12-16 用户定口径）

**口径原话**：「影子账本卖出结算口径应该是策略给了卖出建议价格结算。我们的策略不能只负责买不负责卖。
如果我哪天按照操作确认台的价格和手数买了，那卖出就是策略提示了。啥时候卖出不是死的，
是需要策略给卖出口径，然后结算的。」

落法（`shadow_book.py`）：

| 隔夜跳空 | 动作 | 策略卖价 | 成交口径 |
|---|---|---|---|
| > +4% | `SELL_HALF` | 开盘价 | 开盘价卖一半，剩一半下一交易日继续由策略出价 |
| 0 ~ +4% | `SELL_ALL` | 开盘价 | 开盘价全卖 |
| 0 ~ −3% | `SELL_LATER` | 回平价（昨收） | 当日最高摸到目标价 → 按目标价；摸不到 → 9:40 时点价（再不行收盘价） |
| < −3% | `SELL_ALL` | 开盘价 | 竞价直接走 |

- `SELL_RULE = "strategy_signal"`：结算价**只认策略给的价格**，不再固定"次日开盘全卖"。
- 策略没给卖点 → `settle()` 不结算，持仓继续 `open`（不替策略拍价）。`settle(force=True)` 才按 T+1 开盘价强清历史遗留。
- 每笔留痕：`signal_px`（策略价）、`exit_px`/`exit_how`（`strategy_price` / `target_hit` / `fallback_0940`）、`legs[]`（分批结算明细）。
- `daily()` 兜底：09:32 那轮没跑到（重启/未启动）→ 收盘后按当日开盘价补出卖点单，避免持仓永远等不到价。
- 工作台「今日卖点」显示**策略价**，`fallback=0940` 的额外标「摸不到按 9:40 时点价」。

## 确认台：整单跳过要收口（2026-12-16 用户报）

两个现象同根：把最后一张单点「不买」后弹窗卡住、再点「买入」报错；以及待确认单文件偶发变成 `items: []`。

- 根因：`/api/confirm/buy` 的 skip 只从 `items` 删项，删空后仍留 `status=pending` 的空文件；
  前端只在写库成功（`db_written`）时才关窗，写库失败/无 session 就既不关窗也不重绘。
- 修法：后端 items 删空 → 写 `status="skipped"` + `all_skipped_at`，文件改名 `.confirmed.json` 收口；
  前端 `items` 为空即关窗并提示写库结果；对旧 DOM 点已删行返回 `kind="stale"`，前端静默刷新不报错。
- 出单侧不受影响：`_append_or_create` 跳过 `.confirmed.json`，新单照常新建文件。
- 2026-12-16 13:10 遗留的那个空 `pending_buy_confirm_盘中_*.json` 已按新口径收口。


## 复盘口径：第四批整改（2026-12-16 盘后）

盘后对今日 recap / market_review / shadow_scorecard 做了自查，发现 7 处问题并逐项修：

1. **打分卡脏样本**（上一批已修）：非交易时段幽灵单已隔离为 `status=invalid`。
2. **焦点池与 hard_block 自相矛盾**：recap 焦点池前加「只是观察池，不是开仓清单」横幅。
3. **缺「照做会怎样」对照**：recap 新增「影子对照」小节（`sec_shadow`），直接读
   `data/shadow_book.json`：已结算胜率/累计盈亏/单笔期望 + 未结算持仓 + 已隔离笔数 + 最差三笔。
4. **焦点池不吃封单厚度**（`review_deep.wind_vane`）：
   - 换手接力改按「封单占流通市值」排序且 `<1%` 不进池（原来只按成交额，电科 0.07%、兆威 0.87% 占位）；
   - 先锋池真正剔除一字板（注释写剔除、代码没剔，09:25 一字板把国光电器挤出池）；
   - 低位首板加同口径薄封闸（二六三 0.97% + 换手 35% 天量不再进池）；
   - `review_gate.build_gate` 落盘 `fund_yi / seal_flow_pct` 并对 relay 做 <1% 兜底剔除。
5. **空间断板漏写**（`market_review.fetch_zt_pool`）：新增昨日涨停池 + 炸板池交叉，
   输出「昨日 N 只 → 今日再封 M 只（晋级率 X%）」与每只高位断板票的 ⚠ 信号
   （中旗新材昨日 2 板、今日摸 3 板后炸开收 +4.01%，此前复盘完全没提）。
6. **盯盘清单模板化买点**：`build_battle_plan._plan` 按 闸门硬阻断 > 个股大面(≤−5%) >
   天量换手(≥25%) > 昨日涨停溢价(<1%) 逐级收口，不再所有票共用「高开 2~5% 可低吸」。
7. **东财接口断连导致好报告被空数据覆盖**：`market_review` 的 curl_cffi 通道固定 HTTP/1.1，
   断连后本进程自动回退原生 requests 并打 WARN（今晚实测 curl_cffi 全挂、原生可用）。
   板块/个股资金流两个接口今晚原生也断连，该两节仍标「数据缺失」，不拿旧数据冒充。

另修：`review_gate._sync_current_copy` 原来只看 asof 是否相同，口径重建后 current 副本不更新，
下游 battle_plan / load_gate 读旧焦点池；改为 asof 相同也比对内容，不同则重写。

涨停梯队 1 板超过 6 只时，其余只列名字，不再悄悄丢弃。

测试：`tests/test_focus_thickness.py`（3 条）、`tests/test_battle_plan.py`（4 条）。


## 数据源断连排查与降级（2026-12-16 晚）

**现象**：`market_review` 三、四节整段「数据缺失：curl (56)/(92)」，工作台板块榜空白。

**排查结论**（`tools/data_source_probe.py` 一条命令可复现，实测 22:22）：

| 数据源 | 结果 | 说明 |
|---|---|---|
| 东财 push2 根路径 `/` | 404 可连 | TCP+TLS 正常，能收到 HTTP 状态码 |
| 东财 push2 `/api/qt/*` | 0 字节断开 | 三个边缘 IP、HTTP/1.1 与 h2、原生/curl/curl_cffi、全浏览器头，结果一致 |
| 东财 push2ex（涨停池） | 200 | 同属东财但不同集群，IPv4 正常、IPv6 断 |
| 东财 datacenter-web / 行情页 | 200 | 正常 |
| 新浪 板块资金 / 行情 | 200 | 可用 |
| 同花顺 行情 / 资金 | 200 | 可用 |
| 腾讯 行情 | 200 | 可用 |

判定：**东财 WAF 对本机公网出口 IP 在 push2 的行情 API 上做了 API 级限流封禁**（盘中高频轮询触发），
不是本地网络、DNS、代理或 TLS 指纹问题。另发现本机 **IPv6 到东财不可用**（TLS 后 0 字节），
而 IPv4 正常 → 全进程强制 AF_INET。

**降级设计（换源必须留痕，不能冒充原口径）**：
- `market_review.fetch_sector_flow`：东财 → 新浪 `MoneyFlow.ssl_bkzj_bk`，报告第三节首行写「> 数据源：新浪（…口径为全单净额，比东财大单口径偏大）」。
- `market_review.fetch_stock_flow`：东财 → 同花顺 `stock_fund_flow_individual`（一次 5000+ 行），第四节同样标注。
- `data_fetcher._fetch_sectors_ths_flow`：工作台板块榜在东财快照不可用时，用同花顺「行业资金」（90 行业、盘中实时刷新）顶上，并置 `degraded=True`；涨速由两次采样差分折算 %/分钟，收盘后置 None（不显示 0.00% 冒充有速度）。
- 两个源都挂时保留 `_error` 降级，绝不编数。

**东财通道顺序也改了**：原生 requests 优先、curl_cffi 只当兜底。curl_cffi 在本机对东财任何域名都是
0.03s 内 curl(92) 立即失败（chrome/chrome110/chrome99/safari/safari17/edge101 六种指纹全挂），
而原生请求打 push2ex / datacenter 正常 —— 说明是 curl_cffi 的 TLS/h2 栈与该机不兼容，不是指纹被识破。
