# 看板、模拟盘驱动与实盘执行（原 agents.md §7.2）

> 只在修改 `src/web/`、推送、模拟盘驱动或实盘下单相关代码时读本文件。红线与验收禁令见 `agents.md`。

## 驱动与推送

- 启动后自动跑驱动循环：10 秒一拍，拍内由 `app.py` 的 `DRIVERS` 决定是否真算一次；执行动作只有一个，就是幂等对齐 `rebalance_paper`（方向已对不下单）。
- 三条轨职责不同：`timer`（每分钟对齐，不占小时预算）、`price`（已持仓标的相对上次采样跳 1%，单标的冷却，受 `drive.max_per_hour` 约束）、`guard`（保护价风控，**永远在线**，不受 `PAPER_AUTO_ENABLED` 影响）。
- 保护价判定在 `src/web/guard.py`，**不在** `PaperLedger.snapshot()` 里：确认制（连续 `guard.confirm_ticks` 拍 + 已收盘 `guard.confirm_bar` K 线）→ 首触减半 → 未确认的越线只观察不动作。改这段前先读 `config.yaml` 的 `guard` 段。
- 仓位操作推送走 `src/web/notify.py`（`lark-cli im +messages-send`），只推产生动作 / 风控触发 / 失败的拍；`notify.chat_id` 留空即静默，失败只落 `data/paper/notify.jsonl`，不阻断执行。
- 对外暴露：看板只绑 127.0.0.1，远程访问靠本机 `frpc` 把 8600 映射到公网端口（同时在跑的游戏端口映射不受影响）。`WEB_ACCESS_TOKEN` 为空时不做校验（仅限本机）；一旦暴露到公网必须设，否则 `/api/paper/order` 对任何拿到链接的人开放。口令只从 `.env` 读，首次进入用 `?token=` 换 30 天 cookie，之后不再出现在 URL 上。
- 摘要卡片由 `heartbeat_loop` 每 `notify.heartbeat_s` 推一条（净值/回撤/前 5 持仓），末尾附 `notify.public_url` 的看板链接；留空则不附链接。
- 实盘保护单巡检挂在驱动拍上（`LIVE_WATCH_S=300`），不受 `PAPER_AUTO_ENABLED` 影响，但受 `.env` 的 `LIVE_TRADING_ENABLED` 约束：未开闸时只核对与告警，不发条件单。巡检结果每 5 分钟追加一行 `data/live/watch.jsonl`，大屏「交易所巡检」读最后一行。
- 实盘仓位卡由 `live_card_loop` 每 15 分钟原地重绘，持仓数变化立即重绘；消息 id 存在 `data/live/card.jsonl`（追加式，取最后一条），重启后仍续上同一张卡。
- 实盘下单后 2 秒补一次卡片（`_delayed_live_card`）：下单那一刻交易所持仓还没刷新，立即重绘会显示旧浮盈。

## 推送分组（三个群，别串台）

| 群 | 配置键 | 只收这些 |
|---|---|---|
| 仓位异动 | `notify.chat_id` | 成交回执、下单被拒、保护单未挂上、巡检告警、成交回报（SL/TP 触发/手工平仓）、资金费到账、风险阈值提醒、浮盈变化提醒、每小时摘要 |
| 仓位详情 | `notify.detail_chat_id` | 只有仓位卡：按需 `@机器人 仓位` 回卡 + 15 分钟原地重绘；不接实时消息 |
| 持仓复盘 | `daily_review.chat_id` | 每天一条复盘（模拟盘 + 实盘段，含资金费）；不接实时消息 |

路由靠 `_live_event_chat()` / `_live_card_chat()` / `daily` 自建 notifier 三处，新增消息先想清楚属于哪个群再发。改推送分群或频率要同步群公告（见 `docs/data_sources.md`「群公告同步」）。

## 实盘额度（保证金口径，2026-12 用户决定放宽原「名义 20/50」硬闸）

