# 日内五阶段实盘运行手册

> 本重构仓库的主调度器是 Prefect，部署与恢复入口见
> `deploy/prefect/README.md`。下文的底层 Python 命令仍是计算事实来源，可用于理解和受控人工
> 补跑；生产环境不要同时启用旧 cron。人工择时优先使用 `rebalancer-manual timing`，它在预定
> 窗口之后会读取固定历史时间片，没有晚到启动限制。

本文说明如何按实盘时钟运行当前日内调仓程序。示例使用：

```text
当前交易日 D：20260811
前一交易日 PREV：20260810
仓库目录：/home/sunc/code/Rebalancer
```

`20260811` 和 `20260810` 的前后交易日关系已经按 XSHG 交易日历核对。
将本文用于其他日期时，必须按交易所日历替换 `D` 和 `PREV`，不能使用简单的自然日减一。

## 1. 当前系统边界

当前代码负责：

- 从当日股票 signal、市场择时结果、行情价格和上一阶段持仓生成目标仓位。
- 生成每阶段的预测可卖数量。
- 生成供外部执行器消费的订单规划 CSV。
- 记录阶段状态、输入来源、计算指标、待退出股票和 warning。

当前代码不负责：

- 向券商柜台发送委托。
- 接收成交、部分成交、废单、撤单或资金回报。
- 根据真实成交结果修正下一阶段起始持仓。
- 决定限价、市价、撤单重报和尾盘未成交处理策略。
- 做交易网关级的最终停牌/涨跌停复核，或检查券商可用资金和券商返回的可卖数量。仓位规划器会在
  `0936/1310` 使用近实时 MDL 状态，但它不是最终下单确认。

当前版本假设每个已发布阶段的订单全部成交。目标仓位和 sellable 文件是这一假设下的计划结果，
不是券商成交回报。在成交反馈接入前，应将本程序用于模拟盘或“计划生成 + 受控外部执行”；
若订单没有按规划完全成交，后续阶段的起始持仓就可能与真实账户不一致。

## 2. 每日阶段顺序

程序本身不会等待下一个时间点。生产调度器必须分别调用以下阶段：

| 建议触发时间 | 计算命令 | 订单执行窗口 | 主要内容 |
|---|---|---|---|
| 09:30 前完成 | `get_position 0930` | 09:30-09:36 | 按前高 4% 买入上限恢复至前日下午 `raw_position` |
| 09:29 | `0930 target sync` | 无 | 校验 `0930` 已完整提交后，将公开 target CSV 同步到下游 |
| 09:34 Prefect 触发，固定片至 09:35:30 | `market_timing 0936` | 无 | 生成上午择时目标仓位；晚到可回读 |
| 上午择时成功后 | `get_position 0936` | 09:36-10:35 | 最多执行上午实际净变化的 60%，本阶段替换换手独立上限 2% |
| 10:35 | `get_position 1035` | 10:35-11:30 | 执行上午剩余净变化，本阶段替换换手独立上限 2% |
| 13:08 Prefect 触发，固定片至 13:09:13 | `market_timing 1310` | 无 | 生成下午择时目标仓位；晚到可回读 |
| 下午择时成功后 | `get_position 1310` | 13:10-14:05 | 最多执行下午实际净变化的 50%，本阶段替换换手独立上限 2% |
| 14:04 提前发布 | `get_position 1405` | 14:05-14:55 | 发布下午剩余净变化，本阶段替换换手独立上限 2% |

严格依赖链为：

```text
0930
  -> 0936 timing
  -> 0936 portfolio
  -> 1035
  -> 1310 timing
  -> 1310 portfolio
  -> 1405
```

`0936`、`1035`、`1310`、`1405` 四个阶段分别拥有独立的替换换手上限，每个上限都是配置资本的
2%。净买入阶段限制替换卖出，净卖出阶段限制替换买入；用于改变总仓位的未配对净交易不占该
额度。`1035` 和 `1405` 只发布前一规划阶段锁定的后半段计划，不重新加载行情、股票 signal 或
择时 signal。

可交易性也按“规划时锁定、发布时不重算”处理。`0936` 选定的状态同时约束 `0936/1035`，`1310`
选定的状态同时约束 `1310/1405`：停牌或涨停不买不卖并冻结已有股数；跌停不买，但已有持仓仍可
按优化器原有规则正常卖出，不强平。`sellable_number` 仍只反映 T+1/法定可卖，不因临时状态归零。

自动与人工运行是两个独立入口：

```text
Prefect deployment -> orchestration.automatic
人工显式命令       -> orchestration.manual
两者              -> orchestration.tasks/services -> 同一计算 application
```

人工 flow 不注册到 Prefect deployment，默认不向下游同步公开 target。自动和人工日内运行共享
同一个按交易日的非阻塞锁，因此不能并发修改同一天的 state。所有写入型 Prefect task 都不自动
retry；失败后必须先检查 partial artifact。

