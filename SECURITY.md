# 安全说明

## 这个项目默认不安全，是有意的

工作台是一个**本机工具**：无账号体系、无权限模型，接口能读模拟盘账本、能触发"确认买入/卖出"。
所以默认 `WORKBENCH_HOST=127.0.0.1`，只有本机能访问。

**不要把默认配置直接暴露到公网。** 要公开访问，先打开只读模式：

```bash
# config/local.env
PUBLIC_MODE=1
WORKBENCH_HOST=0.0.0.0
```

`PUBLIC_MODE=1` 会：放行所有只读 GET；拒绝一切非 GET；拒绝 `/api/confirm/*`、
`/api/portfolio`、`/api/watchlist`、`/api/review_deep` 等会改状态的接口；
拒绝带 `archive/force/apply/sell/buy` 等写参数的请求。详见 `app.py` 的 `_public_readonly_block()`。

## 访问密钥

非本机访问（手机 / 局域网）默认需要密钥：首次访问 `http://<ip>:8765/?k=<key>`，
之后种 30 天 cookie。密钥自动生成在 `data/access_key.json`，也可用 `WORKBENCH_KEY` 指定。

- `data/access_key.json` **已 gitignore**，不要提交、不要贴到截图里
- 公网部署请配合 HTTPS（Cloudflare Tunnel / nginx + certbot），否则 cookie 与密钥是明文过网

## 报告漏洞

请用仓库的 **GitHub Security Advisory**（Security → Report a vulnerability）私下报告，
不要开公开 issue。请附：复现步骤、影响范围、你的环境（OS / Python 版本）。

我会在确认后修复并在 CHANGELOG 里致谢（除非你要求匿名）。

## 不在范围内

- 你本机的 `config/local.env`、`config/secrets.env`、`reports/` 内容泄露（这些本来就不该进版本控制）
- 行情数据源本身的错误与延迟
- 你自行关闭 `PUBLIC_MODE` 后被人写入账本
