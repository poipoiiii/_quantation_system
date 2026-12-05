# 研究循环编排（src/run_cycle.py）

## 它解决什么

一轮因子研究有六步机械动作：校验预登记 → 跑研究 → 判定 → 摘要 → 归档 → 写日志。这六步容易漏、容易写错、容易在慌乱中跳过预登记。`run_cycle.py` 只做这六步的串联，**不重写任何研究逻辑**（IC 计算仍在 `research.py`，门槛常量也从那里 import）。

## 自动做什么

| 步骤 | 内容 | 产物 |
|---|---|---|
| 预登记校验 | 检查文件存在与 11 个必填字段，`registered_by` 必须为 `human` | 不通过则退出码 2，不读数据 |
| 研究执行 | 调 `python -m src.research --symbols config --mode cs --factor ...`，跑 full / dev / holdout 三段 | `experiments/research_cs_<factor>_{full,dev,holdout}.json` |
| 判定 | 按红线 8 三门槛给出 PASS / MONITOR / REJECT | 摘要字段 `status` |
| 摘要 | JSON + Markdown 双份，含四项强制披露与和上一版的差 | `data/meta/summary_<factor>.json` / `.md` |
| 归档 | `--stage archive` 时冻结，状态映射到归档语义 | `data/meta/archived_<factor>.json` |
| 日志 | 每次运行追加一行 JSON | `data/meta/run_cycle.log` |

## 人做什么（不可替代）

1. **写预登记**。`data/meta/pre_registration_<factor>.json` 必须由人写，脚本只读。缺了就退出码 2。
2. **定方向**。`direction` 与 `direction_rationale` 必须来自经济含义或文献先验，不能从 IC 结果回推。
3. **决定下一轮跑什么**。脚本永远不会替你选。
4. **决定是否开例外**。比如"换聚合频率重测一个已归档因子"这种动作，必须由人显式开新预登记并说明为什么这不是递归寻优。

## 为什么不能自动决定下一轮

这是整个纪律的基础。一旦脚本能自己选下一个因子，它就会倾向于选"看起来更可能过门槛"的那个——于是每一轮都在做隐式的多重比较，最终必然产出看起来漂亮、实际是数据窥探的结果。

所以：

- `--loop` 的语义是**跑完停下等人输入**，不是"自动跑下一个"；
- 候选清单放在人工维护的 `data/meta/candidates.json`，`--list-candidates` **只打印**；
- 递归边界与红线 13（不得自降门槛）是同一条纪律的两面。

## 判定口径

- 门槛：`|IC| >= 0.03`、`|IR| >= 0.5`、正占比 `>= 0.55`，常量来自 `src/research.py`。
- **判定基准段**：优先用 `holdout`（确认段），缺失时退回 `full`，摘要里 `status_basis` 记录用的是哪一段。
- **方向调整**：预登记为 `negative` 时，IC/IR 取反、正占比换成 `1 - pos_ratio` 再比门槛。否则负向假设永远不可能通过，等于把"方向预登记"变成摆设。
- **MONITOR**：`|IC|` 过线且 `|IR|` 距门槛不足 0.05，附 `NEAR_THRESHOLD` 警告，不入组合。
- **REDLINE_13**：结果符号与预登记方向相反时只记警告并照常归档，不改符号重跑。
- **STATUS_OVERRIDE**：`--status` 与自动判定不一致时会写入警告并落进归档，留痕而非静默放行。

## 退出码

| 码 | 含义 |
|---|---|
| 0 | 正常完成（含 MONITOR / REJECT，判定不是错误） |
| 2 | 预登记缺失或字段不合法，未执行任何计算 |
| 3 | 研究子进程失败（stderr 已打印） |
| 4 | 归档文件已存在且未传 `--force` |

## 可复现性

同一预登记 + 同一数据 → 摘要除 `run_at` 外逐字段一致。所有写盘走 `os.replace` 原子写，中途失败不会留下半截文件。

## 要点清单（每次跑完自查）

- [ ] 摘要里的四项强制披露是否齐全（缺一即视为结论高估）
- [ ] `status_basis` 是 holdout 还是 full，为什么
- [ ] 有无 `REDLINE_13` / `NEAR_THRESHOLD` / `STATUS_OVERRIDE` 警告
- [ ] 归档文件的 `frozen` 是否写明禁止重试范围
- [ ] `run_cycle.log` 最后一行是否与摘要一致
