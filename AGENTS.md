# AGENTS.md

本文件约束 `/home/sunc/code/Rebalancer` 及其所有子目录中的后续开发。开始任何修改前，先读根
`README.md`、本文件，以及与任务对应的运行手册。

## 事实来源与边界

- 当前仓库是重构后的开发与运行目录；`/home/sunc/code/trading_pipeline` 只用于追溯迁移基线，
  不要把新产物写回源仓库。
- 日内实盘事实来源依次为当前代码、`get_position/config.json`、
  `get_position/LIVE_RUNBOOK.md`。文档、技能摘要或历史示例与当前代码冲突时，以当前代码为准并
  报告冲突。
- 当前阶段名是 `0930 -> 0936 -> 1035 -> 1310 -> 1405`。不要擅自改回其他时间名。
- 本仓库只生成股票 signal、择时仓位、目标持仓、sellable、订单规划和回测结果；没有券商下单
  adapter。不得声称已发送或成交订单。

## 不得在编排重构中修改的逻辑

以下业务文件受 `contracts/protected_logic.sha256` 保护：

- `get_position/intraday_rebalance.py`
- `fake_portfolio/accounting.py`
- `fake_portfolio/level2.py`
- `fake_portfolio/targets.py`
- `fake_portfolio/cost_basis.py`
- `fake_portfolio/configuration.py`

普通调度、CLI、Prefect、部署、日志或文档任务不得修改它们，也不得顺手更新 hash。若用户明确
要求改变交易/回测规则，应把它作为独立业务变更：先写可复现的行为测试，解释资金、T+1、整手、
Level-2 窗口及会计影响，实施后再更新 manifest。绝不能只为让测试通过而改 hash。

以下语义同样必须保持：

- `0936/1035` 的 60/40 净变化拆分、`1310/1405` 的 50/50 拆分；
- 每个日内阶段独立的替换换手上限；
- T+1、科创板最小数量、个股/行业上限、目标金额容差和 warning 语义；
- `1035` 与 `1405` 不比较内部 planned 文件的 hash、size、mtime 或保存时身份；
- fake portfolio 继续按 Level-2 event 的半开时间窗、VWAP/回退规则和成本基础会计运行。

## 分层规则

- `orchestration/automatic.py` 只放 deployment-owned 自动 flow。
- `orchestration/manual.py` 只放 operator-owned 人工/补跑 flow；不要把它注册到
  `orchestration/serve.py`。
- `orchestration/tasks.py` 只做薄 Prefect task wrapper。
- `orchestration/services.py` 管理应用调用、状态校验和外部命令；不得复制 portfolio 或 timing
  数学。
- `get_position/*`、`market_timing/timing_position.py`、`fake_portfolio/*` 是计算/应用层。
- 自动和人工入口必须调用相同 service。修 bug 时修共享 service 或计算核心，不要分别维护两套
  公式。

## Prefect 安全规则

- 会写 state、target、orders、audit、timing signal 或会计输出的 task 必须 `retries=0`、
  `cache_policy=NO_CACHE`、`persist_result=False`。partial write 不能靠自动 retry 修复。
- 同一 deployment concurrency limit 保持 1；所有日内人工/自动写入必须持有
  `logs/prefect/locks/YYYYMMDD.lock`。
- Prefect task 失败后保留现场。不要自动删除、覆盖、reset 或跳过 stage。
- 不要把 planning command 当 dry-run；它会写文件。preflight 必须使用只读 state/artifact 检查。
- 不要让 Prefect cache 决定交易 stage 是否执行；幂等性由业务 state 和完整产物共同决定。
- 更新调度时同步修改 `orchestration/contracts.py`、部署契约测试和相关文档。Prefect cron 只有分钟
  粒度，固定秒级行情窗口由 timing application 等待/回读，不得改成“进程启动后的任意一分钟”。
- 自动 flow 必须从 Prefect `scheduled_start_time` 绑定计划日期并拒绝跨日 stale run；不要用进程
  重启时的当前日期替代排队任务日期。日内自动追赶不得越过各 stage 的执行窗口末端 deadline。

## 择时与人工仓位码

- 上午固定读取 `[09:34:30.000, 09:35:30.000)`，下午固定读取
  `[13:08:13.000, 13:09:13.000)`。
- 窗口结束后可以随时补算，必须回读上述历史时间片；不得使用补跑时的当前分钟。
- 窗口未完成时只有显式 `--wait-for-window` 才允许短暂等待；完整度和 MDL flush 仍必须验证。
- `market_timing/position_codes.py` 必须调用 `calculate_morning_position`/
  `calculate_afternoon_position`，不得另写加法或 multiplier 公式。
- `timing-position-code` 永远保持只读。已有的 `timing-manual-override` 是独立人工发布入口，必须
  强制 reason、原子写入、拒绝覆盖，并保持 CSV/state/audit 一致；不要把参数加回自动 timing CLI。

## 文件与数据安全

- 不提交 `signals/`、`train_data/`、`target_position/`、`rebalance_plan/`、真实 timing CSV、日志、
  Prefect 数据库、Level-2 数据或 recovery archive。
- 不把格式样例当真实持仓，不根据当前 0.8/0.9 multiplier 反推历史 raw exposure，不猜历史择时代码。
- 首日 bootstrap 只接受人工核验的 previous position、raw exposure 和 carry code。
- 外部绝对路径（MDL、daily_his、Level-2、下游同步目录）必须保持配置化；测试一律用临时目录和
  环境变量覆盖，不读写真实生产数据。
- 工作树可能包含用户改动。先看 `git status`，保留不相关改动，不执行 destructive git 命令。

## 开发和验证

环境统一使用 uv：

```bash
uv sync --extra dev
```

常规修改至少运行：

```bash
PREFECT_HOME=/tmp/rebalancer-prefect uv run pytest -q
```

涉及模型包时另运行：

```bash
cd model/feature_to_signal_pipeline
PREFECT_HOME=/tmp/rebalancer-prefect ../../.venv/bin/python -m pytest tests -q
```

涉及 shell 部署/同步时运行对应 unittest/pytest，并用 `bash -n` 检查脚本。涉及 Prefect 时验证：

- `build_deployments()` 能构建 14 个 deployment；
- 所有 schedule timezone 为 `Asia/Shanghai`；
- manual flow 名称未出现在 deployment 集合；
- 写入 task 没有 retry/cache；
- 非交易日 flow 安全 no-op；
- 在允许本地 socket 的环境做一次真实 Prefect ephemeral/server smoke test。

完成前运行保护检查：

```bash
sha256sum -c contracts/protected_logic.sha256
```

如果这个命令因编排改动失败，应撤销对保护文件的修改，而不是更新 manifest。

## 运行交接

报告操作结果时按以下顺序：交易日与前一 XSHG session、操作/阶段、preflight、是否已有提交、
timing triplet、target/sellable/orders/audit/state 路径、run status、warnings、下一允许阶段。未调用
独立券商 adapter 时明确写“未发送券商订单”。
