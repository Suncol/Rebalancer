# Prefect production deployment

Prefect 是本仓库唯一的主调度器。旧 cron/systemd 文件只保留为审计和显式回滚材料；启用 Prefect
前必须移除/停用旧 managed crontab 和旧 timers，避免双跑。

## 1. 建立环境

```bash
cd /home/sunc/code/Rebalancer
uv sync --extra dev --frozen
```

## 2. 配置本地 Prefect API

示例 unit 使用：

```text
PREFECT_HOME=/home/sunc/code/Rebalancer/.prefect-runtime
PREFECT_API_URL=http://127.0.0.1:4200/api
NO_PROXY=127.0.0.1,localhost
```

`.prefect-runtime/` 已被 gitignore。若使用远端 Prefect Server/Cloud，应在 systemd drop-in 中覆盖
API URL 和认证配置，不要把凭证提交到仓库。

本机存在 HTTP(S) proxy 时必须保留 localhost 的 `NO_PROXY`；否则 Prefect 会把本地 `/health`
请求发给代理，表现为 server 已监听但 Flow 一直卡在启动。示例 server unit 还将 memo store 显式
放在 `.prefect-runtime/` 并关闭匿名 analytics，避免写入其他 home 路径和额外后台数据库竞争。

## 3. 安装 user services

```bash
mkdir -p ~/.config/systemd/user
cp deploy/prefect/rebalancer-prefect-server.service ~/.config/systemd/user/
cp deploy/prefect/rebalancer-prefect-runner.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now rebalancer-prefect-server.service
systemctl --user enable --now rebalancer-prefect-runner.service
```

服务器监听 `127.0.0.1:4200`，不会默认暴露到外网。需要跨主机访问时，应通过受控反向代理、TLS
和认证完成，不要把 host 改成 `0.0.0.0` 后裸露服务。

## 4. 核验

```bash
systemctl --user status rebalancer-prefect-server.service
systemctl --user status rebalancer-prefect-runner.service
journalctl --user -u rebalancer-prefect-runner.service -n 200 --no-pager

PREFECT_HOME=/home/sunc/code/Rebalancer/.prefect-runtime \
PREFECT_API_URL=http://127.0.0.1:4200/api \
uv run prefect deployment ls
```

应看到 14 个 automatic deployment。任何名称含 `manual` 的 flow 都不应被部署。

## 5. 调度表

| 时间（Asia/Shanghai） | Deployment |
|---|---|
| 03:50 daily | training data sync |
| 04:00 daily | preliminary live signal (`0400`) |
| 09:00 daily | training data sync + market-timing reference sync |
| 09:05 daily | final live signal (`0910`) |
| 09:20 weekday | canonical signal sync |
| 09:25 weekday | `0930` portfolio planning |
| 09:29 weekday | `0930` target sync |
| 09:34 weekday | fixed-window `0936` timing + portfolio |
| 10:35 weekday | `1035` release |
| 13:00 daily | noon reference/signal sync |
| 13:08 weekday | fixed-window `1310` timing + portfolio |
| 14:04 weekday | `1405` early publication |
| 20:30 weekday | Level-2 fake portfolio EOD |

每个应用仍会执行 XSHG session check，因此交易所假日是成功 no-op。

## 6. 故障恢复

不要从 Prefect UI 对失败的写入 task 直接点 retry。先检查 target、sellable、orders、audit、portfolio
state 和 timing triplet，再使用 `rebalancer-manual` 的显式日期入口。人工 flow 不在 deployment 中，
也不会默认同步下游。

Prefect 只编排文件生成；未发送券商订单。