- `config.yaml → live_limits`：`max_order_margin=30`、`max_daily_margin=30`、`max_leverage=10`、`margin_target_pct=0.90`、`max_positions=1`。保证金上限只作天花板；手数按机器人「单笔 3.5%」风险定（权益×3.5% ÷ 止损距离），不足最小手取最小手。跟随机器人后标的由机器人播报决定（当前 BTCUSDT，不受 `universe.tradable` 限制）；杠杆固定 10x 逐仓。
- BTCUSDT 最小名义 50 USDT、步长 0.001：现价 ~49.6k 时 0.001 只有 49.6 会被拒，真实最小一手是 0.002（≈99 名义，10x 约 9.9 保证金），所以单笔上限放到 12。
- 换算：`保证金 = 名义 ÷ 交易所杠杆`，杠杆取 `leverage_map()`（`positionRisk`，按 base_url 缓存 60s），不是模型假设的倍数——交易所设的是 8× 就按 8× 算。
- 老流水没有 `margin_usdt` 字段时按 `名义 ÷ 10` 折算（宁可少算，也不能换口径后把当天历史单当成压满）。
- `state(open_margin=...)` 的 `today` 给三个数：`margin_usdt`（当日累计开出，只进复盘）、`open_margin_usdt`（当前占用，**额度闸唯一依据**）、`remaining_margin_usdt`（= 上限 − 占用）。前端只读后两个。
- **日上限按「同时占用」而不是「当天累计」**（2026-12-05 用户选择）：累计口径下一次止损之后当天就再也开不出第二笔，与「每天要把 10u 用出去」直接冲突。现在平仓即释放，`positions_margin()` 读 `positionRisk` 的 `notional ÷ leverage`，2 秒缓存；`reduce_only` 平仓单不占额度（否则满仓时连止损都出不去）。
- 占用必须来自刚读到的持仓：`live_payload()` 先 `live_account()` 再算占用，不能拿累计流水顶替。
- 资金费成本（`funding_snapshot`，2026-12-06）：`premiumIndex` 的 `lastFundingRate`（60 秒缓存，weight 10）按持仓名义加权，算出每 8h / 每天成本与占权益比例；已付金额取 `income` 流水的 `FUNDING_FEE`（今日 + 近 7 日）。符号约定：正数 = 净付出，负数 = 净收取（空头在正费率下收钱）。页面位置：实盘页「持仓成本」块 + 大屏 KPI「资金费」。**资金费按名义计，12x 下同一权益的名义敞口约 9–10 倍，年化成本会被同比放大。**

## 模型自动开仓（`live_auto_tick`，违反原「实盘不自动开仓」约束，用户明确要求）
> 2026-12-10 起改为跟随机器人播报：`follow.enabled=true` 时本段逻辑直接跳过，`auto_open=false`。下面保留仅作回退说明。

