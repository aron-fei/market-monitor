# 把工作台部署到公网

目标：让别人点开一个链接就能看到行情台和日报，**但碰不到你的账本，也改不了任何状态**。

## 0. 先想清楚：你想公开的是什么

| 选择 | 公开内容 | 风险 | 适合 |
| --- | --- | --- | --- |
| **A. 只读演示实例**（本文主推） | 行情、板块、涨停池、历史日报 | 低 | "让更多人看到" |
| B. 静态日报站 | 只发 `reports/*.html` | 最低 | 只想公开结论，不想公开实时数据 |
| C. 完整实例 + 登录 | 全部功能 | 高（要自己做鉴权、审计、限流） | 少数人协作 |

下面的步骤都是 **A**。

## 1. 唯一的硬开关

```bash
# config/local.env
PUBLIC_MODE=1                 # 只读：拒绝一切写操作（POST / 带写参数的 GET）
WORKBENCH_HOST=127.0.0.1      # 仍然只绑回环，由隧道/反代对外
WORKBENCH_PORT=8765
```

`PUBLIC_MODE=1` 生效后：

- `POST /api/confirm/buy`、`/api/confirm/sell`、`/api/portfolio`、`/api/watchlist` → **403**
- `GET /api/review_deep?archive=1`、`?force=1` 等带写参数的请求 → **403**
- 其余只读页面与接口正常，且不再要求访问密钥（公开可见）

验证（在服务器本机）：

```bash
curl -s -o /dev/null -w "首页 %{http_code}\n" http://127.0.0.1:8765/
curl -s -o /dev/null -w "写接口 %{http_code}\n" -X POST http://127.0.0.1:8765/api/confirm/buy
# 期望：首页 302/200，写接口 403
```

## 2. 方案 A：Cloudflare Tunnel（推荐，家里 Mac 就行）

不用公网 IP、不用开路由端口、自带 HTTPS 和 CDN。

```bash
brew install cloudflared
cloudflared tunnel login                     # 浏览器授权你的域名
cloudflared tunnel create market-monitor
cloudflared tunnel route dns market-monitor demo.你的域名.com

# 指向本机工作台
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

关键点：`WORKBENCH_HOST` 保持 `127.0.0.1`，**不要**为了隧道改成 `0.0.0.0` ——
隧道本身就在本机，改成 `0.0.0.0` 等于额外对局域网敞开。

想只让特定的人看：在 Cloudflare Zero Trust 给这个域名加 **Access** 策略（邮箱 / OTP），
相当于免费的身份认证层，比自己在应用里做登录可靠。

## 3. 方案 B：自有 VPS + nginx

一台 2C2G 的 Linux 就够跑工作台（内存 1–1.5G，主要吃在 pandas 与行情缓存）。

```bash
# 服务器上
git clone <仓库> && cd market-monitor
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r market-advisor/scripts/requirements.txt
cp config/local.env.example config/local.env      # 填 PUBLIC_MODE=1 / MARKET_PY / WORKBENCH_PORT
```

systemd 服务（Linux 没有 launchd）：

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

```bash
sudo systemctl enable --now market-monitor
```

nginx 反代 + 证书：

```nginx
server {
  listen 443 ssl http2;
  server_name demo.你的域名.com;
  ssl_certificate     /etc/letsencrypt/live/demo.你的域名.com/fullchain.pem;
  ssl_certificate_key /etc/letsencrypt/live/demo.你的域名.com/privkey.pem;

  location / {
    proxy_pass http://127.0.0.1:8765;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_read_timeout 120s;
  }
}
```

证书用 `certbot --nginx -d demo.你的域名.com` 一条命令搞定。

> 注意：VPS 上是 Linux，`deploy/launchd/` 与 `scripts/install_launchd.sh` 用不了。
> 需要定时生成日报时，用 cron 调同一批入口脚本即可：
> `40 14 * * 1-5 cd /opt/market-monitor && market-advisor/scripts/run_slot.sh 14:40`

## 4. 公开前检查清单

- [ ] `PUBLIC_MODE=1`，且 `curl -X POST` 写接口返回 403
- [ ] `WORKBENCH_HOST` 仍是 `127.0.0.1`（除纯内网场景）
- [ ] 全站 HTTPS（否则密钥 cookie 明文过网）
- [ ] `data/access_key.json`、`config/secrets.env`、`reports/` 都不在任何公开位置
- [ ] 页面上写清"仅个人研究、非投资建议"（`LICENSE` 里已含免责声明）
- [ ] 服务器时间同步（`timedatectl`），否则定时任务与"今天"判断会错位
- [ ] 有日志滚动：`scripts/rotate_logs.sh --apply`

## 5. 公开之后要盯什么

- **流量**：只读实例被人刷会拖慢行情抓取线程，必要时在 Cloudflare 侧加 Rate Limiting
- **数据源**：akshare 打的是公开接口，出口 IP 被限流时页面会显示"数据缺失"而不是崩溃（fail-open 设计）
- **成本**：Cloudflare Tunnel 免费；VPS 按 2C2G 量级，约每月几十元
- **内容合规**：公开页面加上"数据来源公开接口、仅供研究"，不要做成"荐股"形态
