# 参与贡献

这个项目按"**每台机器一份独立实例**"设计：代码共享，数据不共享。
所以你 fork 之后随便改、随便跑，**不会影响任何人**——包括上游维护者。

## 一分钟上手

```bash
git clone <你 fork 后的地址>
cd market-monitor
scripts/bootstrap.sh --install     # 建 .venv、装依赖、生成 config/local.env
scripts/install_launchd.sh         # macOS：装定时任务 + 工作台
zsh scripts/status.sh              # 体检
```

只想看界面、不要定时任务：`scripts/install_launchd.sh --jobs flask`。

## 分支与 PR

1. 从 `main` 切一个分支：`git switch -c feat/your-thing`
2. 改代码，跑测试：
   ```bash
   .venv/bin/python3 -m pytest tests -q
   ```
3. 推到你自己的 fork，向上游开 PR。**不要**直接往上游 `main` 推。

## 三条硬约束（PR 会被按这个看）

1. **运行时状态不进 git。** `reports/`、`data/` 里的缓存与账本、`config/local.env`、
   `config/secrets.env`、`.venv/` 全部 gitignore。新增这类文件时记得同步 `.gitignore`。
   判据：**"只属于我这台机器的东西"就不该进版本控制。**
2. **路径不得写死用户目录。** 一律 `<仓库根>/...` 推导（`Path(__file__).resolve()` /
   `${0:A:h}`），需要覆盖时读环境变量（`REPORTS_DIR`、`MARKET_PY`、`WORKBENCH_PORT`…）。
   PR 里出现 `/Users/xxx`、`C:\Users\xxx` 会被要求改。
3. **密钥只在 `config/secrets.env`。** 代码、文档、示例里一律不出现真实 token / key / 账号。
   `config/*.example` 里只能是占位符。

## 代码风格

- Python：不引入重量级框架，`pytest` 能过即可；异常不许静默吞（`except: pass` 一律视为 bug，
  至少打印一行带上下文的日志）。
- Shell：仓库里的 `.sh` 都是 **zsh** 脚本（用到 `setopt`、`${0:A:h}`），
  改完用 `zsh -n <file>` 检查，不要用 `bash -n`。
- 新增定时任务：只改 `deploy/launchd/schedule.tsv`（唯一事实源），不要手写 plist。

## 提 PR 前自查

- [ ] `pytest tests -q` 全绿
- [ ] 没有新增绝对路径 / 个人标识 / 密钥
- [ ] 没有把 `reports/`、`data/*.json` 这类运行时文件带进提交
- [ ] 改了行为的话，`docs/` 里对应文档同步更新

## 数据来源

行情来自公开接口（akshare / 腾讯 / 东财），按你的出口 IP 限流。
请勿把抓取频率调到会被封的程度，也不要把本项目的实例当成商业数据源转售。
