# Architecture

## 目标

编排层解决“何时运行、依赖什么、失败后如何停住、人工如何补跑”；应用层继续解决“仓位怎么算、
Level-2 成交如何估算”。两个问题不能混在一个巨型 cron runner 中。

## 调用关系

```text
orchestration/serve.py
  └─ Prefect RunnerDeployment (automatic only)
      ├─ automatic_data_sync_flow
      ├─ automatic_live_signal_flow
      ├─ automatic_intraday_event_flow
      └─ automatic_eod_flow

operator CLI
  └─ orchestration/manual.py
      ├─ manual_timing_flow
      ├─ manual_portfolio_stage_flow
      └─ manual_eod_flow

automatic.py + manual.py
  └─ tasks.py (Prefect metadata, zero retry/cache)
      └─ services.py (state contract + application invocation)
          ├─ market_timing.run_timing_position.run
          ├─ get_position.run_intraday_rebalance.run
          ├─ feature_to_signal live runner
          ├─ sync_data scripts
          └─ fake_portfolio application
```

人工和自动 flow 不互相调用。它们唯一共享的是 task/service/application 层，因此调度策略可以不同，
而计算结果不会分叉。

## 日内状态机

```text
0930 portfolio
   │
   ├── 0936 timing triplet
   ▼
0936 portfolio ──locked morning remainder──> 1035 release
   │
   ├── 1310 timing triplet
   ▼
1310 portfolio ──locked afternoon remainder──> 1405 release
```

Timing triplet 是同日期的 CSV、state component 和 audit。任意一个缺失都是 partial/missing，不得让
portfolio 只信单行 CSV。Portfolio state 的 `completed_stages` 必须是五阶段的严格前缀。

## 时间模型

Prefect 负责按分钟触发。`0936` deployment 在 09:34 触发，application 只在需要时等待固定窗口
09:35:30 结束及 flush delay；`1310` 同理。发生 Prefect/主机延迟时，application 从追加式 MDL 文件
读取固定历史窗口，因此结果的行情时间含义不随启动时刻漂移。

自动 Flow 使用 Prefect `scheduled_start_time` 绑定原计划交易日，绝不把停机期间排队的昨天事件
套到今天。每个日内事件还有执行窗口末端 deadline：`0930/0930_sync` 为 09:30、`0936` 为
10:35、`1035` 为 11:30、`1310` 为 14:05、`1405` 为 14:55。窗口内延迟的择时仍回读固定历史片；
超过窗口只能人工恢复，并先核对是否已有真实订单或成交。

## 故障与幂等

| 状态 | 行为 |
|---|---|
| 完整 state + 四个 public artifact | 返回 already-completed/no-op，可再次校验或显式同步 |
| public artifact 存在但 state 未提交 | 停止，人工检查，不 retry、不删除 |
| timing CSV/state/audit 不完整 | 停止，不运行对应 portfolio |
| completed stage 不是严格前缀 | 停止，禁止跳阶段 |
| Prefect task 进程异常 | Flow 失败并保留现场，task 不自动重试 |
| 同日期另一个人工/自动进程运行 | 非阻塞 date lock 失败，后启动者停止 |

Prefect deployment concurrency limit 解决同一 deployment 重入；文件锁解决人工和不同 deployment
之间的交叉并发；应用 state 解决重启后的持久幂等。三层都需要。

## 直接仓位码

`position_codes.py` 只解析表达式与 carry 方向，计算本身委托给生产函数：

```text
00+10 (afternoon)
  -> calculate_afternoon_position(config, a_t=10, m_t=00)
  -> raw = component(00) + component(10)
  -> target = raw * afternoon_multiplier
```

脚本不提交 timing triplet，因此可安全用于故障诊断、人工复核或比较配置变化。它不能代替正式
timing 状态，也不会触发 portfolio。

## Level-2 回测边界

Prefect 的 EOD flow 只调用现有 hardened preflight/permission wrapper。`fake_portfolio/level2.py` 和
`accounting.py` 的 event schema、半开窗口、VWAP、回退价格、费用和成本基础逻辑保持原样。人工 EOD
flow 只移除 scheduled wrapper 的 20:30 clock gate，以便显式历史回填；它不更改回测公式。

## Broker boundary

`rebalance_plan/*_orders.csv` 是计划文件，不是委托回报。当前 state 仍假设先前计划全部成交。没有
成交反馈时，不得把后续阶段描述为与真实账户已对账；所有 flow 的职责边界止于文件生成和同步。
