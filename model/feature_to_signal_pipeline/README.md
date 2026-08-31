# Feature 到信号独立训练与预测代码

本目录从 `/home/developers/code/gh_dev/prod_code/train_signal` 中整理出已有
`features.parquet` 之后的流程。代码不依赖原仓库的 `prod_code.*`、
`research.tools`、`path.py` 或硬编码数据根目录，可以整体迁移到其他服务器。

来源对应关系：

```text
原 train.py               -> label、LightGBM 参数、随机验证集和早停口径
原 update_signal_daily.py -> 单日全历史训练、purge 日期和按日模型/信号语义
原 predict.py             -> 模型加载、模型列对齐和独立预测逻辑
```

本整理固定为 0805 使用的“每个信号日重新训练一个模型”口径，不包含原 `train.py` 的
按月共用模型模式。

## 1. 范围

包含：

```text
features.parquet + filter.parquet + return_y.parquet
  -> 股票池核验
  -> baseline label 每日截面 z-score
  -> 信号日前全历史训练，末端 purge 5 个交易日
  -> LightGBM 训练与早停
  -> 当日原始连续预测
  -> model / signal / manifest 落盘
```

另有独立预测入口：

```text
features.parquet + 已有 LightGBM model + effective_universe
  -> 原始连续 signal
```

不包含：因子计算、Barra 计算、行业数据处理、capital flow 清洗、filter 生成、
feature 生成、feature 增量更新、信号后中性化和回测。

## 2. 文件

```text
feature_to_signal_pipeline/
  train_daily_signal.py          # label + 每日滚动训练 + 当日预测
  predict_daily_signal.py        # 已有模型的独立预测
  config.example.ini             # 迁移配置模板
  config.local_0805.ini          # 当前服务器 0805 路径配置
  requirements.txt
  feature_to_signal/
    config.py                     # 配置读取
    data.py                       # feature/filter/return_y 读取与代码映射
    universe.py                   # 股票池容差与交易日缺口检查
    labels.py                     # baseline label 处理
    modeling.py                   # LightGBM 训练和预测
    artifacts.py                  # 原子落盘
  tests/
    test_pipeline.py
```

## 3. 输入格式

### Feature

Parquet 必须有：

```text
date
stockcode
一个或多个模型 feature 列
```

`(date, stockcode)` 必须唯一。模型列保持 parquet 中的原始顺序，浮点列读取后转
`float32`。本流程不再对 feature 做 z-score、rank、winsorize、中性化或缺失值填充。
Feature NaN 交给 LightGBM 原生处理。

### Filter

支持普通列或 MultiIndex：

```text
date
stockcode
```

其他列（例如 close）不会进入模型。Filter 只用于核验股票日成员关系。

### Return Y

宽表 parquet：日期为 index 或 `date` 列，股票代码为其余列。支持 6 位代码及带
`.SH/.SZ/.BJ` 后缀代码。代码优先根据 feature 的真实股票集合映射；映射冲突会停止。

`return_y` 被视为已按因子日对齐的原始收益，不在本流程中 shift，也不重新计算收益。

## 4. 股票池规则

逐日计算：

```text
feature_only = feature_t - filter_t
filter_only  = filter_t - feature_t
diff_count   = len(feature_only) + len(filter_only)
```

默认 `max_daily_universe_diff=30`：

```text
diff_count = 0       -> exact
0 < diff_count < 30  -> 当日取 feature/filter 交集继续
diff_count >= 30     -> 停止，不生成成功产物
```

交集落盘为 `effective_universe_YYYYMMDD.parquet`，label、训练和预测共同复用。
不会填充交集之外的股票，也不会用其他日期或未来日期的股票池补齐。

仅比较 feature 与 filter 无法发现“两边同一天都缺失”。因此训练入口还会在
`return_y` 已覆盖的历史区间内比较日期集合。`return_y` 有日期但 feature 整日缺失时，
默认停止。`--allow-label-calendar-gap` 可以显式继续，但 manifest 会保留缺口且该运行
不应被称为完整复现。

## 5. Label 口径

Baseline label 严格执行：

