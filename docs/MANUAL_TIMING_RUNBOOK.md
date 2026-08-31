# 人工择时操作手册与文件清单

本文只说明如何在 `/home/sunc/code/Rebalancer` 中人工生成或复核市场择时，以及一次成功提交应
对应哪些输入、输出和审计文件。日内仓位规划仍按
`0930 -> 0936 -> 1035 -> 1310 -> 1405` 运行；择时阶段只有 `0936` 和 `1310`。

本文中的“人工出择时”分为三种不同操作：

| 目的 | 入口 | 是否读取行情 | 是否提交择时文件 |
|---|---|---:|---:|
| 调度晚到、失败后按原规则补算 | `uv run rebalancer-manual timing` | 是，回读固定 MDL 历史片 | 是 |
| MDL 异常后由操作者明确发布上午代码 | `uv run timing-manual-override` | 否 | 是，仅支持 `0936` |
| 按 `00+10` 等代码复核理论仓位 | `uv run timing-position-code` | 否 | 否，只打印结果 |

完整日内仓位依赖和 portfolio 操作另见 `get_position/LIVE_RUNBOOK.md`；两份文档冲突时，以当前代码
和 `get_position/config.json` 为准。

正常人工补算优先使用 `rebalancer-manual timing`。不要在生产操作中直接调用底层
`market_timing.run_timing_position`：底层命令虽然是计算事实来源，但不会替人工 flow 获取按交易日
的并发锁。

本仓库的择时命令不会生成股票 target、sellable 或 orders，也不会向券商发送委托。执行本文任一
命令后的边界始终是：**未发送券商订单**。

## 1. 不可改变的运行约束

### 1.1 交易日和阶段依赖

- `TRADE_DATE` 必须是 `YYYYMMDD` 格式的 XSHG 交易日。
- 前一交易日和上午参考日必须由 XSHG 日历推导，不能按自然日减一或减二。
- 正常 `0936 timing` 需要前一 XSHG session 的下午 carry；首日没有历史 state 时，只接受人工核验
  的 `NONE`、`10` 或 `11`。
- 正常 `1310 timing` 需要当天已经提交的 `0936 timing`。不能跳过上午择时后直接发布正常下午
  择时。
- `0936/1310 timing` 是同名 portfolio stage 的依赖，但不写入 portfolio
  `completed_stages`。

可用下面的只读命令核对日期。先把占位值替换为真实交易日；占位值本身会使命令失败：

```bash
cd /home/sunc/code/Rebalancer
TRADE_DATE=REPLACE_WITH_YYYYMMDD

uv run python - "$TRADE_DATE" <<'PY'
import sys

import exchange_calendars as xcals
import pandas as pd

calendar = xcals.get_calendar("XSHG")
trade_date = pd.Timestamp(sys.argv[1])
if not calendar.is_session(trade_date):
    raise SystemExit(f"not an XSHG session: {sys.argv[1]}")
previous = calendar.previous_session(trade_date)
morning_reference = calendar.previous_session(previous)
print(f"trade_date={trade_date:%Y%m%d}")
print(f"previous_session={previous:%Y%m%d}")
print(f"morning_reference_session={morning_reference:%Y-%m-%d}")
print(f"afternoon_reference_session={previous:%Y-%m-%d}")
PY
```

### 1.2 固定行情窗口

人工补算只回读下面两个半开历史时间窗，不会改读补跑时的当前一分钟：

| 阶段 | 固定 MDL 时间窗（Asia/Shanghai） | 默认落盘缓冲后的 ready time |
|---|---|---|
| `0936` | `[09:34:30.000, 09:35:30.000)` | `09:35:36` |
| `1310` | `[13:08:13.000, 13:09:13.000)` | `13:09:19` |

- ready time 之后补算，不加 `--wait-for-window`。
- 只在窗口即将结束时才加 `--wait-for-window`；当前代码最多等待 180 秒。
- 离窗口完成还有 180 秒以上时，即使带 `--wait-for-window` 也会拒绝运行。
- 文件存在不代表窗口完整；应用仍会校验窗口、MDL 内容和有效标的覆盖率。

### 1.3 并发和覆盖规则

- 规范人工 flow 和自动 flow 共用 `logs/prefect/locks/YYYYMMDD.lock`，锁为非阻塞；拿不到锁就
  停止，不能并发再起一个进程。
- 一个完整提交由“阶段 CSV + 当日 state + 阶段 audit”三件套共同构成。只出现其中一部分就是
  partial artifact。