择时行情窗口保持固定，不再限制必须在某一秒启动。窗口之后的人工命令直接回读历史 MDL 时间片：

```bash
cd /home/sunc/code/Rebalancer

uv run rebalancer-manual timing --trade-date 20260811 --stage 0936
uv run rebalancer-manual timing --trade-date 20260811 --stage 1310
```

若在固定窗口结束前少量时间启动，只有显式增加 `--wait-for-window` 才等待；不能通过更改窗口为
“当前一分钟”来补跑。

日程切换必须从一个完整交易日的会话边界开始。若当日 state 已按其他阶段窗口提交，不能用新
阶段名续跑、重命名内部计划或直接修改 `completed_stages`；应停止自动链，并基于已核对的真实
持仓和真实择时 carry 处理下一交易日引导。运行器会拒绝混用不同日程的锁定计划。

## 3. 正常交易日前置数据

正常连续运行时，开盘前至少应准备好：

| 数据 | 示例路径 |
|---|---|
| 当日上午股票 signal | `signals/20260811_signal.csv` |
| 当日下午股票 signal | `signals/2026-08-11_signal_noon_type0_basic_risk_control.csv` |
| 前一日最终目标 | `target_position/zzq_portfolio_20260810_1405_1455.csv` |
| 前一日日内状态 | `target_position/intraday/20260810/state.json` |
| 前一日下午择时仓位 | `timing_signals/20260810_1310_timing.csv` |
| 前一日择时状态 | `market_timing/state/20260810.json` |
| 前一日下午择时审计 | `market_timing/output/20260810_1310_timing.json` |
| 前一日行业和昨收快照 | `/home/daily_his/20260810/tonglian.parquet` |
| 当日上海 MDL 行情 | `/home/sunc/L2Flow/MDL/msg_backup/20260811/mdl_4_4_0.csv` |
| 当日深圳 MDL 行情 | `/home/sunc/L2Flow/MDL/msg_backup/20260811/mdl_6_28_0.csv` |
| 当日上海涨跌停静态定义 | `/home/sunc/L2Flow/MDL/msg_backup/20260811/mdl_4_23_0.csv` |
| 上午择时参考排名 | `market_timing/2026-08-07_signal_close_t5_remove_tui.csv` |
| 下午择时参考排名及价格 | `market_timing/2026-08-10_signal_noon_type0_basic_risk_control.csv` |

其中当日下午股票 signal 通常在午间生成，不要求开盘前存在，但必须在 `1310 portfolio`
之前完整落盘。上午择时读取交易日前第二个 XSHG 交易日的收盘排名作为股票池，并使用交易日
当日 MDL `PreCloPrice` 作为收益率分母；下午择时读取前一 XSHG 交易日的午盘排名及
`close_price`，该价格表示参考日早盘结束时价格。两个参考文件日期都必须按交易所日历推导，
不能按自然日减一天或两天。以示例交易日 `20260811` 为例，上午参考日是 `20260807`，下午
参考日是 `20260810`。

前一日 `target_position/intraday/20260810/state.json` 必须显示五个阶段均已提交。若存在前一日
`1405` 目标但没有对应的完整状态，程序会停止，避免把未提交的文件误认为正式隔夜仓位。

## 4. 开盘前检查示例

下面的 `test -f` 只检查文件是否存在，不检查内容是否完整，也不能确认正在写入的 MDL 文件已经
刷新到指定行情窗口。

```bash
cd /home/sunc/code/Rebalancer

TRADE_DATE=20260811
PREVIOUS_DATE=20260810
MORNING_REFERENCE_DATE=2026-08-07

test -x .venv/bin/python
test -f get_position/config.json
test -f "signals/${TRADE_DATE}_signal.csv"
test -f signals/2026-08-11_signal_noon_type0_basic_risk_control.csv

test -f "target_position/zzq_portfolio_${PREVIOUS_DATE}_1405_1455.csv"
test -f "target_position/intraday/${PREVIOUS_DATE}/state.json"

test -f "timing_signals/${PREVIOUS_DATE}_1310_timing.csv"
test -f "market_timing/state/${PREVIOUS_DATE}.json"
test -f "market_timing/output/${PREVIOUS_DATE}_1310_timing.json"

test -f "/home/daily_his/${PREVIOUS_DATE}/tonglian.parquet"
test -f "/home/sunc/L2Flow/MDL/msg_backup/${TRADE_DATE}/mdl_4_4_0.csv"
test -f "/home/sunc/L2Flow/MDL/msg_backup/${TRADE_DATE}/mdl_4_23_0.csv"
test -f "/home/sunc/L2Flow/MDL/msg_backup/${TRADE_DATE}/mdl_6_28_0.csv"

test -f "market_timing/${MORNING_REFERENCE_DATE}_signal_close_t5_remove_tui.csv"
test -f market_timing/2026-08-10_signal_noon_type0_basic_risk_control.csv
```

