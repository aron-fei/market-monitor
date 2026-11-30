# 把工作台部署到公网

目标：别人点开链接能看到行情台，**但要先登录**；碰不到你的账本，也改不了任何状态。

当前选型：**完整台 + 登录**（下表 C）。A 只读演示作为备选保留在文末 —— 如果你哪天
只想"给看不给动"，切一个环境变量就行。

## 0. 三种形态，先认清代价

| 形态 | 公开内容 | 谁都能看 | 风险 | 适合 |
| --- | --- | --- | --- | --- |
| A. 只读演示 | 行情、板块、涨停池、历史日报 | 是 | 低 | 只想让人看数据 |
| B. 静态日报 | 只发 `reports/*.html` | 是 | 最低 | 连后端都不想暴露 |
| **C. 完整台 + 登录**（当前） | 全部功能，登录后可用 | 否 | 中 | 自己在外网用、少数人协作 |

C 的风险不在"能不能进来"，而在"进来的人能干什么"：登录后就是**完整的操作台**，
包括确认买卖、跑复盘、改自选。所以本页面的所有步骤都围绕三件事：
**口令够强、传输够密、入口够窄**。

## 1. 开登录（三步）

### 1.1 生成口令

```bash
python3 scripts/set_workbench_password.py            # 交互输入，不回显、不进 history
# 想换用户名： python3 scripts/set_workbench_password.py --user felix
# 只看状态：   python3 scripts/set_workbench_password.py --check
```

它会往 `config/secrets.env`（权限 600、不入库）写两行：

```
WORKBENCH_USER=admin
WORKBENCH_PASSWORD_HASH=pbkdf2_sha256$260000$<盐>$<摘要>
```

口令本身不落盘。哈希是 PBKDF2-HMAC-SHA256 26 万轮，**口令请至少 12 位**，
别用生日、股票代码、`admin123` 这类。

> 换口令 = 旧会话立刻全废（会话签名密钥由口令哈希派生，这是故意的）。

### 1.2 打开监听

```bash
# config/local.env
WORKBENCH_HOST=127.0.0.1      # 保持回环，由隧道/反代对外（别图省事写 0.0.0.0）
WORKBENCH_PORT=8765
```

### 1.3 重启 + 自测

```bash
launchctl kickstart -k gui/$(id -u)/com.marketmonitor.flask     # macOS
# systemctl restart market-monitor                              # Linux

B=http://127.0.0.1:8765
# 本机直连不需要登录（运维不受影响）
curl -s -o /dev/null -w "本机 %{http_code}\n" $B/login
# 模拟"从隧道来的公网访客"（带代理头即视为远端）
curl -s -o /dev/null -w "公网首页 %{http_code} → %{redirect_url}\n" -H 'CF-Connecting-IP: 203.0.113.9' $B/
curl -s -o /dev/null -w "公网接口 %{http_code}\n" -H 'X-Forwarded-For: 203.0.113.9' $B/api/dashboard
# 期望：本机 200；公网首页 302 跳 /login；公网接口 401
```

退出登录有两处入口：页面右上角（若模板里放了按钮）或直接访问 `/logout`，
接口侧是 `POST /api/logout`。

### 1.4 为什么"带代理头就一律当公网"

隧道和反代都是从 `127.0.0.1` 连进来的，`remote_addr` 全是 127.0.0.1。
如果只认 `remote_addr` 判回环，等于**把整个互联网当成本机直连放行** —— 这是这类
部署最典型的一个洞。本项目因此在 `workbench_auth.client_ip()` 里定死规则：

> 只要请求带了 `CF-Connecting-IP` / `X-Forwarded-For` / `X-Real-IP` 中任意一个，
> 就按远端处理，客户端 IP 取头里第一个。

伪造这些头只会让自己更严格（被要求登录），绕不过去。

## 2. 方案 C-1：Cloudflare Tunnel（推荐，家里 Mac 就够）

不用公网 IP、不用开路由端口、自带 HTTPS 和 CDN。

```bash
brew install cloudflared
cloudflared tunnel login                     # 浏览器授权你的域名
cloudflared tunnel create market-monitor
cloudflared tunnel route dns market-monitor demo.你的域名.com

cat > ~/.cloudflared/config.yml <<'EOF'
tunnel: market-monitor
credentials-file: /Users/<你>/.cloudflared/<tunnel-id>.json
ingress:
  - hostname: demo.你的域名.com
    service: http://127.0.0.1:8765
  - service: http_status:404
EOF

cloudflared tunnel run market-monitor          # 先手动跑通
sudo cloudflared service install               # 再装成开机自启
```

要点：

- `WORKBENCH_HOST` 保持 `127.0.0.1`，**不要**改成 `0.0.0.0` —— 隧道就在本机，
  改成 0.0.0.0 等于额外对局域网敞开。
- 会话 cookie 会自动带 `Secure`：`workbench_auth.via_https()` 读
  `X-Forwarded-Proto` / `CF-Visitor`，在 HTTPS 后面就加安全标记。