- `0936` 上午兼容别名不属于 canonical 三件套；但它若在三件套都不存在时单独存在，也应按异常
  残留停止检查，不能因为它不参与 commit 判定就忽略。
- 每个文件使用原子替换写入，但多个文件不是一个跨文件事务；进程中断后必须保留现场。
- 不得删除、覆盖、改名或手工拼接 CSV/state/audit 来恢复，也不得直接修改 state 跳过阶段。
- 已完整提交的阶段再次通过规范人工 flow 调用时会返回
  `invocation_status=no_op_already_committed`，不会重算或改写。

## 2. 运行环境

在仓库根目录运行，并使用生产 Prefect runner 相同的环境。若当前部署使用本机 Prefect Server，
典型环境如下；远端 Server/Cloud 场景应使用实际受管配置，不要把认证信息写进本文或提交到仓库：

```bash
cd /home/sunc/code/Rebalancer

export PREFECT_HOME=/home/sunc/code/Rebalancer/.prefect-runtime
export PREFECT_API_URL=http://127.0.0.1:4200/api
export NO_PROXY=127.0.0.1,localhost
```

运行前至少确认：

```bash
test -x .venv/bin/python
test -f get_position/config.json
test -f market_timing/ti_cofig
```

如果生产 Prefect Server/runner 本应在线，还要先按 `deploy/prefect/README.md` 检查服务状态。不要
同时启用旧 cron/systemd 和 Prefect deployment。

## 3. 人工补算的输入文件单

下面的路径是默认 `get_position/config.json` 对应的当前配置。外部路径若以后改为其他配置值，
应以当时的代码和配置为准。

### 3.1 两个阶段共用的输入

| 文件 | 用途 | 操作前检查 |
|---|---|---|
| `market_timing/ti_cofig` | 阈值、各代码分量和下午 multiplier | 文件存在；不要临时改参数 |
| `get_position/config.json` | MDL provider、backup root 和字段配置 | 文件存在且为当日批准配置 |
| `/home/sunc/L2Flow/MDL/msg_backup/YYYYMMDD/mdl_4_4_0.csv` | 当日上海 MDL 追加文件 | 可读，且已包含完整固定窗口 |
| `/home/sunc/L2Flow/MDL/msg_backup/YYYYMMDD/mdl_6_28_0.csv` | 当日深圳 MDL 追加文件 | 可读，且已包含完整固定窗口 |

MDL 行中的无效 `LastPrice` 会按规则剔除并写入 audit。有效标的覆盖率必须至少为参考池的 80%；
恰好 80% 可以提交，低于 80% 停止且不应形成完整提交。

### 3.2 `0936` 上午择时输入

| 文件或值 | 默认路径/允许值 | 说明 |
|---|---|---|
| 上午参考排名 | `market_timing/MORNING_REF_signal_close_t5_remove_tui.csv` | `MORNING_REF` 是交易日前第二个 XSHG session，格式为 `YYYY-MM-DD` |
| 前一日 carry state | `market_timing/state/PREV.json` | 必须有合法 `carry_forward.code`：`NONE`、`10` 或 `11` |
| 首日 carry（仅 bootstrap） | `--previous-afternoon-code NONE\|10\|11` | 仅在前一日 state 确实不存在时使用，值必须人工核验，不能猜 |

上午参考文件的物理前 391 行用于选股和排名。上午收益率分母只使用当日 MDL 中唯一、有限且为
正数的 `PreCloPrice`；参考排名 CSV 中即使有 `close_price` 也不参与上午收益率计算，MDL 昨收
缺失或冲突时不回退 CSV。

连续运行日还应把前一日下午的 canonical CSV、state、audit 作为值班完整性检查对象：

```text
timing_signals/PREV_1310_timing.csv
market_timing/state/PREV.json
market_timing/output/PREV_1310_timing.json
```

当前上午计算直接从前一日 state 读取 carry；上面三件套的完整性检查用于防止把不完整历史提交
继续传递到下一交易日。

### 3.3 `1310` 下午择时输入

| 文件 | 默认路径 | 说明 |
|---|---|---|
| 下午参考排名及价格 | `market_timing/PREV-ISO_signal_noon_type0_basic_risk_control.csv` | `PREV-ISO` 是前一 XSHG session，格式为 `YYYY-MM-DD` |
| 当天上午择时 state | `market_timing/state/YYYYMMDD.json` | 必须包含已提交的 `morning` decision/position |
| 当天上午 canonical CSV | `timing_signals/YYYYMMDD_0936_timing.csv` | 应与 state/audit 一致 |
| 当天上午 audit | `market_timing/output/YYYYMMDD_0936_timing.json` | 应为 `run_status=ok` |