这些命令成功时没有输出，退出码为 `0`。作为当前价格源所需的 `4.4/6.28`、择时、持仓或 signal
检查失败时，不应继续相应阶段。`4.23` 只提供沪市涨跌停静态值；它缺失时程序会对受影响 symbol
跳过涨跌停约束并告警，而不是把缺失误判为正常或阻断其他市场，但值班人员仍应调查数据源。

## 5. 正常交易日运行示例

### 5.1 09:30-09:36 开盘恢复

目标和订单文件必须在 09:30 前完成，外部执行器从 09:30 开始执行，并应在 09:36 达到目标。
当前 MDL provider 需要等待开盘行情，无法满足这个提前量；开盘前规划应显式使用前一交易日
参考收盘价。文件名中的 `0930_0936` 是执行开始和期望达到目标的时间，不是计算时间。

```bash
cd /home/sunc/code/Rebalancer

.venv/bin/python -m get_position.run_intraday_rebalance \
  --config get_position/config.json \
  --trade-date 20260811 \
  --stage 0930 \
  --price-mode reference_close
```

正常输出示例：

```text
[done] trade_date=20260811 stage=0930 status=ok
```

这一阶段：

- 默认读取前一交易日已提交的 `1405` 目标仓位。
- 将隔夜持仓全部初始化为可卖。
- 读取前一交易日 `1310` 择时结果中的 `raw_position`。
- 使用当日 `signals/20260811_signal.csv` 规划买入。
- 买入金额最多为 `account_nominal_value_peak` 的 4%；额度外及额度内因交易约束未完成的目标缺口只写入当日 state 供审计，不作为后续阶段的额外买入额度。
- 不进行股票替换换手；若当前估值已高于恢复目标，则按最差排名优先卖出可执行的超额仓位，不配对买入。
- 单只证券仓位上限只限制新增买入；隔夜持仓因参考昨收上涨而超过上限时，`0930` 保留原股数且不再加仓。
- 后续日内阶段同样不因单票超过该阈值而强制卖出；该阈值只将该股票的新增买入空间置为零。
- 本轮起始时尚未达到 0.5% 的股票，主动买入后市值可以等于但不得超过配置资本的 0.5%。
- 将 `0930` 新买股份记录为当日 T+1 锁定。

外部执行器应在 `09:30-09:36` 消费：

```text
rebalance_plan/zzq_portfolio_20260811_0930_0936_orders.csv
```

自动调度在 09:25 生成并提交本地 `0930` 产物，在 09:29 由独立事件校验 state、target、sellable、
audit 和 orders 均完整后，仅将公开 target CSV 同步到 `/home/daily_check/`。其他阶段仍在本地提交
成功后立即同步公开 target CSV。

### 5.2 上午固定时间片择时

上午始终采样 `[09:34:30.000, 09:35:30.000)`，不以实际进程启动时刻重新定义窗口。Prefect 在
09:34 触发并使用 `--wait-for-window` 等待固定时间片结束及短暂落盘缓冲；如果调度故障后晚到，
人工入口直接读取追加式 MDL 历史文件中的同一时间片，不等待也不改读当前一分钟。
参考股票池来自交易日前第二个 XSHG 交易日的
`signal_close_t5_remove_tui.csv`；例如 `20260811` 使用 `2026-08-07` 的文件。该文件只决定前
391 只股票及排名，上午收益率分母不使用其中的 `close_price`，而是强制使用当日 MDL
`PreCloPrice`。

```bash
cd /home/sunc/code/Rebalancer

.venv/bin/python -m market_timing.run_timing_position \
  --trade-date 20260811 \
  --stage 0936 \
  --position-config get_position/config.json
```

成功后应生成：

```text
timing_signals/20260811_0936_timing.csv
market_timing/state/20260811.json
market_timing/output/20260811_0936_timing.json
```

命令打印的 `signal_code`、`combined_state` 和 `target_exposure` 都由当日数据计算。不要把文档、
测试或历史运行中的示例数值作为当天输入。

上午收益率分母必须是采样窗口内唯一且为正数的当日 MDL `PreCloPrice`。排名文件中的
`close_price` 即使存在也不参与上午收益率计算；MDL 昨收缺失、非正或同一标的出现不一致候选时
停止，不回退 CSV。
参考成分在窗口内完全没有行情观测，或虽有观测但没有正数 `LastPrice` 时，从当次横截面平均
收益率中剔除；正数样本数低于 `--min-samples-per-symbol` 的标的也剔除。timing audit 分别记录
三类剔除数量和代码，剩余成分继续等权计算。有效标的数必须达到参考池的 80%，对应
`--min-valid-symbol-ratio 0.8`；恰好 80% 允许计算，低于 80% 时阶段停止且不发布结果。
单行 `LastPrice` 为空、乱码、`NaN`、`inf` 或其他无法转换为有限 `Decimal` 的文本时，仅拒绝
该行情行，同一标的的其他有效行继续参与计算；如果该标的所有匹配行都因此被拒绝，则归入
`no_valid_price`。MDL source audit 的 `rejected_last_price_rows` 和
`rejected_last_price_symbols` 记录这类输入。有限的零或负数仍按非正价格样本剔除。