```text
return_y
  -> reindex(effective_index)
  -> 每日只对非空收益计算 mean 和 std(ddof=0)
  -> (return_y - mean) / std
  -> 不做行业处理
  -> 不 rank / clip / winsorize / fill / shift
```

处理后的长表 label 会单独保存，原始 `return_y` 不会被修改。

## 6. 训练口径

对信号日 `T`：

```text
candidates = feature_dates[feature_dates < T]
purge_dates = candidates[-5:]
train_dates = candidates[:-5]
X_test = T 日 effective universe 内的全部 feature 行
```

训练集只删除 label 为空的行，不因单个 feature NaN 删除股票日。验证集使用
`train_test_split(random_state=42)` 默认口径，即随机取 25% 股票日行作为验证集，
不是按日期拆分。

LightGBM 参数：

```python
{
    "n_jobs": 32,
    "num_leaves": 17,
    "learning_rate": 0.01,
    "deterministic": True,
    "bagging_fraction": 0.8,
    "bagging_freq": 1,
    "feature_fraction": 0.8,
    "seed": 42,
    "objective": "regression",
    "verbose": -1,
}
```

最多 1000 轮；验证集默认回归指标 `l2` 连续 10 轮没有改善时早停。最终信号使用
`best_iteration`，不做 rank、z-score、截尾、归一化或预测后中性化。

## 7. 安装与检查

建议使用 Python 3.8 或更高版本：

```bash
cd /path/to/feature_to_signal_pipeline
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

先运行只读检查，不训练、不写文件：

```bash
python train_daily_signal.py \
  --config config.local_0805.ini \
  --check-only
```

当前服务器检查会识别：

```text
return_y dates missing from feature: 20260710
```

原因是当前 `features.parquet` 和 `filter_0930.parquet` 同时缺少 20260710。应先恢复
该日每日指标、filter、ev/turn 和 feature，再训练。若明确要复现这个有缺口的旧输入，
必须显式加 `--allow-label-calendar-gap`。

## 8. 训练并生成信号

修复输入后运行：

```bash
python train_daily_signal.py \
  --config config.local_0805.ini
```

允许覆盖已有同名输出时：

```bash
python train_daily_signal.py \
  --config config.local_0805.ini \
  --overwrite
```

命令会同时训练模型并输出信号，不需要再单独调用预测入口。

## 9. 使用已有模型独立预测

默认读取配置 `output_root` 下同一日期的 model 和 effective universe：

```bash
python predict_daily_signal.py \
  --config config.local_0805.ini \
  --overwrite
```

迁移模型时可显式指定：

```bash
python predict_daily_signal.py \
  --config /path/to/config.ini \
  --date 20260805 \
  --model /path/to/model_20260805.txt \
  --universe /path/to/effective_universe_20260805.parquet \
  --output /path/to/signal_20260805.parquet
```

预测入口不读取 filter、return_y 或 label；缺少模型所需 feature 列时默认停止。多余
feature 列会被忽略，模型列按训练时顺序重排。

## 10. 输出

```text
output_root/
  audit/
    effective_universe_YYYYMMDD.parquet
    universe_reconciliation_YYYYMMDD.parquet
  labels/
    label_baseline_YYYYMMDD.parquet
    label_quality_YYYYMMDD.json
  models/
    model_YYYYMMDD.txt
    model_YYYYMMDD.joblib
    model_YYYYMMDD.manifest.json
  signal/
    signal_YYYYMMDD.parquet
    signal_YYYYMMDD.predict_manifest.json
