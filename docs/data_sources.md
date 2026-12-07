# 数据源约定（原 agents.md §3）

> 只在接入/修改数据源、排查下载与实盘接口报错时读本文件。规则红线见 `agents.md` §5。

三条路径各管一段，不得混用：

| 用途 | 入口 | 调用方式 | 约束 |
|---|---|---|---|
| 批量历史（训练集） | `data.binance.vision` → `data/futures/um`（U 本位）、`cm`（币本位） | HTTP 下载月档 zip | 免费、无额度、T+1/月初更新、带 SHA-256 |
| 补最近几天缺口 | 交易所 REST | CCXT `fetch_ohlcv` / 原生端点 | 只补洞，不抓长历史 |
| 实时流 | 交易所 WebSocket | CCXT Pro 或原生 WS | 心跳、重连、序号断裂后重取快照需自行处理 |
| 新闻事件文本（辅助特征） | 飞书群机器人（config `news.chat_id` / `news.senders`） | `lark-cli im +chat-messages-list`，用户身份、im 域 | 非行情官方源：只做事件特征，不做标签；可用时点 = max(create_time, update_time)；已撤回消息不入事件层；原文落 `data/raw/feishu/`，事件重建不依赖网络 |
| 宏观数据发布事件（辅助特征） | FRED / ALFRED `series/observations`（config `macro.series`） | HTTP GET，`FRED_API_KEY` 走环境变量 | 只做事件特征，不做标签；可用时点 = 版本（`realtime_start`）生效日的 23:59:59 UTC，日期级保守估计；同一发布日的多期修订合并为一条事件；CPI/PCE 转同比（基数取同版本时点已公布值，不用事后修订）；FRED 无市场预期，`surprise` 对本源恒 NaN；**高影响口径只认 headline 级指标（非农/CPI/PCE），失业率与时薪是同一份报告的分项，不计入 `feat_news_high_impact_24h`——这是口径选择，不是遗漏**；原文落 `data/raw/fred/`，事件重建不依赖网络 |
| 资金费率（辅助/成本特征） | `data.binance.vision` → `data/futures/um/monthly/fundingRate` | HTTP 下载月档 zip + SHA-256 校验 | 只做成本/事件特征，不做标签；可用时点 = `calc_time`；结算周期不固定须记录并归一化（红线 6）；原文落 `data/raw/funding/`，特征重建不依赖网络 |
| 现货 K 线（辅助/基差特征） | `data.binance.vision` → `data/spot/monthly/klines` | HTTP 下载月档 zip + SHA-256 校验 | 只做基差/跨市场价差特征，不做标签；与 um 合约按 `open_time` 对齐，基差 = (perp_close − spot_close)/spot_close；现货无该标的名（如 1000SHIBUSDT）时记缺档；原文落 `data/raw/spot/` |
| 持仓量 metrics（辅助/OI 特征） | `data.binance.vision` → `data/futures/um/daily/metrics`（只有日档，5 分钟颗粒度） | HTTP 下载日档 zip + SHA-256 校验 | 只做 OI 多空比/taker 买卖比特征，不做标签；**OI 张数不可跨标的比较**，一律用 `sum_open_interest_value`；5 分钟聚合成小时取该小时最后一笔（时点 ≤ bar 收盘）；原文落 `data/raw/metrics/` |
| 账户日收益（Web 看板） | 交易所账户 REST | CCXT 私有接口（`binanceusdm`） | 密钥走环境变量 `BINANCE_API_KEY`/`BINANCE_SECRET`；只读账户，不下单；无密钥时看板显示空状态，不得伪造收益 |
| 看板行情快照 | 交易所 REST 公开端点 | `/fapi/v1/klines` 单次 ≤500 根 | 20 秒缓存；只做展示，不得用于训练集 |
| 模拟盘 | 无外部接口 | 本地账本 `data/paper/` | 按标记价立即成交、手续费照扣；不接撮合，不假装挂单成交 |
| 截面补洞（模拟盘驱动用） | 交易所 REST `/fapi/v1/klines` | `src/web/bars.py` 调 `api_client.fetch_recent_klines`，区间受 `rest_patch.max_patch_days` 约束 | 每 5 分钟检查一次，只把**已收盘**的最近几根 1h bar 追加到 `data/processed/{freq}/`，未闭合的丢弃（红线 2）；超区间直接报错不截断（红线 5）；只重算 OHLCV 与 `features.add_features` 派生列，新闻/资金费率/基差/OI 类特征在新 bar 上留空（红线 10），需各自 sync 补齐 |
| 仓位操作推送（出站） | 飞书群（config `notify.chat_id`） | `lark-cli im +messages-send`，`notify.identity` 指定 bot/user | 只推**产生了动作/风控触发/失败**的驱动拍，纯定时空跑不推；同一标的合并窗口 `notify.min_interval_s`；失败只落 `data/paper/notify.jsonl` 不阻断执行；chat_id 留空即静默 |
| 实盘下单 | 交易所 REST 私有 | `/fapi/v1/order`（只允许 MARKET，`newOrderRespType=RESULT`） | 默认关闭；双重开闸；单笔 ≤20 USDT、UTC 日累计 ≤50 USDT、≤3 次/分；意图与回执落 `data/live/`；RESULT 才回 `avgPrice`/`executedQty`，否则落不了成交明细 |
| 实盘成交明细 | 本机写盘 | `data/live/fills.jsonl`（`record_fill`） | 只在交易所回报 `executedQty>0` 时追加；没有成交量不拿下单量顶替（红线 5.10） |
| 实盘保护单 | 交易所 REST 私有 | `/fapi/v1/algoOrder`（`algoType=CONDITIONAL`） | 止损 `STOP_MARKET` / 止盈 `TAKE_PROFIT_MARKET`，`closePosition=true`、`workingType=MARK_PRICE`；每笔登记与状态变更追加到 `data/live/algo.jsonl` |
| 实盘条件单巡检 | 交易所 REST 私有 | `/fapi/v1/openAlgoOrders` | 每 5 分钟核对每笔持仓的 SL/TP；查询失败退回本地 `algo.jsonl` 且**只告警不补挂**（查不到 ≠ 没有） |
| 实盘净值曲线 | 本机写盘 | `data/meta/live_equity.jsonl` | 每次 `live_payload()` 5 分钟节流落一行；与模拟盘曲线分开，不混用口径 |