### 5.3 09:36 上午第一段调仓

只有 `0936 timing` 成功后才能运行：

```bash
cd /home/sunc/code/Rebalancer

.venv/bin/python -m get_position.run_intraday_rebalance \
  --config get_position/config.json \
  --trade-date 20260811 \
  --stage 0936 \
  --price-mode current
```

外部执行器应在 `09:36-10:35` 消费：

```text
rebalance_plan/zzq_portfolio_20260811_0936_1035_orders.csv
```

这一阶段从假设已成交的 `0930` target 开始，按当前价格重新估值，并用最新上午择时结果计算
`11:30` 最终组合。`0930` 未完成缺口不会被读取或额外叠加；价格变化和最新择时结果已经体现在
“当前估值到最终组合”的唯一差额中。最终金额允许落在理论金额上下 `0.5% *
account_nominal_value_peak` 的误差带内；只要误差带可达，就在带内最大化股票 signal，不再继续按
金额误差排序。若误差带不可达，则先最小化金额偏差，再最大化 signal。

选定最终组合后，以其与当前估值的实际差额决定净买入或净卖出方向，`0936` 最多执行该差额的
60%，其余锁定到 `1035`。由于整手和板块最小订单约束，第一阶段可略低于 60%，但不会超过 60%
后再由第二阶段反向修正。两个阶段各有独立的 2% 替换换手上限，并保留个股上限、行业上限和
T+1 约束。

同一次行情选择还会锁定上午两段的可交易性。沪市停牌只看动态 `4.4.InstruStatus=SUSP`，涨跌停
使用 `4.4.LastPrice` 与当日 `4.23.HighLimitPrice/LowLimitPrice`；深市停牌只看动态
`6.28.TradingPhaseCode`（去空格后为 `H0`，或第二位为 `1`），涨跌停使用同一条 `6.28` 的
`LastPrice/HighLimitPrice/LowLimitPrice`。不使用 `4.23.Status` 或 `6.51.SecurityStatus` 判断盘中
停牌。数值以正数 `Decimal` 精确相等判断。

- 停牌、涨停：禁止买卖，已有股数在 `0936/1035` 两段保持不变。
- 跌停：禁止买入；已有持仓若原优化目标需要减仓，仍按 T+1、整手、60/40、方向和换手规则卖出，
  不会被强制清仓。
- 观测相对 09:36 固定截止点超过 300 秒，或市场/symbol/字段缺失：只跳过对应状态约束，并写入
  `tradability_data_partial` warning/audit。

### 5.4 10:35 上午第二段调仓

```bash
cd /home/sunc/code/Rebalancer

.venv/bin/python -m get_position.run_intraday_rebalance \
  --config get_position/config.json \
  --trade-date 20260811 \
  --stage 1035
```

外部执行器应在 `10:35-11:30` 消费：

```text
rebalance_plan/zzq_portfolio_20260811_1035_1130_orders.csv
```

`1035` 不重新计算，也不重读可交易状态，只发布 `0936` 已锁定的上午剩余净变化和第二阶段替换
换手。该阶段自身的替换换手上限仍为配置资本的 2%。即使规划后 MDL 文件缺失或状态变化，发布
内容也不改变；交易网关仍必须在真正下单前做最终校验。

### 5.5 午间准备

午间同步任务必须准备两份用途不同的文件：

```text
signals/2026-08-11_signal_noon_type0_basic_risk_control.csv
market_timing/2026-08-10_signal_noon_type0_basic_risk_control.csv
```

第一份是当日午盘股票排名，供 `get_position 1310` 使用。第二份是前一 XSHG 交易日的午盘排名
及 `close_price`，供 `market_timing 1310` 使用。两者都要求文件名日期和
`_signal_noon_type0_basic_risk_control.csv` 后缀严格匹配；择时文件物理前 391 行必须有有限的
`total rank`；前 391 行的 `close_price` 必须全部有限且为正数，缺失或无效时下午择时停止，不回退
MDL。该价格表示参考日早盘结束时的价格。

### 5.6 下午固定时间片择时

下午始终采样 `[13:08:13.000, 13:09:13.000)`，同样与实际启动时刻解耦。Prefect 在 13:08
触发，时间片结束及短暂落盘缓冲后读取追加式 MDL 文件；晚到人工补算回读同一历史片。
股票池和收益率分母都来自前一 XSHG 交易日的午盘文件；收益率分母只使用其中的 `close_price`，
该值表示参考日早盘结束时的价格。任一前 391 成分的 `close_price` 缺失、非正或无效时停止，
不使用 MDL `PreCloPrice` 回退。