```

`.txt` LightGBM 模型优先用于跨服务器迁移；`.joblib` 依赖 Python、LightGBM 和
joblib 版本兼容。所有最终文件先写临时文件，再通过原子 replace 落盘。

## 11. 时点

信号日 feature 包含当日全天 L2、收盘价、capital flow、换手率和市值信息，因此信号
只能在信号日收盘后获得，最早用于下一交易日。不得把信号与同一自然日已经实现的收益
直接相乘；只有 label 的日期索引明确代表该日之后的前向收益时，索引上不 shift 才成立。

## 12. Walk-forward T+1 信号

`walk_forward_t_plus_1.ipynb` 在单日基线口径上增加长期调度：第 100 个交易日为首个
模型日，此后每 10 个交易日重新训练。模型日 T 的模型不能生成 T+1 信号；它在 T+1
收盘后首次预测 T+1 feature，生成 T+2 信号。此后每个 feature 日都使用满足
`model_date <= signal_date - 2 trading days` 的最新模型预测，并持续到下一个模型达到
它自己的 T+2 生效日。

因此训练和预测频率不同：模型每 10 个交易日更新一次，首个模型从 T+2 开始产生信号，
之后信号每个交易日更新一次。调度表逐日记录 `model_date`、`feature_date`、
`signal_date`、`model_age_at_signal`，用于核验任意模型在信号日的年龄至少为两个交易日。

Notebook 可交互执行，也可通过顺序执行入口运行：

```bash
python execute_walk_forward_notebook.py
```

顺序执行入口直接在当前 Python 进程中执行 Notebook code cell，不启动子 kernel。
`REUSE_EXISTING_MODELS=True` 时会复用日期匹配且产物完整的已有模型；`RESUME=True`
且运行口径一致时会复用已有每日信号。口径发生变化时需要设置 `OVERWRITE=True` 重建
信号和审计产物。

```text
output_root/
  audit/
    effective_universe_walk_forward.parquet
    universe_reconciliation_walk_forward.parquet
    walk_forward_schedule.parquet
    walk_forward_summary.parquet
    walk_forward_model_summary.parquet
    walk_forward_ic.csv
    walk_forward_ic_summary.json
    walk_forward_run_spec.json
  labels/
    label_baseline_walk_forward.parquet
    label_quality_walk_forward.json
  models/
    model_T.txt
    model_T.joblib
    model_T.manifest.json
  signal/
    signal_walk_forward.parquet
  walk_forward_manifest.json
```

## 13. 实时滚动 500 日信号

`run_live_daily_signal.py` 实现 04:00 和 09:05 两个墙钟启动批次；最终批次的内部标识仍为
`0910`。Label 的业务定义为
`X[d] -> d+1 交易日买入、d+2 交易日卖出的收益`。对买入日 D，程序使用上一交易日
F 的完整 feature，并将最新安全 label 截止日计算为 `F-2` 个交易日。周末和节假日
只通过 XSHG 交易日历处理，不进入自然日 purge。

每次训练使用以实际可用安全 label 日为结尾的连续 500 个交易日。最新训练截止日的
X/Y 匹配率至少为 85%，窗口内任一交易日至少为 80%；Y 为空的股票日行仍按基线规则
从训练集删除。04:00 批次等待上一交易日 feature 完整，但不等待某个固定 label 日；
09:05 最终批次会重新读取输入，数据变化时生成新的不可变模型和信号版本。生产机在 09:00
先同步一次训练数据，确保最终批次读取的是开盘前最新本机输入。

真实数据只读检查：

```bash
/home/sunc/code/Rebalancer/.venv/bin/python run_live_daily_signal.py \
  --config config.live.ini \
  --slot 0910 \
  --trade-date 20260810 \
  --check-only \
  --no-wait
```

正常执行时去掉 `--check-only --no-wait`。输出按买入交易日、slot 和输入指纹分目录：

```text
output/live/trade_date=YYYYMMDD/slot=0400/run_id=.../
output/live/trade_date=YYYYMMDD/slot=0910/run_id=.../
```

同一输入和配置重复执行为 no-op。Signal 宽表中的 `date` 是实际买入日 D；manifest
同时记录 `feature_date=F`、安全 label 截止日和预期卖出日，避免回测日期误对齐。
仓库级 Prefect runner 在 Asia/Shanghai 时区按原有 `04:00` 和 `09:05` 时间启动两个
deployment，并保留工作目录、环境和 6 小时超时；休市日由程序返回 no-op。当前目录的
`deploy/cron/` 与 `deploy/systemd/` 仅保留为回滚模板，不能与 Prefect 同时启用。

每个成功批次还会原子更新下游宽表 CSV：
`/home/sunc/code/Rebalancer/signals/YYYYMMDD_signal.csv`。04:00 首次生成该文件，
09:05 启动的 `0910` final 批次替换；该 final 批次已发布后重跑 04:00 不会把 canonical 文件降级，两个
slot 的原始版本始终保留在不可变 run 目录中。
