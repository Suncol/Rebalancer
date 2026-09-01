# Rebalancer

这是 `/home/sunc/code/trading_pipeline` 的 Prefect 重构仓库。迁移基线取自
2026-08-28 的源工作树（包括当时尚未提交的 13 个文件改动），但没有复制 signal、持仓、订单、
日志、Level-2 数据或 recovery archive 等运行数据。源仓库保持只读，后续开发与运行都在本目录
完成。

源 commit、未提交文件清单与迁移前测试证据见 `docs/MIGRATION_BASELINE.md`。

本次重构的核心原则是：调度可以换，交易数学不能悄悄变化。

```text
Prefect 自动部署 ──> orchestration/automatic.py ─┐
                                                  ├─> orchestration/services.py
人工补跑 CLI ─────> orchestration/manual.py ─────┘          │
                                                            ├─> 原仓位应用
00+10 只读计算 ───> market_timing/position_codes.py ────────┤
                                                            └─> 原择时/Level-2 应用
```

自动与人工入口完全分开，但最终都调用相同的 portfolio/timing application service。Prefect 负责
时间表、依赖、可观测性和并发边界；它不重写 rebalance 算法，不读取券商成交，也不发送券商订单。

## 受保护的业务逻辑

以下文件从源工作树逐字节迁入，并由 `contracts/protected_logic.sha256` 和测试锁定：

- `get_position/intraday_rebalance.py`：开盘恢复、目标组合、两段拆分、换手、T+1 和交易单位算法。
- `fake_portfolio/accounting.py`：目标持仓回测与会计恒等式。
- `fake_portfolio/level2.py`：Level-2 event 读取、窗口 VWAP 和价格选择。
- `fake_portfolio/targets.py`、`cost_basis.py`、`configuration.py`：目标链、成本基础和 Level-2 契约。

调度重构不应修改这些文件。业务规则确需变化时，必须单独评审、更新行为测试，再显式更新 hash
manifest；不能把 hash 更新混在编排改动里。

## 环境

本仓库使用根目录 `pyproject.toml` 和 `uv.lock`：

```bash
cd /home/sunc/code/Rebalancer
uv sync --extra dev
uv run python -c 'import prefect; print(prefect.__version__)'
```

当前 lock 解出 Python 3.12、Prefect 3.8.4，并包含仓位、模型训练和 Level-2 回测所需的科学计算
依赖。生产运行不要再分别维护多个 requirements 文件。

## 五阶段契约

| 阶段 | 必须已提交 | 固定执行窗口 | 价格/计算行为 |
|---|---|---|---|
| `0930` | 无 | `0930_0936` | 前收价开盘恢复 |
| `0936` | `0930` + `0936 timing` | `0936_1035` | 当前行情，上午第一段 |
| `1035` | `0930,0936` | `1035_1130` | 只发布上午锁定余量 |
| `1310` | `0930,0936,1035` + `1310 timing` | `1310_1405` | 当前行情，下午第一段 |
| `1405` | `0930,0936,1035,1310` | `1405_1455` | 只发布下午锁定余量 |

阶段必须形成严格前缀。`0936`/`1310` 择时是对应 portfolio stage 的依赖，不进入 portfolio
`completed_stages`。同一交易日的自动和人工流程共用一个非阻塞文件锁。

`0936` 和 `1310` 还会在各自固定价格截止点读取当日 MDL 可交易状态，并把同一次优化得到的两段
订单一起锁定：停牌或涨停不买不卖，已有持仓保持不变；跌停不买，但已有持仓仍可按 T+1、整手、
阶段拆分、方向和换手规则正常规划卖出，不强制清仓。`1035`/`1405` 不重读行情，也不根据后续
状态重新优化。`sellable_number` 始终只表示法定/T+1 可卖数量，不因临时行情状态归零。

## 择时可随时补算

择时不再要求进程恰好在采样起点启动。计算仍严格使用原业务窗口：

- `0936`：`[09:34:30.000, 09:35:30.000)`；
- `1310`：`[13:08:13.000, 13:09:13.000)`。

在窗口结束后运行时，程序直接从追加式 MDL 历史文件读取该固定时间片；不会改读“当前一分钟”。
若只提前少量时间运行，可以显式等待窗口完成：

```bash
uv run rebalancer-manual timing \
  --trade-date 20260811 \
  --stage 0936

uv run rebalancer-manual timing \
  --trade-date 20260811 \
  --stage 1310 \
  --wait-for-window
```

人工补算、上午人工仓位码发布、只读仓位复核及输入/输出文件单见
[`docs/MANUAL_TIMING_RUNBOOK.md`](docs/MANUAL_TIMING_RUNBOOK.md)。

人工流程要求显式交易日，并用 XSHG 日历校验。它没有晚到限制，也不会被注册成 Prefect 自动
deployment。

首次上线缺少前一日 carry 时，只能传入已经人工核验的代码：