```bash
cd /home/sunc/code/Rebalancer

.venv/bin/python -m market_timing.run_timing_position \
  --trade-date 20260811 \
  --stage 1310 \
  --position-config get_position/config.json \
  --min-valid-symbol-ratio 0.8
```

成功后应生成或更新：

```text
timing_signals/20260811_1310_timing.csv
market_timing/state/20260811.json
market_timing/output/20260811_1310_timing.json
```

### 5.7 13:10 下午第一段调仓

只有 `1310 timing` 成功后才能运行：

```bash
cd /home/sunc/code/Rebalancer

.venv/bin/python -m get_position.run_intraday_rebalance \
  --config get_position/config.json \
  --trade-date 20260811 \
  --stage 1310 \
  --price-mode current
```

外部执行器应在 `13:10-14:05` 消费：

```text
rebalance_plan/zzq_portfolio_20260811_1310_1405_orders.csv
```

这一阶段从 `1035_1130_sellable.csv` 开始，保留上午买入股份的 T+1 锁定，并用最新下午择时结果
计算 `14:55` 最终组合。金额目标同样使用相对名义前高的 ±0.5% 误差带，并在可达带内最大化当日
午盘 signal。最终组合与当前估值的实际净差额最多 50% 分到 `1310`，其余分到 `1405`；无论因
下午 `0.9` multiplier 需要加仓还是减仓，都使用同一规则。两个阶段各自拥有独立的 2% 替换换手
上限。减仓阶段的替换买入不得超过扣除该阶段净减仓后剩余的卖出金额，因此不会先过度减仓再在
第二阶段反向买回。程序同时保存 `1405` 所需的剩余规划。

`1310` 按 13:09:10 固定截止点重新选择下午状态，规则与上午相同；该选择同时锁定
`1310/1405`。跌停持仓的卖出仍只是订单规划，可能因封单而无法成交，不能把生成订单解释为已成交。

### 5.8 14:04 提前发布下午第二段调仓

自动调度在 14:04 发布并同步逻辑阶段 `1405`，但阶段名、文件窗口和订单执行时间保持不变。
`1405` 只校验并发布 `1310` 已锁定的后半段规划，不重新读取行情、可交易状态或重新计算。外部执行器必须
等到 14:05 才开始消费订单，不能因为文件提前出现而提前交易。

```bash
cd /home/sunc/code/Rebalancer

.venv/bin/python -m get_position.run_intraday_rebalance \
  --config get_position/config.json \
  --trade-date 20260811 \
  --stage 1405
```

外部执行器应在 `14:05-14:55` 消费：

```text
rebalance_plan/zzq_portfolio_20260811_1405_1455_orders.csv
```

`1405` 发布下午剩余净变化和第二阶段替换换手，本阶段替换换手上限独立为配置资本的 2%。整手
无法精确对半时，无法拆分的净变化会保守留到 `1405`，不会用反向交易修正。已提交的 `1405`
目标是下一交易日 `0930` 默认使用的隔夜持仓来源。

## 6. 首次上线示例

首次上线可能没有前一交易日的日内状态和已提交择时文件。此时必须显式提供真实历史信息，
不能让程序猜测，也不能直接使用格式样例作为真实持仓。

### 6.1 前一日真实持仓文件

假设经过核对的真实前日持仓位于：

```text
/data/live_positions/actual_position_20260810.csv
```

文件格式为：

```csv
symbol,weight,holding_number,date
000001.SZ,0.0048,12000,20260810
600000.SH,0.0037,7400,20260810
```

要求：

- `date` 必须是前一 XSHG 交易日。
- `holding_number` 必须是经过核对的实际股数。
- 股票代码、持仓数量和板块交易单位必须合法。
- 该文件不能只是为了展示格式的样例文件。

### 6.2 首次 09:30

将前一日下午未乘当前 `0.9` multiplier 前的真实目标仓位填入 `PREVIOUS_RAW_EXPOSURE`：

```bash
cd /home/sunc/code/Rebalancer

PREVIOUS_POSITION=/data/live_positions/actual_position_20260810.csv
PREVIOUS_RAW_EXPOSURE=REPLACE_WITH_VERIFIED_VALUE

.venv/bin/python -m get_position.run_intraday_rebalance \
  --config get_position/config.json \
  --trade-date 20260811 \
  --stage 0930 \
  --previous-position "$PREVIOUS_POSITION" \
  --previous-raw-exposure "$PREVIOUS_RAW_EXPOSURE" \
  --price-mode reference_close
```