- 三重开关：`live_limits.auto_open` + `.env LIVE_TRADING_ENABLED=1` + 单笔/占用额度闸。任一不满足只记 `data/live/auto.jsonl` 并跳过。
- 预算：`钱包 × 90% − 已占用保证金`，按剩余标的数均分，且不超过 `max_order_margin`；只用 `totalWalletBalance`，不含浮盈。
- 手数用 `round_qty()`（exchangeInfo 的 `stepSize`）取整，小于 `MIN_ORDER_NOTIONAL` 就跳过。
- 新闻闸门 `block` → 跳过，`half` → 预算减半；成交后立刻 `_auto_protective` 挂 SL/TP，消息推「仓位异动」。
- **逆势限价进场（2026-12-06 新增，`live_limits.entry_limit`）**：方向仍由因子决定，但不再市价追入。做多挂 `mid − 0.5×ATR`、做空挂 `mid + 0.5×ATR`，`timeInForce=GTX` 只做挂单方（价格被打穿就拒单，不会变成追价）。挂单记 `data/live/pending.json`，由 `live_pending_tick`（10 秒一拍）盯成交：FILLED 立刻补 SL/TP，超过 `ttl_s`（默认 1 小时）撤单；部分成交则撤余量并按已成交均价补保护。**挂单期间不占 `max_positions` 名额、不计保证金占用**，成交后从交易所持仓自然体现。`entry_limit.enabled=false` 可退回纯市价。模拟盘不走这条，仍是市价成交。
- 坑：`signal_targets()` 返回的 `notional_usdt/margin_usdt` 是按**模拟盘权益**算的，实盘不能用，必须按钱包余额重算。
- 坑：`leverage_map` 是进程级缓存且以 base_url 为键，测试之间要清 `_LEV_CACHE`，否则会串用上一个用例的杠杆。
- 实盘账户缓存已从 10 秒收紧到 **2 秒**（`live_account(ttl_s=2.0)`），与推送同拍。代价是 `/fapi/v2/account` + `/positionRisk` 每分钟各 30 次（约 1500 weight/min，上限 2400）——再加两个标的的行情就能碰到 70%。因此加了两道保护：`_LIVE_ACCT_FETCH` 非阻塞锁（慢请求不叠线程重复打），以及失败后 30 秒错误缓存（被 429/断网时不至于每 2 秒重试到封 IP）。
- **最小名义必须按标的读**：`symbol_min_notional()` 取 exchangeInfo 的 `MIN_NOTIONAL`（XAU/TQQQ 是 5，BTCUSDT 是 50）。之前统一用 5，出现「本地放行、交易所 400」：BTC 0.001 手=44.28 < 50。
- **手数取整方向**：自动开仓用 `floor_qty()`（向下），只用 `ceil_qty()` 算「够到最小名义要几手」。四舍五入向上会让 0.00067 手变成 0.001 手，直接把预算放大 48%。
- **BTCUSDT 已移出 `universe.tradable`**：一手 0.002 = 88.56 名义 / 8.86 保证金，单笔 1R ≈ 5 USDT = 10 USDT 账户的 50%，超组合 35% 风控预算。10 USDT 账户做不了 BTC 的三仓分散。
- **自动加仓**：`live_auto_tick` 不再只新开仓，按 `目标 = 钱包×90% ÷ max_positions` 算每个标的的保证金缺口，缺口 > 0.05 就补，信号翻转（held 与 side 不一致）时不补。加仓后沿用原有 `closePosition=true` 的 SL/TP（不重挂，避免空窗）。
- **平仓后可重开**：`held` 每拍从交易所持仓重建，平掉即从 `held` 消失、`max_positions` 名额同时释放；能不能开只取决于「信号仍在进场带 / 名额 / 占用额度」三条。为防「止损离场→同一小时立刻反手重开」的连续 1R，加了 `live_limits.reopen_cooldown_s=900`：`_note_exits()` 每拍比对快照记录平仓时刻，`_reopen_blocked()` 在冷却期内跳过该标的（0 = 关闭冷却）。

## 保本止损（`_breakeven_tick`，浮盈保护）

- 浮盈 ≥ `breakeven_trigger_r`（0.8）× R 时，撤掉旧 `STOP_MARKET`、按 `round_price` 挂新止损到 `entry × (1 ± 0.0011)`（多单上浮、空单下浮，0.11% 覆盖双边 taker 0.05%×2 加一点滑点）。只向盈利方向移动，不猜顶。
- 撤旧挂新之间没有止损保护，所以挂新失败时**立刻**按 `live_limits` 外的原始 `sl_pct` 补挂回去；补挂也失败就只在 `data/live/protect.jsonl` 记 ERROR 并推「仓位异动」。
- 状态落 `data/live/protect.jsonl`（追加式，取每标的最后一条）：`stage="breakeven"` 表示已抬过，`_breakeven_tick` 不再重复抬。
- **坑（已修）**：`protect.jsonl` 按标的不按仓位，平仓后旧记录不会消失。重开时若直接沿用旧 `stop_trigger`，同向会把止损距离悄悄放宽、反向会把止损挂到错误一侧被交易所拒单，而且 `stage="breakeven"` 会让新仓位永远拿不到保本保护。现在一律走 `_protect_for(symbol, entry)`：只有记录里的 `entry_price` 与当前开仓价相差 ≤0.5% 才认，并且要求保本价仍在开仓价的保护侧，否则按 1.5×ATR 重算。
- 保本止损与 TP 是两套独立机制：TP 是 `closePosition=true` 的交易所条件单，触发后本地只从 `userTrades` 反推归属，不猜。