```bash
uv run rebalancer-manual timing \
  --trade-date 20260811 \
  --stage 0936 \
  --previous-afternoon-code 10
```

若初始化日只建立下午 carry，可对 `1310` 使用 `--initialize-afternoon`；该模式仍会按固定窗口重算
当日上午观察，不会伪造 `0936` 提交。任何 bootstrap 值都不能猜测。

## 直接按仓位码计算

故障诊断时可用只读脚本计算 `00+10` 等组合：

```bash
uv run timing-position-code '00+10' --json
```

按当前 `market_timing/ti_cofig`，输出包含：

```text
combined_state=00+10
raw_position=0.69
multiplier=0.9
target_position=0.621
```

`00+10` 自动解释为下午组合并应用 afternoon multiplier；`10+00` 自动解释为下一日上午 carry
与新上午分量的组合。可用 `--phase morning|afternoon` 消除单码表达式的歧义。该命令不写 timing
state、不生成 target、不生成订单。

若 MDL 异常后由操作者明确决定用 `00`/`01` 提交上午人工择时，使用另一个独立入口：

```bash
uv run timing-manual-override \
  --trade-date 20260811 \
  --signal-code 01 \
  --reason 'MDL source reviewed; operator selected code 01'
```

该命令要求 reason、拒绝覆盖当日已有 timing artifact，并把 `input_mode=manual_signal_code` 写入
CSV/state/audit；它不会读取行情。它与自动 `run_timing_position` CLI 分立，但仓位仍调用同一个
`calculate_morning_position`。

## 人工执行 portfolio stage

人工补跑默认只在本地提交，不同步公开 target：

```bash
uv run rebalancer-manual portfolio \
  --trade-date 20260811 \
  --stage 0936 \
  --with-timing
```

只有明确需要同步下游时才添加 `--sync`。首次 `0930` 可传经过人工核验的
`--previous-position` 和 `--previous-raw-exposure`；不能从样例持仓或当前 multiplier 反推。运行
前仍会检查严格阶段顺序、partial artifact 和择时 CSV/state/audit 三件套。

人工或自动 portfolio flow 只生成计划。除非另有经过授权的券商 adapter，否则结论始终是：
**未发送券商订单**。

## Prefect 自动调度

`orchestration/serve.py` 构建 14 个 Asia/Shanghai deployment，覆盖原先的训练数据同步、04:00/
09:05 日信号、五阶段日内事件、午间同步和 20:30 Level-2 核算。启动方式见
`deploy/prefect/README.md`。

开发环境可在已有 Prefect API 下运行：

```bash
export PREFECT_HOME=/home/sunc/code/Rebalancer/.prefect-runtime
export PREFECT_API_URL=http://127.0.0.1:4200/api
export NO_PROXY=127.0.0.1,localhost
uv run prefect server start --host 127.0.0.1 --port 4200
```

另一个终端：

```bash
export PREFECT_HOME=/home/sunc/code/Rebalancer/.prefect-runtime
export PREFECT_API_URL=http://127.0.0.1:4200/api
export NO_PROXY=127.0.0.1,localhost
uv run rebalancer-serve
```

不要同时启用旧 cron/systemd 和 Prefect deployment，否则会产生重复运行。旧部署文件仅作为审计
与回滚材料保留。

## 故障语义

- 所有会写交易产物的 Prefect task 都是 `retries=0` 且禁用 result cache。
- 已完整提交的 stage 是幂等 no-op；partial artifact 会停止并要求人工核对。
- Prefect 不会删除 target、orders、audit 或 state 来“恢复”。
- 日内 state 从完整新交易日开始使用 `version: 4`，并在 `0930` 固化可交易性策略和 MDL 源契约；
  盘中不迁移 v3，也不允许在 `0936/1310` 前更换该契约。
- `1035`/`1405` 会重新校验订单 symbol/side、有限正整数数量和板块交易单位，并验证“上一阶段
  target/sellable + 锁定 orders = 锁定 target/sellable（含 T+1）”；失败时不发布、不推进 state，
  但不会比较内部计划文件的 hash、size、mtime 或保存时身份，也不会在发布时重新优化。
- 自动事件绑定 Prefect 的原 scheduled-start 日期，跨日排队任务直接标记 stale；各 portfolio event
  只允许在对应订单窗口结束前自动追赶。超过窗口的恢复必须走人工入口并先核对真实执行状态。
- warning 不自动改写为失败，但必须在 Prefect 日志和 stage audit 中保留。

## 测试

```bash
PREFECT_HOME=/tmp/rebalancer-prefect uv run pytest -q

cd model/feature_to_signal_pipeline
PREFECT_HOME=/tmp/rebalancer-prefect ../../.venv/bin/python -m pytest tests -q
```

第一条覆盖仓位、择时、Level-2 回测、同步脚本、Prefect 契约和保护 hash；第二条覆盖独立的
feature-to-signal 模型包。生产前还应按 `get_position/LIVE_RUNBOOK.md` 做当日只读 preflight。
