# 实盘对齐模拟盘 · 待办清单

> 目标：实盘（手工单，10 USDT 规模）在**信息、推送、风控可见性**上与模拟盘对齐。
> 执行者：另一个 AI。请严格按条目改，不要顺手重构模拟盘。

## 0. 约束（先读）

- 只改实盘相关路径；`PaperLedger` / `guard.py` / `exit_rules.py` 的逻辑**不要动**。
- 实盘**不引入自动开仓**：仓位仍由人决定，代码只负责下单、保护单、巡检、汇报。
- 硬额度不得放宽：单笔 ≤20 USDT、UTC 日累计 ≤50、每分钟 ≤3 单、仅市价（常量在 `src/web/trading.py` 顶部）。
- 不新增第三方依赖；HTTP 用 `urllib`，消息用现有 `lark-cli`。
- 所有写盘走原子写；`data/live/` 下新增文件用 `.jsonl` 追加式。
- 改动完成后跑 `pytest`，并更新 `docs/data_sources.md` 的「实盘联调经验」段。

## A. 群消息（最高优先级）

**现状**：模拟盘有仓位卡（`card` 71 次 patch 原地更新）、驱动消息、心跳、每日复盘；实盘只有一条成交回执。

- [ ] **A1 实盘仓位卡**：复用 [notify.py](../src/web/notify.py) 的 `build_detail_card()`，数据源换成 `live_payload()`（交易所持仓 + 权益）。卡片字段：权益 / 可用 / 未实现 / 每笔（标的、方向、数量、开仓、标记、浮盈亏、强平价、距 SL%）。
      触发：每 15 分钟一次 + 持仓数变化时立即。
      验收：群里出现实盘卡片，价格变动时**原地更新**而不是刷屏。
- [ ] **A2 成交后补卡**：`POST /api/live/order` 成功后 2 秒 patch 一次卡片（现只有文本消息，见 `live_order()`）。
- [ ] **A3 心跳合并**：`notify_heartbeat()` 目前只报模拟盘；改为模拟盘 + 实盘两段（实盘无持仓时压成一行）。
- [ ] **A4 每日复盘增列**：`src/web/daily.py` 的 `build()` 增加实盘段（当日成交数、已实现、手续费、当前持仓、是否有缺止损），CSV 增列，旧行保持兼容（缺失列留空）。
- [ ] **A5 下单走新闻闸门**：`live_order()` 里调用 `news_gate.assess(symbol, side, ctx)`，把 `score/reason/是否逆势` 写进回执与群消息（目前只有人工判断，不在代码路径里）。

## B. 风控落地（实盘的真缺口）

**现状**：止损靠手工挂的 Algo 单；没有巡检，也没有止盈单。

- [ ] **B1 自动挂止损**：把手工验证过的 `/fapi/v1/algoOrder`（`algoType=CONDITIONAL`、`type=STOP_MARKET`、`triggerPrice`、`closePosition=true`、`workingType=MARK_PRICE`）抽成 `place_protective_stop(client, symbol, side, entry)`，在 `live_order()` 成功后自动调用，SL = 1.5×ATR（取 `signal_targets` 的 `sl_pct`）。
- [ ] **B2 自动挂止盈**：同接口挂 `TAKE_PROFIT_MARKET`，TP = 5×ATR。
- [ ] **B3 保护单巡检（关键）**：新增 `live_watch()`，每 5 分钟核对每笔实盘持仓是否仍有对应条件单（`/fapi/v1/algoOrder` 查询或本地 `data/live/algo.jsonl` 对账）；缺失/已触发则补挂或清理，并**推送告警**。
      验收：手动撤销止损单后，5 分钟内群里出现「止损缺失」告警并补挂。
- [ ] **B4 对账**：本地 `data/live/orders.jsonl` 与交易所 `positionRisk` 不一致（数量/方向）时落 `error` 并告警。

## C. 大屏（实盘页补齐）

**现状**：模拟盘 6 个 KPI + 阶梯图 + 驱动节拍 / 持仓体检 / 截面 / 最近成交；实盘 5 个 KPI + 阶梯图 + 截面 / 持仓 / 回执。

- [ ] **C1 KPI 补到 6 个**：加「已实现盈亏」「手续费」（来自 `/fapi/v1/income`，参考 `app.py` 的 `income_days()`，只取当日）。
- [ ] **C2 巡检面板**：右侧增加「交易所巡检」区块，显示：每笔是否有 SL/TP 单、上次巡检时间、最近告警。对应 B3 的输出。
- [ ] **C3 净值曲线**：新增 `data/meta/live_equity.jsonl`（每次 `live_payload()` 落一行，5 分钟节流），大屏画一条简线；曲线与模拟盘分开，不混用。
- [ ] **C4 空状态**：无持仓/无 key/读取失败三种状态文案要区分（现在统一「交易所无持仓」）。

## D. 数据落盘

- [ ] **D1** `data/live/fills.jsonl`：成交明细（symbol/side/qty/price/orderId/ts）。
- [ ] **D2** `data/live/algo.jsonl`：条件单登记（algoId/symbol/type/trigger/status/ts）。
- [ ] **D3** `data/meta/live_equity.jsonl`：权益快照。

## E. Bot 交互

- [ ] **E1** `src/web/bot.py`：`@机器人 仓位` 目前只回模拟盘；改为同时回两段（模拟盘在前、实盘在后），或支持 `仓位 实盘` 只回实盘。

## 验收清单（交给用户逐条打勾）

1. 群里能收到**实盘仓位卡**，价格波动时原地更新。
2. 撤掉交易所止损单后 5 分钟内收到告警并自动补挂。
3. 实盘下单后群里能看到成交 + 新闻闸门结论。
4. 大屏实盘页：6 个 KPI、阶梯图、截面、巡检、回执齐全。
5. `daily_review.csv` 每日包含实盘列。
6. `pytest` 全绿；`docs/data_sources.md` 已记录本次新增的接口与坑。