- 想再加一层：Cloudflare Zero Trust → Access → 给这个域名加邮箱一次性验证码策略。
  那样就算口令泄露，陌生人也得先过邮箱验证。应用内登录和专业身份层不冲突，叠着用最稳。

## 3. 方案 C-2：自有 VPS + nginx

一台 2C2G 的 Linux 够跑（内存 1–1.5G，主要吃在 pandas 与行情缓存）。

```bash
git clone <仓库> && cd market-monitor
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r market-advisor/scripts/requirements.txt
cp config/local.env.example config/local.env
python3 scripts/set_workbench_password.py        # 生成登录口令
```

systemd（Linux 没有 launchd）：

```ini
# /etc/systemd/system/market-monitor.service
[Unit]
Description=market-monitor workbench
After=network-online.target

[Service]
User=market
WorkingDirectory=/opt/market-monitor
ExecStart=/opt/market-monitor/.venv/bin/python -u app.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

nginx 反代，**两个头必须给对**：

```nginx
server {
  listen 443 ssl http2;
  server_name demo.你的域名.com;
  ssl_certificate     /etc/letsencrypt/live/demo.你的域名.com/fullchain.pem;
  ssl_certificate_key /etc/letsencrypt/live/demo.你的域名.com/privkey.pem;

  location / {
    proxy_pass http://127.0.0.1:8765;
    proxy_set_header Host              $host;
    proxy_set_header X-Real-IP         $remote_addr;    # 少了这个，所有人会被当成 127.0.0.1
    proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;         # 少了这个，cookie 不会带 Secure
    proxy_read_timeout 120s;
  }
}
```

证书：`certbot --nginx -d demo.你的域名.com`。

> VPS 上是 Linux，`deploy/launchd/` 与 `scripts/install_launchd.sh` 用不了。
> 要定时出日报就用 cron 调同一批入口脚本：
> `40 14 * * 1-5 cd /opt/market-monitor && market-advisor/scripts/run_slot.sh 14:40`

## 4. 公开前检查清单

- [ ] `python3 scripts/set_workbench_password.py --check` 显示"已配置哈希"
- [ ] 公网首页 302 跳 `/login`，公网 `/api/dashboard` 返回 401（第 1.3 节四条命令）
- [ ] 连续输错 5 次口令 → 第 5 次开始 429 并锁定（限速生效）
- [ ] 登录后跨站 `Origin` 的 POST 被 403 拒（CSRF 挡板生效）
- [ ] 全站 HTTPS，地址栏是锁，cookie 在 DevTools 里带 `Secure` + `HttpOnly` + `SameSite=Strict`
- [ ] `config/secrets.env`、`data/access_key.json`、`reports/` 都不在任何公开位置
- [ ] 页面上写清"仅个人研究、非投资建议"（`LICENSE` 已含免责声明）
- [ ] 服务器时间同步（`timedatectl`），否则定时任务与"今天"判断会错位
- [ ] 日志滚动：`scripts/rotate_logs.sh --apply`

## 5. 公开之后要盯什么

- **登录失败日志**：连续 429 说明有人在撞口令 → 立刻换口令（旧会话自动失效）
- **流量**：公开台被人刷会拖慢行情抓取线程，必要时在 Cloudflare/VPS 侧加 Rate Limiting
- **数据源**：akshare 打的是公开接口，出口 IP 被限流时页面显示"数据缺失"而不是崩溃（fail-open）
- **成本**：Cloudflare Tunnel 免费；VPS 按 2C2G 量级，约每月几十元
- **内容合规**：公开页加"数据来源公开接口、仅供研究"，不要做成"荐股"形态

## 6. 已知边界（老实说清楚）

做完上面这些，安全水平是"**单账号口令 + 传输加密 + 登录限速 + CSRF 挡板**"。还没有的：

- **没有多用户**：一个口令一套权限，没有角色区分、没有操作审计表；
- **没有 2FA**：口令泄露就等于失守 → 建议叠 Cloudflare Access（免费）；
- **没有分布式限速**：计数器在进程内存，重启归零；多副本部署时各算各的；
- **登录后可做任何操作**：包括确认买卖。这一步的杀伤力和你本机点一样大，
  所以别把这份口令发给不该动账本的人。

## 7. 备选：A 只读演示（给看不给动）

不想做登录、只想让人看行情？

```bash
# config/local.env
PUBLIC_MODE=1
```

效果：不需要登录，但 `POST` 一律 403，`/api/confirm/*`、`/api/portfolio`、
`/api/watchlist` 等会改状态的路径一律 403，带 `archive/force/apply/write/gen/refresh/
reset/rebuild/sell/buy` 等写参数的 GET 也一律 403。

```bash
curl -s -o /dev/null -w "写接口 %{http_code}\n" -X POST http://127.0.0.1:8765/api/confirm/buy
# 期望 403
```

`PUBLIC_MODE=1` 与登录同时开时，**只读优先**。