## 实盘联调经验（2026-12-05 首次真钱试水，均为实测结论）

- 出口 IP：signed 接口要求请求 IP 与 API key 白名单一致，报错 `-2015` 的 msg 里带 `request ip`；直连与代理是不同出口，改线路后必须重新核对。
- 时钟：本机快 1 秒即触发 `-1021`，`src/api_client.py` 已在首次签名前对时并对 `-1021` 重签一次。
- 持仓模式：双向（`dualSidePosition=true`）必须带 `positionSide`，`LiveBroker` 已在下单前查询模式并自动补齐。
- 条件单：`STOP_MARKET` 在部分标的被拒 `-4120`，须走 `/fapi/v1/algoOrder`（`algoType=CONDITIONAL`/`triggerPrice`/`closePosition=true`）。实盘止损目前**没有**接入代码路径，手动挂单落 `data/live/` 之外的交易所侧。
- 最小名义：5 USDT 叠加 `stepSize`，下单量须按 stepSize 向上取整到首个 ≥5 名义。
- 杠杆（2026-12-06 实测事故）：代码只读 `positionRisk` 的杠杆、从不设置交易所侧杠杆；ETHUSDT 在交易所是逐仓 150x，名义按 12x 算的 52.9 USDT 单子交易所只收 0.35 保证金，强平价离成本价 0.3%，止损（−4.8%）还没碰到就先被强平（52.9 USDT 名义单子亏 0.17）。现在 `live_auto_tick` 开仓前调 `/fapi/v1/leverage` 把杠杆压到 `live_limits.max_leverage`，设完回读校验，设不动或仍超限就跳过不建仓；已有持仓不被改动。

## 实盘保护单与巡检（2026-12-05 新增，接口口径待真钱实测确认）