下午参考文件物理前 391 行的 `total rank` 必须有限，且每只成分的 `close_price` 必须有限、为正。
下午收益率分母只用这份参考文件中的 `close_price`，不会回退 MDL `PreCloPrice`。

注意：`signals/YYYY-MM-DD_signal_noon_type0_basic_risk_control.csv` 是 `1310 portfolio` 使用的当日
股票 signal，不是 `1310 timing` 的参考文件。两份 noon 文件用途和日期不同，不能互换。

## 4. 按固定 MDL 窗口人工补算

### 4.1 正常补算 `0936`

窗口及落盘缓冲已经完成时：

```bash
cd /home/sunc/code/Rebalancer
TRADE_DATE=REPLACE_WITH_YYYYMMDD

uv run rebalancer-manual timing \
  --trade-date "$TRADE_DATE" \
  --stage 0936
```

只在 ready time 前不超过 180 秒启动时，可显式等待：

```bash
uv run rebalancer-manual timing \
  --trade-date "$TRADE_DATE" \
  --stage 0936 \
  --wait-for-window
```

首次上线且前一交易日 timing state 不存在时，必须使用已经人工核验的 carry：

```bash
TRADE_DATE=REPLACE_WITH_YYYYMMDD
PREVIOUS_AFTERNOON_CODE=REPLACE_WITH_VERIFIED_NONE_10_OR_11

uv run rebalancer-manual timing \
  --trade-date "$TRADE_DATE" \
  --stage 0936 \
  --previous-afternoon-code "$PREVIOUS_AFTERNOON_CODE"
```

如果前一日 state 已存在，命令会拒绝额外传入 bootstrap code。不得从当前 multiplier、样例仓位或
历史 target 反推 carry code。

### 4.2 正常补算 `1310`

只有当天 `0936 timing` 已完整提交后才运行：

```bash
cd /home/sunc/code/Rebalancer
TRADE_DATE=REPLACE_WITH_YYYYMMDD

uv run rebalancer-manual timing \
  --trade-date "$TRADE_DATE" \
  --stage 1310
```

若只是在下午 ready time 前不超过 180 秒启动，才增加 `--wait-for-window`。正常 `1310` 不接受
`--previous-afternoon-code`。

### 4.3 只建立首日下午 carry 的特殊 bootstrap

仅当初始化日不发布 `0936`，但需要把真实的当日下午结果留给下一交易日使用时，才可以在上午和
下午两个固定窗口都完成后运行：

```bash
TRADE_DATE=REPLACE_WITH_YYYYMMDD

uv run rebalancer-manual timing \
  --trade-date "$TRADE_DATE" \
  --stage 1310 \
  --initialize-afternoon
```

这个模式要求当天 timing state、上午/下午 canonical CSV、上午/下午 audit 和上午兼容别名都不
存在。它会回读两个真实 MDL 窗口，计算观察到的上午分量和下午分量，只提交规范的 `1310`
CSV/state/audit，并在 state 中写入：

```text
initialization.type=afternoon_only_bootstrap
initialization.published_morning_stage=false
```

它不会生成或伪造 `0936` 提交，也不表示初始化日执行了任何仓位订单。

## 5. 上午人工仓位码发布

这一入口只用于：MDL 或参考数据异常已经由操作者核查，并且操作者明确批准用 `00` 或 `01` 发布
当日 `0936`。它不是修改自动 timing CLI 的参数，也不能发布 `1310` 的 `10/11` 代码。

运行条件：

- 当天 `market_timing/state/YYYYMMDD.json`、`0936` audit、`0936` canonical CSV 和上午兼容别名
  必须全部不存在；命令拒绝覆盖任一已有文件。
- 必须提供非空、可审计的 `--reason`，写清异常、核查证据和人工决定，不能只写“手工处理”。
- 必须有前一日 carry state；首日缺失时才可另传人工核验的 `NONE/10/11`。
- 该模式不读取 reference signal 或 MDL，`mean_return` 必须为空。

当前 `timing-manual-override` 是独立应用入口，本身不会获取 Prefect 人工 flow 的日期锁。因此实盘
操作必须使用与自动/人工编排相同的文件锁包裹命令，不能照搬不带锁的裸命令：

