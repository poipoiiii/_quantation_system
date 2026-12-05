# 常用命令（原 agents.md §7 / §7.1）

> 只在要跑具体流程时查本文件。研究循环的机制说明见 `docs/run_cycle.md`。

```bash
# 环境
source .venv/Scripts/activate          # Git Bash / Windows

# 依赖
pip install -r requirements.txt

# 首次建库：下载 + 校验（路径与标的见 config/config.yaml）
python src/download.py --symbols BTCUSDT --start 2022-01-01 --end 2025-12-31

# 清洗入库
python src/ingest.py --symbols BTCUSDT --freq 1m

# 特征 + 研究 + 训练
python src/research.py --symbol BTCUSDT --freq 1h
python src/train.py --symbol BTCUSDT --freq 1h --model lightgbm

# 新闻事件特征：抓取 → 段落事件 → 并入 K 线（需先在 config.yaml 填 news.chat_id）
python src/news.py sync
python src/news.py events
python src/news.py features --symbols BTCUSDT --freq 1h

# 宏观发布事件：拉 FRED 版本历史 → 事件层 → 并入 K 线（需环境变量 FRED_API_KEY）
python src/macro.py sync
python src/macro.py events
python src/news.py features --symbols BTCUSDT --freq 1h   # 两个来源在读取端合并

# 资金费率：归档下载 → 并入 K 线特征（feat_fund_*）
python -m src.funding sync --symbols BTCUSDT --start 2022-01-01 --end 2026-11-30
python -m src.funding features --symbols BTCUSDT --freq 1h

# 基差：现货月档 → 并入基差特征（feat_basis_*）；corr 出与既有因子的截面相关矩阵
python src/basis.py sync --symbols BTCUSDT --start 2022-01-01 --end 2026-11-30
python src/basis.py features --symbols BTCUSDT --freq 1h
python src/basis.py corr --symbols config --freq 1h --min-symbols 20

# 持仓量：metrics 日档 → 并入 OI 特征（feat_oi_*；张数不可跨标的比较，统一用名义额）
python src/oi.py sync --symbols BTCUSDT --start 2022-01-01 --end 2026-11-30
python src/oi.py features --symbols BTCUSDT --freq 1h

# 因子检验（可按日期段做样本外确认，tag 避免覆盖全样本记录）
python src/research.py --symbols BTCUSDT --freq 1h --ic-window 720
python src/research.py --symbols BTCUSDT --freq 1h --ic-window 720 --start 2025-01-01 --end 2026-11-30 --tag rev24_holdout

# 截面因子检验（红线 8：每截面至少 5 个有效标的；输出 experiments/research_cs_{freq}.json）
# --symbols config 表示读 config/config.yaml 的 universe.symbols（当前 92 个 um 永续）
python src/research.py --symbols config --freq 1h --mode cs --ic-freq 1D --min-symbols 5
python src/research.py --symbols config --freq 1h --mode cs --ic-freq 1D --min-symbols 5 \
  --start 2025-01-01 --end 2026-11-30 --tag holdout

# 测试
pytest -q

# 本地看板（含模拟盘驱动：定时 60s + 价格异动 ≥1% + 保护价风控轨）
uvicorn src.web.app:app --port 8600
```

## 研究循环编排（src/run_cycle.py）

```bash
# 跑一轮：先校验预登记 → 跑 full/dev/holdout 三段 → 判定 → 摘要(JSON+MD) → 日志
python -m src.run_cycle --factor feat_xxx --stage run

# 归档（写完就冻结，已存在则拒绝，需显式 --force）
python -m src.run_cycle --factor feat_xxx --stage archive --status REJECT

# 只打印候选下一步，不执行任何计算
python -m src.run_cycle --list-candidates

# 半自动循环：跑完一轮阻塞等人输入下一个 factor，绝不自动推进
python -m src.run_cycle --loop
```

- **必须用 `-m`**（与 `src/funding.py` 一致），直接用 `python src/run_cycle.py` 会因为 `src.*` 导入失败。
- 预登记 `data/meta/pre_registration_<factor>.json` 缺文件或缺字段 → 退出码 2，**不执行任何计算**；脚本只读不写预登记，`registered_by` 必须是 `human`。
- 研究子进程失败 → 退出码 3；归档已存在且无 `--force` → 退出码 4。
- 递归边界（红线 13 的延伸）：**脚本不得自动决定下一轮跑什么**。`--loop` 在任何情况下都等人输入；候选清单只来自人工维护的 `data/meta/candidates.json`，且只打印不执行。
- 符号与预登记方向相反 → 只记 `REDLINE_13` 警告并照常归档，**不得改符号重跑**。
- 日志审计：每次运行追加一行 JSON 到 `data/meta/run_cycle.log`（`timestamp/factor/stage/status/exit_code/warnings`），用于追溯"谁在什么时候跑了什么、判了什么"。
- 门槛只在 `src/research.py` 的 `DEFAULT_IC_MIN / DEFAULT_IR_MIN / DEFAULT_POS_RATIO_MIN` 定义，`run_cycle.py` import 使用，禁止另写字面量。
- 判定基准段、MONITOR / REDLINE_13 / STATUS_OVERRIDE 的完整口径与自查清单见 `docs/run_cycle.md`。