- 成交回执要带 `newOrderRespType=RESULT`：默认只回 orderId，拿不到 `avgPrice`/`executedQty` 就写不出成交价，只能拿标记价冒充——那是编数据，`fills.jsonl` 空着更诚实。
- `closePosition=true` 的条件单不预设数量，减仓后不需要改单；但仓位归零后条件单会自然失效，所以**平仓/减仓单不要再补挂**保护单，否则会留下两张空单。
- 巡检的判定必须是三态：**有 / 没有 / 查不到**。把「查不到」当成「没有」会在查询接口异常时补出第二张止损单；因此 `open_algo_orders()` 用 `None` 表示不知道、`[]` 表示确定没有，只有后者才补挂。
- 补挂告警按状态跳变去重（有→无、无→未知、新持仓各报一次），同一状态每 5 分钟重复推会变成噪音。
- 手工单模式下本地成交流水只覆盖看板下的单：人工在 App 里开的仓没有本地记录，对账一律跳过该标的，不判不一致。
- 实盘卡片走「发一张 + `messages patch` 原地重绘」：15 分钟一次、持仓数变化立即；空仓不主动刷，避免每 15 分钟推一张「无持仓」。
- 条件单 `triggerPrice` 必须落在 `tickSize` 网格上：XAUUSDT / TQQQUSDT 用 1.5×ATR 算出的 `3861.829575`、`51.9466028` 被交易所 400 拒绝，取整到两位小数后通过。精度表从 `/fapi/v1/exchangeInfo` 的 `PRICE_FILTER.tickSize` 取，按 `base_url` 缓存一个进程。
- 交易所异常只能落 `code + msg`：`HTTPError` 的 `str()` 带完整签名 URL，直接拼进群消息等于把 `signature` 发到群里（已发生过一次）。`_exchange_error()` 负责只取响应体里的 code/msg。
- 成交回报走 `/fapi/v1/userTrades`：条件单触发后的平仓也在这里，与本地 `fills.jsonl` 用 `order_id` 对齐，对得上的就是自己下的单（已在回执里发过），不重复推。归属只能靠本地 `algo.jsonl` 推断：没有同向 NEW 登记就写「手工/其他平仓」，不硬说是止损。
- 首次部署必须「播种」：`trades.jsonl` / `funding.jsonl` 不存在时只落盘不推送，否则上线那一刻会把 24 小时内的旧成交全推一遍。
- 资金费每 8 小时一条，扫 7 天窗口 + `tranId` 去重，30 分钟一次就够；当日资金费已进 `daily_review.csv` 的 `live_funding` 列。
- 浮盈变化提醒（`_pnl_alert`）以「合计未实现」为基准，变化 ≥ `live_risk.pnl_alert_usdt` 且过了 `pnl_cooldown_s` 才推；持仓集合一变只重置基准、不推变化，否则加减仓那一刻会误报一大笔。

## 群公告同步（强制）

- 目标群：「仓位详情」`oc_582eaebcf39081906727ff2cce1b4520`。凡是改动下列任一项，**必须同步更新该群公告**：节拍常量（`PUSH_TICK_S` / `ACCOUNT_PUSH_S` / `BAR_REFRESH_S` / `drive.poll_s` / `LIVE_*`）、风控参数（ATR 倍数、阶梯档位、回撤刹车）、新闻闸门规则、推送分群与频率、实盘额度与白名单。
- 内容固定 4 段：① 系统定位 ② 节拍 ③ 风控与止盈 ④ 闸门与推送。
- **载体（当前）**：飞书云文档 `https://gcnpn7cl210g.feishu.cn/file/MqY1bUnK6oDjaExIeDhcjYC6nMf`（file_token `MqY1bUnK6oDjaExIeDhcjYC6nMf`，本地源 `docs/quanty_rules.md`）。改规则时：先改本地源，再用 `lark-cli markdown +overwrite --as user` 覆盖远端，最后在群里说一句「规则已更新」。
- 该群公告是**文档型（docx）**，`/open-apis/im/v1/chats/:chat_id/announcement` 会返回 `232097 Unable to operate docx type chat announcement`，只能由人工把文档链接设为公告；不要再用该接口。
- 权限现状：应用 `cli_ab981e7cc2b8dc1e` 已授权 `im:chat`/`im:chat:readonly`/`im:chat.announcement:read`，用户身份另授权 `drive:file:upload`、`drive:drive.metadata:readonly`（用于上传文档）。

## 关键参数基线（2026-12-04 调研，运行时以交易所官方文档当前口径为准）

- **本机网络**：VPN 代理在 `127.0.0.1:7890`（HTTP/HTTPS）。`fapi.binance.com`、`data.binance.vision` 可直连；`api.binance.com`（现货）与部分外网域名直连超时，必须走代理：`BINANCE_PROXY=http://127.0.0.1:7890`，或命令行 `Invoke-WebRequest -Proxy http://127.0.0.1:7890`。代理只在前置变量/参数里显式开启，不改全局系统代理。
- Binance 合约 REST：2400 weight/分钟/IP，UM+CM 共用同一池；klines 单次上限 1500 根。
- OKX：K 线单次 300 根（历史接口 1000）；分钟级合约翻页上限 200 页 ≈ 208 天，长历史必须走归档站。
- Bybit：K 线单次 1000 根，支持 `start/end` 毫秒区间直取。
- Hyperliquid：资金费率**每小时**结算，与 CEX 的 8 小时口径不同，跨所建模必须先归一化。