```bash
(
  set -euo pipefail
  cd /home/sunc/code/Rebalancer

  TRADE_DATE=REPLACE_WITH_YYYYMMDD
  SIGNAL_CODE=REPLACE_WITH_00_OR_01
  REASON=''

  [[ "$TRADE_DATE" =~ ^[0-9]{8}$ ]]
  [[ "$SIGNAL_CODE" =~ ^(00|01)$ ]]
  test -n "$REASON"
  mkdir -p logs/prefect/locks
  flock -n "logs/prefect/locks/${TRADE_DATE}.lock" \
    uv run timing-manual-override \
      --trade-date "$TRADE_DATE" \
      --signal-code "$SIGNAL_CODE" \
      --reason "$REASON"
)
```

首日且前一日 state 不存在时，在同一个受锁的子 shell 中再定义：

```text
PREVIOUS_AFTERNOON_CODE=REPLACE_WITH_VERIFIED_NONE_10_OR_11
```

并把受锁命令最后一段写成：

```bash
  [[ "$PREVIOUS_AFTERNOON_CODE" =~ ^(NONE|10|11)$ ]]
  flock -n "logs/prefect/locks/${TRADE_DATE}.lock" \
    uv run timing-manual-override \
      --trade-date "$TRADE_DATE" \
      --signal-code "$SIGNAL_CODE" \
      --reason "$REASON" \
      --previous-afternoon-code "$PREVIOUS_AFTERNOON_CODE"
```

`PREVIOUS_AFTERNOON_CODE` 只能在人工核验后设置为 `NONE`、`10` 或 `11`。不要先运行裸命令再补拿
锁。

人工码发布后的三件套仍可被 portfolio 的严格 loader 消费，但必须呈现以下审计语义：

```text
input_mode=manual_signal_code
mean_return=null/空
decision.source=manual_operator_override
return_calculation.status=not_used_manual_override
sample_window.status=bypassed_manual_override
manual_override.market_data_used=false
manual_override.reason=<实际原因>
```

当前没有受支持的 `1310` 人工代码发布入口。下午行情异常时必须停止，保留现场并升级处理；不得
手写 `1310` CSV/state/audit，或把 `10/11` 参数加回自动 timing 命令。

## 6. 只读仓位码复核

需要核对某个代码组合映射出的理论仓位时：

```bash
cd /home/sunc/code/Rebalancer
uv run timing-position-code '00+10' --json
```

方向有歧义时显式指定：

```bash
uv run timing-position-code '00+10' --phase afternoon --json
uv run timing-position-code '10+00' --phase morning --json
```

该命令读取当前 `market_timing/ti_cofig`，并调用正式的上午/下午仓位计算函数。它只输出到 stdout，
不会写 timing CSV/state/audit，不会生成 target/sellable/orders，也不能代替一次已提交择时。

## 7. 输出文件单

### 7.1 规范提交文件

| 阶段 | 文件 | 角色 |
|---|---|---|
| `0936` | `timing_signals/YYYYMMDD_0936_timing.csv` | canonical 单行仓位；portfolio 消费的三件套之一 |
| `0936` | `market_timing/state/YYYYMMDD.json` | 创建 `morning` state；三件套之一 |
| `0936` | `market_timing/output/YYYYMMDD_0936_timing.json` | 上午来源、窗口、收益、覆盖率、decision、position 和 outputs 审计；三件套之一 |
| `0936` | `timing_signals/YYYYMMDD_timing.csv` | 上午兼容别名；不属于 canonical 三件套，stateful portfolio 不消费 |
| `1310` | `timing_signals/YYYYMMDD_1310_timing.csv` | canonical 单行仓位；三件套之一 |
| `1310` | `market_timing/state/YYYYMMDD.json` | 在同一 state 中增加 `afternoon` 和 `carry_forward`；三件套之一 |
| `1310` | `market_timing/output/YYYYMMDD_1310_timing.json` | 下午完整审计；三件套之一 |
| 两者 | `logs/prefect/locks/YYYYMMDD.lock` | 运行互斥文件；不是择时提交内容，也不是下游输入 |

`market_timing/state/YYYYMMDD.json` 是当天上午、下午共用的状态文件：上午创建，下午原子更新。
不要把上午保存的 state 副本误当作下午提交后的最终 state。

这些都属于运行产物，不应提交到 Git。择时命令不会产生以下文件：

```text
target_position/...
rebalance_plan/..._orders.csv
```

### 7.2 canonical CSV 必查字段

CSV 必须只有一行，至少核对：

```text
date
stage
target_exposure
raw_position
multiplier
signal_code
combined_state
mean_return
```

并满足：

```text
0 <= raw_position <= 1
0 < multiplier <= 1
target_exposure == raw_position * multiplier
```

市场数据模式的 `mean_return` 必须有值；人工代码模式的 `mean_return` 必须为空。

### 7.3 三件套一致性复核