`PREVIOUS_RAW_EXPOSURE` 必须是 `[0, 1]` 内经过核对的真实值。不能根据示例持仓或当前
`ti_cofig` 的当前 0.9 倍率反推一个未经确认的值。

### 6.3 首次 09:36 择时

如果前一交易日 `market_timing/state/PREV.json` 不存在，还要提供真实的前一日下午择时代码：

```bash
cd /home/sunc/code/Rebalancer

PREVIOUS_AFTERNOON_CODE=REPLACE_WITH_NONE_10_OR_11

.venv/bin/python -m market_timing.run_timing_position \
  --trade-date 20260811 \
  --stage 0936 \
  --previous-afternoon-code "$PREVIOUS_AFTERNOON_CODE" \
  --position-config get_position/config.json
```

允许值只有 `NONE`、`10` 或 `11`。首次状态成功提交后，继续按正常日流程运行 `0936 portfolio`
及后续阶段。从第二个连续交易日起，不再传 `--previous-position`、`--previous-raw-exposure` 或
`--previous-afternoon-code`。

### 6.4 仅从初始化日下午开始记录择时

如果初始化日不执行或不补记当日 `0936`，但需要把当日真实下午择时结果作为下一交易日早盘的
`previous_a_t`，可以在两个行情窗口均完整后执行一次下午单独初始化：

```bash
cd /home/sunc/code/Rebalancer

.venv/bin/python -m market_timing.run_timing_position \
  --trade-date 20260811 \
  --stage 1310 \
  --initialize-afternoon \
  --position-config get_position/config.json
```

该模式只允许在当日择时 state 和所有上午/下午择时产物均不存在时使用。程序会重新读取当日上午
`0936` 的参考排名和 MDL 窗口，计算真实 `m_t`，再结合下午实测 `a_t` 提交规范的 `1310`
CSV、state 和 audit。state 会
标记 `initialization.type=afternoon_only_bootstrap` 和 `published_morning_stage=false`，不会生成或
伪造 `0936` 提交。下一交易日 `0936` 从该 state 的 `carry_forward` 读取前一日下午代码。

此模式用于建立择时 carry，不代表初始化日的任何仓位订单已经执行，也不能在已有当日择时 state
时覆盖使用。

## 7. 每阶段输出

### 7.0 只读仓位码复核

行情或调度故障诊断时，可以直接按组合码复核理论仓位，不写任何实盘状态：

```bash
cd /home/sunc/code/Rebalancer
uv run timing-position-code '00+10' --json
```

脚本从当时的 `market_timing/ti_cofig` 读取各分量，并调用与正式择时相同的
`calculate_morning_position`/`calculate_afternoon_position`。`00+10` 表示下午计算并应用下午
multiplier；`10+00` 表示下一日上午 carry 加上午分量。输出只供核对，不是已提交的 timing
CSV/state/audit，也不会生成 target 或订单。

每个仓位阶段都会按“执行开始时间_期望达到目标时间”发布。具体窗口为：

| 内部阶段 | 文件时间窗 |
|---|---|
| `0930` | `0930_0936` |
| `0936` | `0936_1035` |
| `1035` | `1035_1130` |
| `1310` | `1310_1405` |
| `1405` | `1405_1455` |

公开文件格式为：

```text
target_position/zzq_portfolio_YYYYMMDD_WINDOW.csv
target_position/zzq_portfolio_YYYYMMDD_WINDOW_sellable.csv
target_position/zzq_portfolio_YYYYMMDD_WINDOW_audit.json
rebalance_plan/zzq_portfolio_YYYYMMDD_WINDOW_orders.csv
```

初始化当日的 `target_position/zzq_portfolio_YYYYMMDD.csv` 是特殊 bootstrap 文件，保持
无时间窗后缀，不属于上述五个日内阶段。

内部状态和后半段规划位于：

```text
target_position/intraday/YYYYMMDD/state.json
target_position/intraday/YYYYMMDD/planned_target_STAGE.csv
target_position/intraday/YYYYMMDD/planned_sellable_STAGE.csv
target_position/intraday/YYYYMMDD/planned_orders_STAGE.csv
```

外部执行器应消费当前阶段的 `_orders.csv`，不应从目标仓位差分重新生成另一套数量，除非执行器
已经明确实现了基于真实账户状态的重新对账逻辑。

## 8. 成功状态和 warning

仓位程序成功时打印：

```text
[done] trade_date=20260811 stage=0936 status=ok
```

存在非致命约束时可能打印：

```text
[done] trade_date=20260811 stage=0936 status=ok_with_warnings
[warning] pending_exit: ...
[warning] T+1 locked shares contribute to ...
[warning] target_exposure_unreachable: ...
[warning] target_value_tolerance_unreachable: ...
[warning] opening_restore_buy_shortfall: ...
[warning] tradability_data_partial: ...
[warning] tradability_frozen_holdings: ...
[warning] limit_down_sell_planned: ...
```

