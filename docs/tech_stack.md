# 技术栈基线（原 agents.md §1）

> 只在选定依赖或需要"为什么用这个"的论证时读。落地规范见 `agents.md` §4。

| 层 | 选型 | 说明 |
|---|---|---|
| 语言 | Python 3.11+ | 全项目 type hints，禁止裸 `dict` 传递关键结构 |
| 数据采集 | CCXT（公开行情）+ 交易所原生 REST/WS | CCXT 做统一 schema；WS 实时流按需 |
| 历史归档 | `data.binance.vision`（um/cm） | 训练集的唯一主来源 |
| 下载工具 | `binance-datatool` + aria2 | 并行续传 + 校验和验证 |
| 存储 | Parquet（主）+ DuckDB（查询） | 轻量起步；数据量上来再迁 TimescaleDB |
| 数据处理 | pandas / numpy / pyarrow | 时间索引统一 `DatetimeIndex`，UTC |
| 建模 | scikit-learn / lightgbm | 基线模型优先，避免一上来就深度模型 |
| 实验追踪 | 本地 CSV/JSON 记录 | 每次实验落参数、数据区间、指标，禁止只留结论 |
| 依赖管理 | `requirements.txt` 锁定版本 | 版本以 lock 文件为准，不写死版本号 |