不要只用 `test -f` 判断成功。下面的只读复核直接调用 portfolio 使用的严格 loader，会同时检查
CSV/state/audit 的日期、阶段、路径、`run_status`、signal code、combined state、仓位字段、
`mean_return` 和读取期间文件身份：

```bash
cd /home/sunc/code/Rebalancer
TRADE_DATE=REPLACE_WITH_YYYYMMDD
STAGE=REPLACE_WITH_0936_OR_1310

uv run python - "$TRADE_DATE" "$STAGE" <<'PY'
import json
import sys
from datetime import datetime
from pathlib import Path

from get_position.timing_provider import load_committed_timing_signal

trade_date, stage = sys.argv[1:3]
committed = load_committed_timing_signal(
    position_path=Path("timing_signals") / f"{trade_date}_{stage}_timing.csv",
    state_path=Path("market_timing/state") / f"{trade_date}.json",
    audit_path=Path("market_timing/output") / f"{trade_date}_{stage}_timing.json",
    trade_date=datetime.strptime(trade_date, "%Y%m%d"),
    stage=stage,
)
print(json.dumps({
    "trade_date": committed.trade_date.strftime("%Y%m%d"),
    "stage": committed.stage,
    "input_mode": committed.input_mode,
    "signal_code": committed.signal_code,
    "combined_state": committed.combined_state,
    "raw_position": str(committed.raw_position),
    "multiplier": str(committed.multiplier),
    "target_exposure": str(committed.target_exposure),
    "mean_return": None if committed.mean_return is None else str(committed.mean_return),
}, ensure_ascii=False, indent=2))
PY
```

`0936` 还应单独确认兼容别名存在，但不要把它算作 canonical commit：

```bash
test -f "timing_signals/${TRADE_DATE}_timing.csv"
```

市场数据模式还要在 audit 中检查：

- `run_status` 为 `ok`；
- `sample_window.start_inclusive/end_exclusive` 等于本阶段固定窗口；
- `return_calculation.valid_symbol_ratio >=
  return_calculation.minimum_valid_symbol_ratio`；
- `return_calculation.ignored_missing_observation_*`、
  `return_calculation.ignored_no_valid_price_*`、
  `return_calculation.ignored_insufficient_sample_*` 是否异常；
- `sources.reference_signal`、`sources.mdl` 和 `outputs` 路径是否指向本次文件；
- `decision`、`position` 是否与 canonical CSV 和 state 一致。

## 8. 失败和 partial artifact 处理

出现非零退出码、Prefect failed、三件套校验失败或只生成部分文件时：

1. 立即停止当天依赖该择时的 portfolio stage 和后续自动链。
2. 记录交易日、阶段、命令、退出码和完整日志。
3. 逐一盘点 canonical CSV、共享 state、阶段 audit；上午还要检查兼容别名和日期锁。
4. 确认是否有另一个自动或人工进程仍在运行。
5. 不删除、不覆盖、不 reset、不手改 state，也不自动 retry。
6. 在查清文件和外部执行状态后，再决定是否由获授权人员补跑或做独立恢复。

特别注意：规范人工 flow 对“已提交”的快速判断基于三件套是否存在以及 state 中是否有对应阶段；
因此即使返回 `no_op_already_committed`，值班人员仍应运行第 7.3 节的严格一致性复核。

## 9. 下一步和运行交接模板

- `0936 timing` 成功后，只有在 portfolio `0930` 已提交且择时三件套严格一致时，下一允许操作才是
  `0936 portfolio`。
- `1310 timing` 成功后，只有 portfolio 已依次提交 `0930/0936/1035` 且下午三件套严格一致时，
  下一允许操作才是 `1310 portfolio`。
- 单独出择时不会自动运行 portfolio，也不会同步公开 target。

每次人工操作按下面顺序留单：

```text
交易日：YYYYMMDD
前一 XSHG session：YYYYMMDD
上午参考 session（如适用）：YYYY-MM-DD
操作/阶段：market-data backfill | manual_signal_code | read-only check / 0936 | 1310
固定行情窗口：start inclusive / end exclusive
preflight：PASS | FAIL（逐项记录输入文件与窗口完整度）
是否已有提交：missing | partial | committed
命令与退出码：...

timing canonical CSV：...
timing state：...
timing audit：...
上午兼容别名（仅 0936）：...
日期锁：...

input_mode：market_data | manual_signal_code
signal_code：...
combined_state：...
raw_position：...
multiplier：...
target_exposure：...
mean_return：...
valid_symbol_ratio：...
run_status：...
ignored/warnings：...

下一允许阶段：...
未发送券商订单
```