主要 warning 含义：

| warning | 含义 | 当前行为 |
|---|---|---|
| `pending_exit` | 最差股票未能在本轮退出完毕 | 保留持仓和明细，后续交易日继续处理 |
| `T+1 locked` | 部分理论卖出被当日买入锁定阻挡 | 按实际可卖金额同步减少匹配买入 |
| `target_exposure_unreachable` | `0930` 卖出全部可执行股份仍无法降至开盘恢复目标 | 保留不可卖仓位并记录开盘目标缺口 |
| `target_value_tolerance_unreachable` | 整手、T+1、每阶段换手或持仓上限使最终金额无法进入 ±0.5% 误差带 | 先选择金额偏差最小的可执行组合，再在相同最小偏差内最大化 signal |
| `opening_restore_buy_shortfall` | 整手、个股或行业上限导致开盘恢复不足 | 保留实际可执行结果并记录缺口 |
| `tradability_data_partial` | 某市场、symbol、字段缺失或状态相对固定截止点超过 300 秒 | 对受影响状态约束 fail-open，记录数量和样例，不把旧状态当作正常或停牌 |
| `tradability_frozen_holdings` | 已有停牌/涨停（或上下限矛盾）持仓无法买卖 | 两段均保持规划时开盘股数；sellable 仍保持 T+1 含义 |
| `limit_down_sell_planned` | 优化器按原目标为跌停持仓生成了卖单 | 不强平；数量仍受全部原约束，且订单可能无法成交 |

这些 warning 按当前需求不阻断阶段。调度器仍应记录并告警给值班人员，尤其是
`target_value_tolerance_unreachable` 和持续多日的 `pending_exit`。

## 9. `1035` 和 `1405` 的内部文件规则

`0936` 会生成 `1035` 的内部 target、sellable 和 orders 规划；`1310` 会生成 `1405` 的对应规划。

按当前要求，`1035` 和 `1405` 不保存或比较这些内部规划文件在规划时的哈希、大小、mtime 或
其他文件身份。文件后来发生有效修改，不会仅因“与规划时不同”而停止发布。

发布阶段仍保留必要的输入校验：

- 文件必须存在。
- 必需字段必须存在。
- 日期和阶段必须正确。
- 持仓、可卖和锁定数量必须是有效整数。
- target 和 sellable 的持仓数量必须一致。
- 订单 symbol 必须合法且唯一，side 只能是 `BUY` 或 `SELL`。
- `order_number` 必须是有限、正整数，并重新执行完整的板块交易单位校验：数量步长、普通 A 股
  最小订单和科创板最小订单均必须满足当前 `trading_units` 配置。
- 从上一已发布规划阶段的 target/sellable 应用锁定 orders 后，必须精确得到锁定 target；卖单不得
  超过该阶段起始可卖数量。
- 按 T+1 规则从上一已发布 sellable 推导的结果必须精确等于锁定 sellable，包括
  `holding_number`、`sellable_number` 和由二者确定的 `locked_number`。

任一内容校验失败都会在写 public target/sellable/orders/audit 和提交 state 之前停止；程序不会
四舍五入、修补或覆盖非法的内部规划文件。格式损坏、非法交易单位或三件套转换不自洽都会失败，
但仍不存在额外的防篡改身份检查。生产环境应通过目录权限和调度账户管理这些内部文件，因为代码
不会替代操作系统访问控制。

## 10. 重跑、并发和故障处理

### 已完整提交的阶段

同一日期、同一阶段已经完整提交后再次调用 Python `run()`，返回的内存审计对象会包含：

```text
invocation_status=no_op_already_completed
```

当前命令行入口不会单独打印该字段，也不会把它写回已有 audit；命令行仍打印普通的 `[done]`，
并可能重复显示原 audit 中已有的 warning。程序不会重新发布订单文件，但外部执行器仍需自行保证
同一个既有订单文件不会被重复下单。

### 阶段顺序错误

例如 `0936` 未完成时直接运行 `1035`，程序会异常退出。后续阶段必须停止，不能跳过依赖阶段。

### 部分文件已经写入

如果出现阶段文件存在、但 `state.json` 没有提交对应阶段的情况，程序会停止并要求检查。此时：

1. 停止该交易日的后续调度。
2. 核对 target、sellable、orders、audit 和 state 的写入情况。
3. 核对外部执行器是否已经提交过任何订单。
4. 在确认账户和文件状态前，不要盲目删除文件或重新运行。

### 并发调用

当前代码没有跨进程锁。同一交易日、同一阶段只能由一个调度进程调用。生产调度必须使用单实例
任务、互斥锁或等价机制，避免两个进程同时通过发布前检查。

### 股票 signal 变化

当天 `0930` 会固定上午股票 signal 文件身份，`0936` 必须继续使用同一份
`signals/YYYYMMDD_signal.csv`。`1310` 会独立固定当日午盘股票 signal 文件身份；`1405` 只发布
已锁定规划，不重新读取 signal。任一阶段使用的文件在读取时发生变化都会停止，不能静默覆盖。

### 开盘恢复与可交易性契约变化

从一个全新交易日的 `0930` 开始，日内 state schema 使用 `version 4`。`0930` 除了提交
`morning_plan_contract`，还提交顶层 `tradability_contract`，固定 300 秒新鲜度策略、停牌/涨跌停
规则、MDL backup root、文件名、filters 和状态/限价字段映射。`0936` 与 `1310` 都会比较当前配置
和已提交契约；任何盘中变化都会停止，不能手工补写 state 绕过。

已有的盘中 v3 交易日不迁移成 v4：不要在 `0930` 之后切换规则。若 v3 日已经由规划阶段锁定了
发布文件，`1035/1405` 仍只按原发布校验继续，不重新优化；新规则应从下一个完整交易日启用。
同一交易日内，`0936` 还会校验 4% 买入上限、金额容差、每阶段换手上限、持仓上限、上午拆分比例
和交易单位。该日完整提交 `1405` 后，下一交易日 `0930` 仍按正常跨日路径读取前一交易日的
`1405_1455` 最终 target。

### 择时数据不一致

`0936` 和 `1310` 仓位阶段会同时校验择时 CSV、择时 state 和择时 audit。日期、阶段、目标仓位、
`raw_position`、multiplier、signal code、combined state 或 mean return 任一不一致都会停止发布。

## 11. 外部执行器必须补齐的控制

当前 `_orders.csv` 包含方向、数量、参考价、名义金额、排名、行业和原因，但它不是可以无条件发送
给券商的完整委托协议。实盘执行器至少应处理：

- 券商登录、会话和交易权限。
- 实时账户持仓、券商可卖数量和可用资金。
- 委托价格、订单类型和价格保护。
- 停牌、涨跌停、退市整理及异常交易状态。
- 部分成交、拒单、撤单、超时和重报。
- 手续费、印花税和资金占用。
- 订单幂等键，防止同一阶段重复下单。
- 阶段结束后的成交对账和真实持仓快照。

在真实成交持仓接入 `1035`、`1310` 和 `1405` 的起始状态之前，执行器必须清楚：本仓位程序仍按
“之前订单全部成交”推进。无法保证这一假设时，不应将后续订单直接用于真实资金账户。

## 12. 值班检查表

### 开盘前

- 确认当天是 XSHG 交易日，并确认前一交易日。
- 确认当日股票 signal 日期和内容正确。
- 确认前一日五阶段状态完整。
- 确认前一日 `1405` 目标和前一日 `1310` 择时提交完整。
- 确认行业快照、参考价和 MDL 路径可读。
- 确认没有同日期的异常残留输出或并发任务。

### 每个阶段后

- 检查进程退出码为 `0`。
- 检查 `run_status` 和所有 warning。
- 检查 target、sellable、orders 和 audit 均已生成。
- 将 orders 文件只交给一个外部执行实例。
- 记录外部订单是否全部成交；未全部成交时停止依赖计划持仓的后续实盘执行。

### 收盘后

- 确认 `1405` 订单执行窗口已经结束。
- 对账券商真实持仓、程序 `1405` 目标和预测 sellable。
- 确认 `target_position/intraday/YYYYMMDD/state.json` 已提交全部五阶段。
- 汇总 `pending_exit`、不可达仓位和未成交订单。
- 保存下一交易日开盘所需的真实隔夜持仓和前日下午择时状态。

## 13. 命令速查

以下只展示调用顺序。每一步仍必须等待相应数据落盘并检查上一条命令的退出码：

```bash
cd /home/sunc/code/Rebalancer

.venv/bin/python -m get_position.run_intraday_rebalance \
  --config get_position/config.json --trade-date 20260811 --stage 0930 \
  --price-mode reference_close

.venv/bin/python -m market_timing.run_timing_position \
  --trade-date 20260811 --stage 0936 \
  --position-config get_position/config.json

.venv/bin/python -m get_position.run_intraday_rebalance \
  --config get_position/config.json --trade-date 20260811 --stage 0936 \
  --price-mode current

.venv/bin/python -m get_position.run_intraday_rebalance \
  --config get_position/config.json --trade-date 20260811 --stage 1035

.venv/bin/python -m market_timing.run_timing_position \
  --trade-date 20260811 --stage 1310 \
  --position-config get_position/config.json

.venv/bin/python -m get_position.run_intraday_rebalance \
  --config get_position/config.json --trade-date 20260811 --stage 1310 \
  --price-mode current

.venv/bin/python -m get_position.run_intraday_rebalance \
  --config get_position/config.json --trade-date 20260811 --stage 1405
```
