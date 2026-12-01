# 金融术语与策略概念速查手册

本文档汇总了 Wyckoff-Analysis 项目中涉及的所有金融术语、量化指标和策略概念，帮助新同学快速理解系统逻辑。

### 午间独立研究扫描

工作日 12:00 运行的全 A 股只读研究任务，与盘后 Wyckoff 漏斗相互独立。一次运行内按“有效横截面 → 可成交池 → 六通道实时注意力池 → 深度证据池 → 六视角60只短名单 → 10—20只公告终审”逐层收敛，并记录每层数量、淘汰原因和真实耗时。六个研究视角为质量成长、合理估值、盈利变化、稳定相对强度、行业扩散和逆向修复；任何单一技术形态或综合分都不能直接生成买入结论。

独立午间研究以本次直接查询的线上 `USER_LIVE:<user_id>` 原表值为准。持仓、股数、成本、止损、现金及 state signature 的正常变化，以及 `updated_at` 未同步、滞后或缺失，仅作非阻断审计提示，不要求与历史一致，也不因此中止研究。必要时复查一次并采用最后成功读取的当前值。只有身份/项目不匹配、查询失败、组合缺失或必需数值不可用时，局部停用受影响的持仓动作计算；独立市场与消息研究继续。此规则不授权修改账户或放宽行情、原文尽调门槛。

---

## 1. 回测指标

| 名词 | 英文 | 含义 |
|------|------|------|
| **胜率** | Win Rate | 所有交易中盈利笔数占比。如 35.7% 表示 100 笔交易里约 36 笔赚钱 |
| **平均收益** | Average Return | 每笔交易的平均盈亏百分比。-0.65% 表示平均每笔亏 0.65% |
| **中位收益** | Median Return | 所有交易收益排序后的中间值。比平均值更抗极端值干扰，能反映"典型一笔"的表现 |
| **最大回撤** | Max Drawdown | 从净值最高点到最低点的最大跌幅。衡量策略中途"最痛苦"的时刻 |
| **夏普比率** | Sharpe Ratio | **(收益率 - 无风险利率) / 收益率波动率**。衡量每承担一单位风险能获得多少超额回报。> 1 优秀，0~1 一般，< 0 表示亏损 |
| **VaR95** | Value at Risk (95%) | 在 95% 置信水平下，单笔交易可能发生的最大损失。给出"平时最坏会坏到哪"的快速下界 |
| **CVaR95** | Conditional VaR (95%) | 当亏损击穿 VaR 阈值后，那些最糟糕情况下的平均损失幅度。是对黑天鹅尾部风险的终极度量 |
| **最长连亏** | Max Consecutive Losses | 连续亏损的最大笔数。用于评估实盘心理压力和资金使用节奏 |
| **持有天数** | Hold Days | 买入后固定持有的交易日数，到期无条件卖出。项目里常测 5/6/7/8/10/15 天 |
| **止损线** | Stop Loss | 持有期间如果亏损达到该阈值（如 -7%），立即卖出止损，不再等到期 |
| **止盈线** | Take Profit | 持有期间如果盈利达到该阈值，立即卖出锁定利润。设为 0 表示不止盈 |

---

## 2. Wyckoff 方法论

**Wyckoff（威科夫）** 是 1930 年代华尔街传奇交易员 Richard Wyckoff 提出的量价分析框架，核心思想：**跟踪主力资金（Composite Man / 庄家）的行为**。

### 市场四阶段

| 阶段 | 含义 |
|------|------|
| **吸筹 (Accumulation)** | 主力在低位悄悄买入，成交量温和放大但股价不涨。散户看到"横盘无聊"选择离场，主力正在收集筹码 |
| **上涨 (Markup)** | 吸筹完成后，主力推动股价上升。特征是均线多头排列、成交量健康放大 |
| **派发 (Distribution)** | 主力在高位悄悄卖出，股价看似还在创新高但量能衰减。散户看到"还在涨"跟风追入，主力正在出货 |
| **下跌 (Markdown)** | 派发完成后，股价自由落体。筹码已从主力手中转移到散户手中 |

### 核心触发信号（本项目 L4 层检测目标）

#### 三强核心形态（当前生产默认启用）
全市场 5,476 只股票 6 年实测确立的三强核心形态组合，扣除 0.202% 往返摩擦后净均值达 **+0.745%** ($t=13.64$)：
- **Spring（终极震仓）**：吸筹末期，股价突然跌破支撑位引发恐慌卖盘，随后快速拉回。正式检测优先使用近期 swing low 中位数作为抗噪支撑，摆动点不足时回退窗口最低收盘价。
- **EVR (Effort vs Result / 放量抗跌)**：成交量巨幅放大（巨大 Effort），但股价没有相应大跌（Result 不差），意味着主力在底部大量承接。
- **Trend Pullback（趋势回踩）**：强趋势股（均线多头）在回踩关键均线缩量企稳时介入，捕捉主升趋势的二次上车机会。

#### 已废弃负超额形态（生产默认关闭）
以下形态在全市场 6 年实证中确认产生负超额或严重失血，已在生产配置中默认关闭（`False`）：
- **Compression（压缩蓄势）**：实测净均值 **-0.170%**，多空平衡被打破后往往向下击穿；已于 PR #458 关闭。
- **SOS (Sign of Strength)**：放量突破，实测净均值 **-0.061%**，在 A 股追逐放量大阳线容易追高吃面；已于 PR #458 关闭。
- **LPS (Last Point of Support)**：各变体全周期净均值均为负（原版 **-0.159%**，Fib 动态放宽版 **-1.319%**）；已于 PR #460 关闭。

| 辅助与退出信号 | 含义 |
|------|------|
| **UTAD (Upthrust After Distribution)** | 派发末期，股价放量突破近期阻力后迅速收回并留下长上影。系统以 `upthrust_warning` 作为 L5 风险信号阻断新候选 |
| **SOW (Sign of Weakness)** | 放量下跌，确认派发结束、下跌开始的信号 |
| **Strategy ablation A-E** | 同一数据与执行参数下的规则消融：A 基线，B=UTAD，C=regime 阈值，D=Creek/LPS+时序，E=全部组合；用于区分单项贡献和组合交互 |
| **A股实证消融 A/M/P** | 已完成的 confirmed-only 实验：A 基线，M=弱水温信号缩仓，P=M + 将 NEUTRAL Spring 仓位由 50% 再降至 25%。三组只改变入场权重，手动复跑时每个窗口共享一次信号台账、分别重放现金组合；默认 Backtest Grid 已关闭该任务，仅 `run_strategy_compare=true` 时复现。Q/N/O 与后续 Q/R/S/T 门控均未晋级生产 |
| **边际成交 (Marginal Trades)** | 策略消融报表按 `signal_date + code` 把某组与其参照组的信号级成交配成三集：共同、仅参照（被本组踢掉）、仅本组（本组新放进来），分别给出笔数、均收、胜率。现金收益差只说明结果，边际成交说明「换进来的票是否比换掉的好」；两轨制 J（#476）即由此被否决：新增 171 笔均收 −2.07%，踢掉 227 笔均收 −1.17% |
| **闸门基线 (Gate Baseline)** | Backtest Grid 固定运行的 `gate_baseline` job：同一快照、同一确认口径与退出，只改 `--execution-regime-gate`（`live` vs `off`）。生产闸门的净效果是 RISK_ON / NEUTRAL 禁买，`off` 组回答确认信号在被拦水温里的净超额。报表协议固定：逐笔对上证与创业板指的扣费后超额（`trades_*.csv` 的 `bench_main_ret_pct` / `bench_smallcap_ret_pct`）、bootstrap 95% CI、去前 1/3/5 笔均收的右尾依赖、`signal_date+code` 配对的「仅 off」边际成交按水温拆分；两基准 CI 同号且不含 0 才记正/负超额。研究对照，不改变生产闸门（#567） |
| **RS 对照 (RS Baseline)** | 闸门基线里与 wyckoff 片成对运行的 `--selection-strategy rs` 片：跳过漏斗，按 60 日涨幅减上证同期涨幅（relative strength，相对强度）排序，过生产 L1 流动性/价格地板后取 `top_n`，同一代码 `hold_days` 内不重复入选；水温、闸门、入场、退出、摩擦与 wyckoff 片相同。不是生产逻辑的代理，只回答「漏斗选股是否优于朴素排序」。报告按合并超额 CI 是否分离（两基准同向）给出 `wyckoff_below_rs` / `wyckoff_above_rs` / `indistinguishable` |
| **短期反转对照 (Reversal Control)** | 闸门基线的第四片 `--selection-strategy reversal`：与 rs 同一排序（60 日涨幅减基准）取最弱的 `top_n`，其余与 rs 片相同。回答「rs 显著输给 random 的另一端有没有扣费后的信号」，两步判定：先对 random 分离，再看自身合并超额 CI 下沿 > 0（#590）。研究对照，不是生产逻辑 |
| **执行结构基线 (Exit Baseline)** | `exit_baseline_report.md/json`：同一份信号台账在持有期 15 / 30 / 60 日 × 有无 −8% / +18% 止损止盈下重放，wyckoff 与 random 同跑、闸门 off。每单元给逐笔超额 CI、`exit_reason` 分布与组合层超额（现金收益 − 同期指数收益）。回答「执行税随结构降到多少」与「哪个结构下漏斗对 random 分离」，不是参数寻优（#597） |
| **板块动量对照 (Sector RS Control)** | `exit_baseline` 第三组 `--selection-strategy sector_rs`：板块内合格票 60 日超额的中位数排板块，取前 3 板块、板块内按种子随机取 `top_n`，其余与 random 片相同。回答「板块相对强度 + 低换手持有能否对 random 分离」，两步判定同 reversal（#599）。研究对照，不是生产逻辑 |
| **质量因子对照 (Quality Control)** | `--selection-strategy quality`：快照 `financial_history.json` 里 `announce_date < 信号日` 且 400 日内的最新财务记录，取 ROE 高 / 资产负债率低 / 经营现金流÷营收高三项截面百分位的均值，降序取 `top_n`；三项缺一不参与。唯一不读价格的选股源，判定只看 h60 单元（#601）。研究对照，不是生产逻辑 |
| **涨停次日接力对照 (Limit-up Follow-through Controls)** | `leader_baseline` 的 `limit_random` / `limit_leader`：信号日收盘封涨停（生产 `classify_limit_move`）的合格票里按种子随机 / 按连板数、成交额排序取 `top_n`，T+1 开盘入场，1 / 2 / 3 / 5 日只到期。前者对 random 分离答涨停本身有无次日信息，后者对前者分离答龙头排序有无增量（#603）。研究对照，不是生产逻辑 |
| **随机对照 (Random Control)** | 闸门基线的第三片 `--selection-strategy random`：同一流动性地板内按固定种子（`--control-seed`，按种子+日期派生）随机取 `top_n`，冷却、水温、闸门、入场、退出、摩擦与 wyckoff 片相同。它量的是执行路径本身对任意选股的损耗；wyckoff 与它的合并超额 CI 重叠即判选股层贡献为零（`indistinguishable`），显著高于才算漏斗有选股贡献（`wyckoff_above_random`），显著低于说明漏斗在主动挑差股（`wyckoff_below_random`）。判读规则在跑之前登记到 Issue，不随结果调整 |
| **水温纯择时基线 (Regime Timing Baseline)** | `regime_timing_report.md/json`：不选股，只按生产路径逐日算出的水温决定持有还是空仓指数（上证 / 创业板），T 日收盘判定、T+1 开盘切换、扣 ETF 佣金与滑点。变体 `buy_hold` / `avoid_hard_defense` / `risk_on_only` / `production_gate`；两个基准都满足「六基线周期里收益胜持有 ≥ 4 且在场−离场次日均收 CI > 0」才记 `timing_value`，只赢回撤记 `drawdown_only`，否则 `no_timing_value`。回答的是「水温这个部件本身有没有择时价值」，不是选股问题 |
| **情绪周期状态 (Sentiment Cycle State)** | 每次回测写出的 `market_sentiment_<stamp>.csv` 统计全市场逐日涨停 / 跌停 / 触板 / 炸板 / 最高连板数（生产 `limit_pct` 与触板容差，前复权收盘对前收）。择时基线只用净涨停数（涨停 − 跌停）在过去 250 个交易日的分位：< 20% `ice`、< 50% `ebb`、< 80% `warm`、其余 `climax`，不足 120 个观测日不打标签。变体 `sentiment_follow`（warm / climax 在场）、`sentiment_not_ice`、`sentiment_ice_contrarian` 走与水温变体相同的成本与判定规则。对应游资口径的「赚钱效应 / 亏钱效应」，是研究对照，不是生产闸门 |
| **方案 A 前瞻影子跟踪** | Forward Shadow Mode（#470/#471）：日常漏斗并行计算中证全指（`000985`）MA20 + 1% 缓冲 hurdle 的 `ALLOW`/`BLOCK` 裁决，打标入库并写入研报 `market_regime_shadow`。生产总门控保持关闭（`enable_market_regime_gate=False`，零阻断、零干扰），以无偏前瞻样本检验大盘择时有效性。 |
| **历史原生换手合同** | `date_keyed_native_pct_v1`：Backtest Grid 开启 `pit_turnover` 时，快照保存按日期键取得的原生百分比换手、`turnover_source` 与 `metadata.turnover_pit`。严格回放拒绝旧快照或任一评估日覆盖低于 95%，不填假零，也不用当前股本倒推。未开启时回放不读 `turnover`，EVR 换手下限不生效，默认基线不变。 |
| **候选车道入口过滤** | Candidate Lane Filtering（#467/#472）：通过 `FunnelConfig.blocked_candidate_entry_types` 实现车道级入口拦截与通道降级回退（如弱势水温阻断 `trend_breakout`），使被拦候选彻底不进入统一质量池竞争；生产默认为空元组 `()`，离线 6 通道剪枝消融组 Q 已证伪移除（#648）。 |
| **confirmed 分数校准** | 不再把不同 Wyckoff 触发器的原始分数直接横比；研究组 I 用信号族历史先验与封顶后的形态强度合成可比分数，避免极高原始分主导 Top1 |
| **Treatment exposure** | 消融组相对参照组实际改变的交易键，包括 `(signal_date, code)`、仓位倍率和退出日期；零暴露表示规则没有改变真实成交，不能据此评价收益贡献 |
| **逐次推荐事件收益** | 每条推荐使用该信号日期之后首根可用 K 线的开盘价，不使用同票首次推荐价；必须有开盘前的有效发布时间。H 表示入场后的 H 根观测 K 线，标签未成熟/缺开盘/停牌/开盘涨停/发布过晚均单列，不按零收益或成功样本填充。净收益扣 `round_trip_cost_pct()`；仍非账户成交或超额收益 |
| **无效配置字段** | 声明了但没有消费者的字段；`evr_lookback` / `markup_rs_positive_min` 已移除，旧同名 `FUNNEL_CFG_*` 环境键按未知键忽略，Python 构造参数不再支持。删除不改变信号；默认关闭但有研究、诊断或共享消费者的字段不属于此类 |
| **推荐池累计涨幅** | `/tracking` 组头/摘要的「首次至今」由窗口内该股最早事件价推算；主表每行 `change_pct` 只相对该行入选日收盘。不能把首次至今涨幅归因到每一次重复入选或次日买入 |
| **收益覆盖率** | 同时报请求候选、双端有效价格观测、缺价和低样本日剔除数量；没有有效基准的日期不参与“跑赢指数”结论 |
| **实际成交亏损归因** | 只统计现金组合真正成交的记录，按信号、水温和退出原因汇总成交数、胜率、平均单笔、总盈亏与资本盈亏率；不把未成交信号的纸面收益混进策略结论 |
| **结果上下文切片** | Outcome Context Slices | 推荐事件优先与同日 observation 对齐，缺失时使用 recommendation tracking 自带的水温、信号、行业和轨道；同时输出单维度及“水温 × 信号/行业”成熟样本。多信号候选可进入多个切片，只用于归因，不直接放行交易 |
| **上下文覆盖率** | Context Coverage | 推荐事件成功取得 observation 或 tracking 上下文的比例；报告区分 observation 命中、tracking fallback、当日有 observation 但候选不在观察宇宙、查询失败，并单列水温、信号、行业、轨道和交叉切片的全量/成熟样本覆盖率 |

---

## 3. 漏斗管线 (Funnel Pipeline)

项目的选股流程像漏斗一样层层过滤，从全市场 5000+ 只股票中筛选出少数高确定性标的：

| 层 | 名称 | 做什么 | 典型淘汰率 |
|----|------|--------|-----------|
| **L1** | 基础过滤 | A 股：剔除 ST 股、非目标板块、低价股（收盘 < 2 元）、微盘股（市值 < 25 亿）、流动性不足（20 日均成交额 < 4000 万，另查成交额偏度防脉冲放量）。美股：不设价格/市值/成交额门槛，低价股与仙股一律放行，流动性交由报价层预筛（收盘 ≥ $0.5、日成交额 ≥ 30 万美元、按成交额取前 3500 名）；ST 属 A 股风险警示制度，不对美股/港股判定 | ~60%（美股 ~0%） |
| **L2** | 八通道强度 | 主升、潜伏、吸筹、地量、暗中护盘、趋势延续、加速突破、点火破局分别评估，只保留结构上有资金行为的股票 | ~80% |
| **主线引擎** | Mainline Engine | L1 后并联的主题候选源，基于概念热度、概念映射、主题雷达、财务质量和量价 timing 发现 A 股主线票；全部有效研究条目参与合并，最终 AI cap 不变 | 不提前截 Top3 |
| **候选车道** | Candidate Lane | L1 通过但传统 L2/L4 尚未完全成形的趋势回踩、强承接、平台突破观察样本 | 观察池 |
| **L3** | 行业共振 | 生产全面采用 **Top 5 纯行业单标签共振**（`top_n_sectors: 5`, `use_concept_map: False`），扣费后净均值达 +0.235% ($t=15.57$)，大幅优于旧版多标签概念模式 | ~50% |
| **L4** | Wyckoff 触发 | 生产默认仅启用**三强核心形态**（`Spring` + `EVR` + `TrendPullback`），全市场净均值达 +0.745% ($t=13.64$)；已废弃负超额形态（SOS/LPS/Compression）默认关闭（仅 A 股依据；美股漏斗仍启用这三种） | ~90% |
| **Structure Shadow** | 动态区间观察对照 | 在 L3 候选上比较正式 L4 与动态交易区间的 Spring/LPS/SOS/EVR 命中；区间质量使用测试次数、ATR 归一化宽度和漂移，只写诊断 metrics，不进入正式候选或 BUY |
| **L5** | 退出信号 | 持有期间监控是否出现派发信号（SOW / UTAD）或触发 ATR 动态止损（`max(成本 - 2*ATR, 成本 * 0.90)`），决定是否提前退出。持仓诊断只喂入建仓日之后的价格路径；`buy_dt` 缺失或切不出建仓后 K 线时 fail-closed，不发结构退出，建仓前的高点与暴跌不参与破位判定。新多头 `add` 必须写入合法建仓日；`update` 与成交回填都不得在空账本新建无日期持仓 | — |
| **评分排名** | watch_score | 对通过 L4 的候选股综合打分排序，选 TopN 输出给 AI 研报 | 取 Top3~15 |
| **强势股复盘可交易样本** | Executable Review Cohort | 完整复盘样本中，前一日已通过 L1、次日开盘涨幅不超过 4% 且非一字板的子集；只用于评价候选捕获能力，不改变“当日 >7%、前日 <3%”原始复盘池 | — |

### L2 八通道详解

| 通道 | 英文 | 寻找什么样的股票 |
|------|------|----------------|
| **主升浪** | Markup | 均线多头排列（MA50 > MA200），RPS 动量达标；年线乖离上限已放宽（动量通道约 55%，趋势 L4 约 60%），鱼尾仍拦截 |
| **点火破局** | SOS Bypass | 单日放量突破，要求 RPS120 达到底线，用来捕捉低位突然点火但过滤纯消息异动 |
| **潜伏** | Ambush | 长期强（RPS120 高）但短期弱（RPS50 低），回调到年线附近，专做主升后的首次回踩 |
| **吸筹** | Accumulation | 接近年内低点，振幅收窄，均线胶着，量能萎缩——典型的主力默默收集筹码形态 |
| **地量蓄势** | Dry Volume | 近期出现极端缩量（量能降至 60 日的 5% 分位），说明卖压已被完全消化 |
| **暗中护盘** | RS Divergence | 大盘暴跌时该股拒绝创新低且缩量，说明有主力在暗中托底 |
| **趋势延续** | Trend Continuation | 默认关闭（RFC #486 跨牛熊 6 周期消融证实其为显著负阿尔法）；若手动开启，其已进入强趋势且 RPS/量能达标的主线股 60 日最大回撤不再一票否决，20%–30%标「60日高波动」、30%以上标「60日深回撤」并轻度降低候选排序 |
| **加速突破** | Breakout Acceleration | 站上 MA50 后短期 RPS、涨幅和量能同步爆发，捕捉题材从底部刚扩散的阶段 |

### 主线引擎术语

| 名词 | 含义 |
|------|------|
| **Mainline Engine** | L1 后并联的主线发现模块，解决传统 L2 确认太慢、错过 A 股主线扩散的问题 |
| **主线回踩 MA5/MA10/MA20** | 主升段优先认短均线回踩，再认 MA20；不再只等年线附近 |
| **主线趋势书** | 实盘主仓：主题连续 + 高 RPS + 确认买点 |
| **结构观察书** | Spring/LPS/Compression 等轻仓或观察，默认 5 日兑现 |
| **mainline_active** | 交易模式：允许主题晋级与正式推荐，旁路仍关。生产 env 已把 NEUTRAL 加进禁买名单，故该档实际走 `execution_blocked` |
| **execution_blocked** | 交易模式：水温在 `STEP4_BUY_BLOCK_REGIMES` 里 → 不写正式推荐、不执行新买入，保留 AI/shadow 对照。写入闸门与下单闸门同源，避免「报告说可买、实际买不到」 |
| **执行纪律卡** | 报告顶部固定文案（`execution_playbook`）：闸门/主线优先/时间管理/灾难地板 |
| **时间管理** | 非主线约 5 日时间止盈；主线约 15 日 + 破 MA20 再减 |
| **新仓止损配置** | 当前生产 `STEP4_BUY_HARD_STOP_PCT=5.0`；12% 是代码默认而非线上值。结构候选风险护栏与实际工单止损分层，已有持仓继承已持久化止损 |
| **theme_score** | 概念热度、连续性和主题雷达强度得分 |
| **rotation_watch** | 主题雷达的短周期 Shadow 观察：按 5/10/20 日相对动量、5 日上涨宽度和热度做横截面排序，只进入报告提示，不进入正式候选、推荐或 OMS |
| **cluster_watch** | 主题雷达的政策/机构抱团共振 Shadow 观察：结合主题内 200 日 `MA50 > MA200` 多头排列占比（`bull_alignment_ratio`）、当日放量起跳数与占比（`sync_breakout_count` / `sync_breakout_ratio`）识别同频建仓抱团，仅作为报告与 `capital_migration.clusters` 提示，不参与 `capital_migration_bonus_map` 改分 |
| **squeeze_watch / policy_discovery** | 动态政策自迭代（`integrations/policy_discovery.py`，由 `FUNNEL_POLICY_DISCOVERY_ENABLED` 开关控制，默认关闭底层注入）：由 DeepSeek 解析实时政策快讯与热榜事件，热更新受白名单与词长校验的 `dynamic_aliases`、`boost_themes` 与 `squeeze_themes`；受敲打方向进入 `squeeze_watch` 与 `capital_migration.squeeze` 展示，不污染 `outflow` 候选扣分 |
| **主题确认 vs 轮动提示** | `themes` 表示中长线持续性确认，可供主线引擎使用；`rotation_watch` 与 `cluster_watch` 分别表示短周期升温与同频抱团共振，两者不能替代中长线确认或直接打开市场总闸 |
| **stock_role_score** | 股票在主题内的核心程度、相对强度和趋势位置得分 |
| **quality_score** | 财务质量软评分，优先使用 TickFlow 可取到的 ROE、负债率、营收和利润趋势等字段 |
| **timing_score** | 买点时机评分，检查 MA20/MA50、回踩不破、平台突破、缩量承接等 |
| **主线买点候选** | 主线分、个股角色、质量和 timing 都过关，可进入 AI 复核；是否可买仍由市场总闸和跨日 confirmed 确认决定 |
| **主线观察** | 主题和个股不错，但 timing 尚未满足，只跟踪不买 |
| **research_discovery** | 当次生产 trace、候选、主线和趋势雷达的研究并集，保留发现/信号/拦截/待确认条件；禁买日也展示，不写成推荐或已获 OMS 许可 |
| **by_source / blocker_counts** | 研究发现按来源去重的信号及执行计数、按原因计数；来源与原因可重叠，不能相加。本层未评估confirmed或OMS，零拦截不等于可买 |
| **float_share_snapshot** | 用行情目标日流通股本（股）折算缺失换手率（%）；手单位先乘100，已为股不再换算。不是逐日历史股本，回放需另冻结数据口径 |
| **换手有效覆盖** | 应交易股票的最新日期行存在有限非负换手率；历史有数而最新为空不算，未知成交量单位不估算，缺失不填0；保留95%质量门槛 |
| **persisted_fallback** | 缺少同日有效主题雷达时使用的历史降级快照；必须有合法非未来日期且未超过 TTL，不能覆盖同日有效结果 |
| **过热不追** | 主题很强但短线离均线太远、放量长上影或冲高回落，禁止追高 |
| **一眼结论** | 漏斗和回测报告的首屏摘要，优先展示系统结论、下一步动作及证据是否过关；详细指标后置，视觉强调不改变任何策略语义 |

---

## 4. 板块轮动

### 基本概念

| 名词 | 含义 |
|------|------|
| **申万一级行业** | 申银万国证券制定的行业分类标准，把 A 股分成 31 个一级行业（银行、电子、医药生物、食品饮料等），是 A 股最常用的行业分类体系 |
| **板块轮动** | 资金在不同行业间快速切换的现象。今天资金涌入新能源，明天转向银行，后天又去了半导体 |
| **板块一日游** | A 股特有的极端轮动现象——某个行业今天涨停潮，明天就哑火，换下一个行业表演。实测数据显示 Top3 板块次日重合率仅 14.8%，即 85% 的概率"今天的热门明天就不热了" |

### 板块轮动状态分类

系统根据当日各行业涨跌分布，将市场板块状态归类为 5 种：

| 状态 | 英文 | 含义 | 评分加减分 |
|------|------|------|-----------|
| **共识高潮** | CONSENSUS_CLIMAX | 多个板块同时暴涨，市场亢奋见顶。数据显示 3 日后跌 > 2% 的概率 29.8% | **-0.08**（惩罚追高） |
| **分歧回调** | DISAGREEMENT_PULLBACK | 板块涨跌严重分化，领涨板块开始回调。看似"低吸机会"但实测 3 日胜率仅 50% | **+0.01**（几乎中性） |
| **健康主线** | HEALTHY_MAINLINE | 有一条明确的主线板块持续领涨，其余板块温和跟随。市场最健康的赚钱效应状态 | **+0.03**（鼓励跟随） |
| **派发风险** | DISTRIBUTION_RISK | 领涨板块出现高位放量滞涨特征，主力可能正在派发 | **-0.10**（最大惩罚） |
| **中性混沌** | NEUTRAL_MIXED | 没有明显板块主线，各行业涨跌互现，无序状态 | **0.00**（不加不减） |

---

## 5. 大盘水温 (Market Regime)

通过上证指数的技术指标（MA50/MA200 交叉、均线斜率、单边涨跌幅、市场广度等）判断当前市场整体状态，用于控制仓位大小：

| 状态 | 英文 | 含义 | 新开仓策略 |
|------|------|------|---------|
| **中性** | NEUTRAL | 中性水温，研究与交易许可分开 | 当前生产加入禁买名单，**禁止新开仓**；研究池仍可见 |
| **谨慎** | CAUTION | 中期广度仍强但当日广度转弱，或盘前情绪转弱，尚未进入硬防守 | **最多一只二次确认后的 PROBE，禁止 ATTACK** |
| **过热** | RISK_ON | 短线过热，追新负期望 | **0% 禁止新仓**（只管理旧仓） |
| **恐慌修复候选** | PANIC_REPAIR | 恐慌日后出现价格反弹且当日广度明显修复，但尚未经过次日验证 | **仅观察/修复复核，禁止新仓** |
| **恐慌修复成立** | PANIC_REPAIR_CONFIRMED | 修复候选次日同时通过指数价格与全市场广度确认 | **小额试探准备 (PROBE_READY)，仓位上限5%** |
| **盘中恐慌修复** | PANIC_REPAIR_INTRADAY | 盘中满足暴跌日后强烈反弹且成交量/广度快速回升 | **小额试探准备 (PROBE_READY)，仓位上限5%** |
| **转弱** | RISK_OFF | 均线空头，下行确认 | **禁止新仓** |
| **结构周期** | BULL / TRANSITION / BEAR | 由指数相对 MA50/MA200 与 MA50 斜率定义的中期方向，独立于近 3 日反弹；BEAR 默认映射为 RISK_OFF | **结构熊市禁止普通新仓** |
| **崩盘** | CRASH | 暴跌/广度断崖 | **禁止新仓，只影子观察**（抗跌观察车道 crash_resilience_watch 已因大样本负期望下线） |

### 历史分段记录（不是当前生产晋级依据）

| 水温 | 2025-10 ~ 2026-04 平均收益 | 结论 |
|------|--------------------------|------|
| NEUTRAL | **+1.17%** | 历史片段数字，不足以推导当前可交易或净超额为正 |
| RISK_ON | **-1.54%** | 过热追高亏钱 → **正式禁止新开仓** |
| CRASH | **-3.2%** | 历史片段数字；当前禁止新开仓 |

上述旧片段未在此表声明费用和完整分母，不可作为增益证明。生产交易许可读取市场闸门；研究发现、AI 复核、跨日确认与 OMS 审批必须分别报告。完整验收约束见 [研究与执行验收](docs/A_SHARE_RESEARCH_EXECUTION_ACCEPTANCE.md)。

---

## 6. watch_score 评分公式

传统 Wyckoff 候选通过 L4 后按以下公式综合评分。主线候选使用 `mainline_score`，再和候选车道统一合并排序：

```
watch_score = 0.25 × q20 + 0.20 × q5 + 0.05 × q3
            + 0.20 × dry_q + 0.30 × trigger_q
            + hot_bonus + sector_bonus
```

| 因子 | 含义 | 权重 | 说明 |
|------|------|------|------|
| **q20** | 20 日涨幅在全市场的百分位排名（0~1） | 25% | 中期动量，筛选趋势向上的股票 |
| **q5** | 5 日涨幅排名 | 20% | 短期动量，确认近期在加速 |
| **q3** | 3 日涨幅排名 | 5% | 超短期动量，适应 A 股快速轮动特性 |
| **dry_q** | "缩量程度"排名（量越缩排名越高） | 20% | 缩量说明洗盘充分、卖压枯竭 |
| **trigger_q** | Wyckoff 信号强度排名 | **30%** | **最高权重**，信号质量是选股第一要素 |
| **hot_bonus** | 处于当日热门板块的额外加分 | +0.02 | 板块风口的顺势加成 |
| **sector_bonus** | 板块轮动状态的加/减分 | -0.10 ~ +0.03 | 见上方板块轮动状态表 |

**设计哲学**：传统候选仍以 trigger_q 为核心，主线候选则以主题强度、个股角色、财务质量和 timing 确认为核心。两条路径最终都必须服从大盘水温和跨日 confirmed 二次确认。

---

## 7. 相对强弱指标

| 名词 | 英文 | 含义 |
|------|------|------|
| **RPS** | Relative Price Strength | 欧奈尔 CANSLIM 法则核心指标。一只股票在一段时间内的涨幅超越全市场所有股票的百分位（0~100）。RPS50=90 说明近 50 天收益率秒杀全场 90% 的股票 |
| **RS** | Relative Strength | 个股涨跌幅减去同期大盘涨跌幅，衡量股票相对大盘是领涨还是跟跌 |
| **MA** | Moving Average | 移动平均线。MA50 为 50 日均线，MA200 为 200 日均线（年线）。MA50 > MA200 为**多头排列**（趋势向上） |
| **ATR** | Average True Range | 平均真实波动率。不同股票波动率不同（银行股日均 1%，妖股日均 8%），ATR 用于设定自适应止损线 |
| **乖离率** | Bias | 股价距离长期均线（如 MA200）的百分比距离。偏离过大说明被过度炒作，面临均值回归风险 |

---

## 8. 回测偏差

在理解回测结果时，必须意识到以下两种系统性偏差：

| 偏差 | 英文 | 含义 |
|------|------|------|
| **前视偏差** | Look-ahead Bias | 在历史回测中如果不小心用到了"当时那一刻尚未发生的数据"（比如用今天的市值去过滤 2024 年的股票），就叫"偷看答案"。回测结果会虚高 |
| **幸存者偏差** | Survivorship Bias | 股票池只包含当前仍在上市的公司，那些已退市的"暴雷股"不在回测样本中，会高估策略的安全性 |
| **滚动前推验证** | Walk-forward Validation | 在较早训练窗口选择参数，再把同一参数原样放到后续窗口测试；测试窗口不能重新选参 |
| **交易成本口径** | Trade Cost Model | 现金账户按 A 股实际收费建模：双边佣金（含每笔最低 5 元）+ 双边过户费，卖出侧另征印花税，之外还有买卖两端的滑点摩擦 |
| **开盘现金时序** | Open-before-exit Cash Timing | 验收比较器的显式保守模式：开盘先按有效开盘价配仓，再处理当日未明确时刻的退出，最后收盘估值；不借用未来卖出资金、仓位或收盘价格。旧入口的兼容时序不等于此模式，缺开盘不得填收盘后宣称完整 |
| **涨跌停成交约束** | Limit-move Fill Constraint | 回测按板块涨跌幅判定能否成交：开盘即封涨停（含盘中被砸开的 T 字板）买不到，一字跌停日卖不掉，到期平仓顺延至第一个可成交日 |

**因此**：回测可用于受限条件下的方向研究；是否足以支持参数调整，仍须核对历史时点、费用、分母和跨阶段一致性。样本内净收益提高不等于回撤改善，也不能承诺实盘绝对收益。

---

## 9. OMS 风控相关

| 名词 | 英文 | 含义 |
|------|------|------|
| **OMS** | Order Management System | 订单管理系统。AI 建议不直接下单，执行权在 OMS 的风控引擎手中 |
| **SLTP** | Stop Loss & Take Profit | 止损与止盈的组合退出机制 |
| **NAV** | Net Asset Value | 账户净资产价值。OMS 根据 NAV 分配单次交易预算 |
| **总权益缓存** | Total Equity Cache | `portfolios.total_equity`。持仓/现金写入后按 TickFlow 最新报价重新估值，港美股以 ECB 参考汇率折算人民币；行情不完整时保留旧值并显式告警，不以成本价冒充市值 |
| **盈亏比** | Risk/Reward Ratio | 预期收益与预期风险的比值。如止损 -7% / 止盈 +18% 的盈亏比为 2.57:1 |
| **熔断** | Circuit Breaker | 当市场进入 CRASH 或盘前检测到极端风险（RISK_OFF / BLACK_SWAN）时，OMS 直接冻结买入权限 |
| **Springboard ABC** | 右侧信号三项确认 | 对 SOS / EVR 和趋势候选的成交量、价格与支撑确认。普通弱确认至少 2/3，纯 SOS 正式候选要求 3/3 |
| **水温屏蔽买点** | Regime-Blocked Signal | `AShareEntryResearchPolicy.blocked_confirmed_regime_signals` 列出的（水温, 买点）组合。当前 `BEAR_REBOUND` / `CAUTION` 屏蔽 `trend_breakout`：车道层不产出，Step4、影子账本与回放按执行日水温拦截。空 `benchmark_context` 时 Step4 经 `resolve_step4_gate_regime` 回落 `market_signal_daily`；`step4_from_supabase` 须还原 `primary_signal`/`entry_type` 为 `signal_type`，否则闸门对空串 fail-open |
| **已清仓回合** | Shadow Closed Round Trip | 影子账本里某只票从空仓建仓到再次卖光的一段持有；仍持有的不算。买卖价为按股数加权的次日开盘实际成交价，区间最高/最低取不复权日线、买入日与卖出日两端都含。存于清仓 sell 的 `shadow_events.payload.round_trip`，Web `/shadow` 会员详账与飞书影子账本卡「已清仓」节展示 |
| **结构路由影子标签** | Regime Route Shadow | `benchmark_context.regime_route_shadow`，含路由后的 `regime` 与命中规则 `rule`。只作前瞻观察，不改水温；影子账本计划以 `route:<rule>` 标记 |
| **DETECTED / SURVIVED / VALIDATED / OMS_APPROVED** | 候选状态链 | 依次表示当日结构命中、跨日未失效、需求已经确认、OMS 最终核准。库内 `confirmed` 是 `VALIDATED` 的兼容值；前两层不可下单 |
| **ATR 止损放宽** | ATR Stop Relaxation | 持仓诊断中，根据波动率在上限内降低固定止损线，避免正常洗盘误杀；它只放宽、不收紧，也不取消硬止损 |
| **可卖股数** | Sellable Shares | A 股 T+1 下当日实际能卖出的股数。持仓无分笔明细，买入日期等于当前交易日时整个仓位记为 0，EXIT/TRIM 与强制止损离场都会被拒并顺延到下一交易日。港股 / 美股为 T+0，同日买入仍可卖，不得套用 A 股冻结 |
| **持仓代码** | Portfolio Symbol | 持仓账本 `portfolio_positions.code`：A 股 6 位数字、港股 `NNNNN.HK`、美股 `TICKER.US`（TickFlow 标准）。CLI/Web 写入前规范化；漏斗 OMS 买入空间仍以 A 股为主 |
| **仅止损降级工单** | Stop-only Fallback | LLM 不可用时追加 `HOLD / EXIT` 保护建议，不作废同日旧建议；旧买入建议可与新 `EXIT` 同时留档，不代表自动执行或跨轮冲突已解决。完整 LLM 流程全部持久化成功后仍替代同日旧建议。 |
| **止损持久化失败** | Stop Persistence Failure | 读取组合失败、组合不存在或已匹配持仓更新零行均报失败；成功读取后不存在的新开仓持仓行可跳过。按规范化代码匹配、库内原始代码更新。Step4 作废本轮工单并恢复止损，回滚失败单独上报。 |
| **OMS 整手** | OMS Lot Size | Step4 下单取整单位：A 股 100 股，港美 1 股。港美持仓进入 OMS 后不得再套用 A 股 100 股门槛，否则小仓位止损强制 EXIT 与止损落库会失效 |
| **OMS 人民币口径** | OMS CNY Cash Path | Step4 的 `total_equity` / `free_cash` / 工单 `amount` 按人民币计；港美报价与止损间距先乘汇率再定仓与回笼，避免把美元/港元裸加进人民币预算 |
| **成交回填汇率** | Trade Fill FX | `record_trade_fill` / `portfolio fill` 对港美成交按报价币→CNY 汇率改 `free_cash`，成本价仍记本币；缺汇率 fail-closed，禁止把外币名义金额写入人民币现金 |
| **LLM 决策注释** | LLM Decision Note | `llmdoc/` 中经过版本控制、按工作流/股票代码/有效期选择的咨询性上下文；只能提醒模型复核遗漏风险，不得覆盖实时数据、硬止损、市场闸门、候选准入或 OMS |
| **Step3 研报模型** | Step3 LLM | 漏斗研报主通道默认 Efficiency（低成本兼容通道），失败优先回退 DeepSeek（`deepseek-v4-flash`），再由 Gemini（谷歌大模型）兜底；可用 `STEP3_LLM_PROVIDER` / `STEP3_LLM_FALLBACK_PROVIDERS` 覆盖。研报分类不是买入许可 |
| **漏斗 Gemini 模型** | Funnel Gemini Model | 代码默认与示例环境变量是 `gemini-3.8-flash`。GitHub Actions 实际调用的模型以 secret `GEMINI_MODEL` 为准，secret 未更新时仍是旧模型。请求不带 temperature / top_p / top_k。大盘次日推演把思考档设为 low，避免思考 token 占满输出上限后被静态话术替换 |

---

## 10. 技术/数据源相关

| 名词 | 含义 |
|------|------|
| **tushare** | 国内主流金融数据接口，提供 A 股日线行情、财务数据、指数数据等。有频率限制（500 次/分钟）和 IP 限制（最多 2 个） |
| **标的池行情查询** | TickFlow GET `/v1/quotes?universes=CN_Equity_A`，全A一次取数后本地筛选；不等于逐股查询，也不等于完成尽调。补充代码用逗号分隔的 `symbols` 参数；历史日K默认每批200只（美股通道在 workflow 层压到100），分钟接口上限独立。 |
| **14:55 严格快照** | 独立深跌研究的只读首屏取数：禁代理单次全A GET，先校验覆盖、重复、空值与活跃成交时间，再在同一进程分页读取 ≤−7% 候选。401/403 不重试，旧缓存不能作为实时备用源。 |
| **申万指数 (SW Index)** | 由申万宏源编制的行业指数，tushare 中通过 `sw_daily` 接口获取（注意不是 `index_daily`） |
| **快照 (Snapshot)** | 将一次性拉取的全量股票数据序列化到本地文件（csv.gz），后续回测直接读快照而非再次请求网络，提升速度并避免 API 限制 |
| **前复权 (qfq)** | 以最新价格为基准向前调整历史价格，消除分红送股导致的价格跳空。回测默认使用前复权数据 |
| **外部资金佐证** | 正式候选的 observation 特征：龙虎榜及机构/沪深股通席位、融资融券、大宗交易、个股资金流和沪深股通十大成交。只用于解释与 outcome 复盘，不直接改变漏斗、推荐或 OMS。`north_money` 当前按发布金额保存，不解释为北向净买入。 |
| **应交易覆盖率** | OHLCV 质量门的分母为股票池减去当日确认停牌标的；停牌缺 K 线单列为非交易排除，不再记作接口失败。原始全池缺口仍保留为 `raw_ohlcv` / `fetch_raw_missing` 供审计；换手率、行业和概念映射另有覆盖门槛。 |
| **脏 K 线守卫** | 入口层处理结构不可能的 bar：`high<low`、最高价低于实体、最低价高于实体、价格非正、成交量为负。分析入口留行并把脏值置空；漏斗批量拉取才丢 bar。默认 `OHLCV_DIRTY_BAR_GUARD=1`。不改漏斗阈值。 |
| **时点裁切 (as-of / PIT)** | 显式回放（`END_CALENDAR_DAY`）时，A 股漏斗只保留截止日及以前的日线和已公告财务；当天无 bar 的票整只丢掉，无日期财务直接丢弃。周日定时不算回放，不裁 K 线/财务；市值/概念热度仍可按「截止日早于今天」走历史接口。网格回测本身按日切片，不走这条。 |

## 11. 信号反馈闭环

```mermaid
flowchart LR
  A["L4 信号"] --> B["Observation<br/>观察样本"]
  B --> C["Outcome<br/>未来收益/回撤"]
  C --> D["Health<br/>信号健康度"]
  D --> E["Registry<br/>启停状态"]
  E --> F["Dynamic Policy<br/>下一轮配额"]
```

| 名词 | 含义 |
|------|------|
| **Observation** | 某日某股票触发某个 L4 信号的原始样本，落在 `signal_observations`。 |
| **Outcome** | Observation 之后 1/3/5/10/20 日的收益和最大回撤，落在 `signal_outcomes`。 |
| **Health** | 按信号类型聚合后的胜率、均值收益、样本数和权重，落在 `signal_health_daily`。 |
| **动态影子晋级** | 将当日候选的基础影子分与同信号、同水温的历史健康度合成动态分；通过结构、样本和风险清单后，只获得 Step3 复核席位，不等于正式推荐、跨日确认或 OMS 买入许可。 |
| **当日盈亏 (same-day P&L)** | 现价相对前收盘的浮动盈亏；不是相对建仓成本。`buy_dt` 在成交回填里是 T+1 最近买入日（当日加仓会刷新），不能用来判断整仓今开，故有昨收时一律 vs 昨收；仅昨收缺失时才用今开成本兜底。金额按持仓本币×人民币汇率。账本当日盈亏是各持仓当日盈亏之和，现金记 0，因此不等于「今日净值 − 昨日净值」（后者含同日买卖现金流）。由 16:05 `nav_snapshot` 写入 `daily_nav.day_pnl` / `position_day_pnl`，Step4 Telegram 工单回读展示。 |
| **影子账本 (paper shadow ledger)** | 漏斗成功后的纸面对照账户，账户号 `USER_SHADOW:<uuid>`。盘后按 Step4 同口径买许可写下夜 `next_open` 计划，次日开盘价成交，遵守 T+1 / 整手 / 涨跌停 / 费用。只写 `shadow_*` 表，绝不写 `USER_LIVE` 的 `portfolios` / `portfolio_positions` / `trade_orders` / `daily_nav`。飞书卡标题必须带「影子账本 / paper」，与 `ic_shadow`、动态影子分不是同一概念。持仓区只列 `shadow_positions.shares > 0` 的开仓；逐只**净收益**是盯市浮盈 `shares * last_mark − shares * avg_cost`（`avg_cost` 已摊入买侧费用），百分比分母为 `shares * avg_cost`。已平仓不进持仓列表，改列在卡片末尾「已清仓」节。账户行的现金/净值/市值/**累计**（权益 − 初始资金）口径不变。此数不是实盘 `当日盈亏`（相对昨收），也未扣尚未发生的卖费。Web `/shadow` 只读 `USER_SHADOW:*`：未登录只进登录页；登录后非会员只拿橱窗 DTO（净值曲线、区间收益、回撤、粗胜率、开仓只数、板块标签），有效星球会员才拿日净值与开平仓流水；服务端按会员身份裁剪，不靠前端藏字段。 |
| **Registry** | 信号生命周期表，控制信号是 `ACTIVE`、`WATCH`、`EXPERIMENTAL` 还是 `RETIRED`。信号级 `status` 以全局行（`regime=""` / `ALL`）为准；regime 拆分行只承载精确权重并跟随全局生命周期。 |
| **Shadow Run** | 动态策略旁路演练：真实推荐不变，只记录动态策略会新增或移除哪些候选。 |
| **Dynamic Policy** | 根据信号健康度、registry 和市场广度，动态调整 Trend / Accum 候选配额。 |
| **推荐价 / initial_price** | 该行入选日的收盘价（事件价）。同一股票跨日再入选会新增一行，不再粘住首次价。`change_pct` 相对该事件价；MFE/MAE 仍按该行事件日独立计算。股票级「首次至今」只在 `/tracking` 组头/摘要里由最早事件价推算。 |
| **复盘窗口入选次数** | Web `/tracking` 窗口内唯一 `(code, recommend_date)` 的数量；同股同日的 tracking 与 pending 数据源不重复计数。覆盖股票数另按 `code` 去重，两者不应混用。 |
| **形态入表观察** | 当日 L4 中 Springboard A/B/C 至少满足 2 项、并写入 `recommendation_tracking` 的跟踪样本。同一股票有多个达标信号时按代码合并为“双/多 Wyckoff 形态共振”，`signal_types` 保留全部信号。飞书卡列出全部名称（旁路/主线同样不写「另 N 只略」）；超长由 `split_lark_md` 拆多卡，不静默截断。它用于后续复盘，不等于 Step3 送审、`VALIDATED` 或 OMS 买入核准。 |

---

## 12. 盘中分析指标 (IntradayProfile)

系统通过 1m/5m/15m 分钟线，在盘中对标的做实时结构化评估。日线负责"买什么"，分钟线负责"这一刻该不该动手"。

### 位置类（此刻价格在哪）

| 名词 | 英文 | 含义 |
|------|------|------|
| **VWAP** | Volume Weighted Average Price | 成交量加权平均价。代表今天所有参与者的平均持仓成本。价格在 VWAP 上方 = 今天的买方整体盈利、主力不急出；在下方 = 买方被套，存在抛压 |
| **VWAP 偏离** | vwap_pos | 当前价相对 VWAP 的偏离百分比。正值 = 在 VWAP 上方，负值 = 下方 |
| **日内位置** | close_pos | 当前价在今天最高-最低之间的位置（0=日低, 1=日高）。收盘靠近日高 = 买方控局；靠近日低 = 卖方压制 |

### 方向类（往哪走、走多快）

| 名词 | 英文 | 含义 |
|------|------|------|
| **短周期趋势** | trend_short | 5m 级别的价格方向（up/flat/down）。用最近 8 根 5m bar 收盘价的线性回归斜率判断 |
| **中周期趋势** | trend_mid | 15m 级别的价格方向。同上逻辑，窗口更长 |
| **30 分钟动量** | momentum_30m | 最近 30 分钟的价格涨跌幅%。衡量瞬时力量 |
| **15 分钟动量** | momentum_15m | 最近 15 分钟的价格涨跌幅%。更短窗口，对尾盘突变敏感 |

> **趋势 vs 动量**：趋势看"一段时间整体方向"（平滑），动量看"最近这一截涨跌幅"（尖锐）。趋势向上 + 动量为负 = 正常回踩；趋势向下 + 动量为正 = 反弹但未转势。

### 成交行为类（钱往哪流）

| 名词 | 英文 | 含义 |
|------|------|------|
| **量能分布** | volume_concentration | 今天的成交量堆积在高位还是低位。`high` = 大部分成交发生在价格上半区（买方愿意追高），`low` = 成交堆在低位（高位无人接盘） |

### 威科夫验证类

| 名词 | 英文 | 含义 |
|------|------|------|
| **Spring 质量** | spring_quality | 日线检测到 Spring（跌破支撑后收回）时，分钟线验证收回速度。5 分钟内收回 = 90 分（假跌破/主力洗盘）；30 分钟才爬回 = 30 分（可能真跌破） |

### 综合评分

| 名词 | 英文 | 含义 |
|------|------|------|
| **盘中强度** | strength_score | 将上述所有特征加权汇总为 0-100 分。VWAP 位置权重最高（±12），其次是日内位置（±10）和动量（±8）。基准分 50，>70 偏强，<30 偏弱 |

## 13. 研究假设（Research Hypothesis）

对策略规则为什么可能有效、适用范围、信号定义和失效条件的可追踪声明。通过
`research_hypothesis` 关联回测、归因和 shadow 证据；`validated` 表示研究证据通过，
不等于自动获得正式交易权限。研究状态只能通过受控 `transition` 改变；从 `testing` 晋级
`validated` 必须同时具备跨周期回测和参数稳定性通过证据。

**参数孤岛（Parameter Island）**：只有某一个精确参数组合表现好，而相邻的持有期、止损、止盈或
移动止盈组合明显失效。系统要求稳健锚点附近至少覆盖两个单参数邻居，并让至少一半邻居同样跨周期
为正，避免把偶然拟合当成稳定策略。

## 14. Conversation Turn / Resume

| 名词 | 含义 |
|------|------|
| **Turn / ActiveTurn** | 一次用户提交触发的对话轮次，含 `user_text`、`TurnPhase`、失败信息与可选 checkpoint。安卓对标：带生命周期的 Job + SavedState。 |
| **TurnPhase** | `idle` → `submitted` → `running` → `streaming` / `tool_running` / `awaiting_user` → `completed`；或 `cancelling` → `cancelled`；或 `failed`。 |
| **ConversationSession** | CLI 会话控制器（≈ ViewModel）：拥有 `ActiveTurn`、`input_queue`、`steering_queue`，把用户文本仲裁为意图，并把 Runtime 事件映射为 phase。 |
| **ResumeTurn** | 在 `failed`/`cancelled` 后输入短「继续」：重试**同一句用户问题**（可带 soft/hard checkpoint），不是续 workflow。 |
| **ResumeWorkflow** | 短「继续」且无 Failed turn handle、存在可续 workflow 时，展开为 `继续 workflow wf_…`。显式 `继续 workflow wf_xxx` 始终走 workflow。 |
| **Soft checkpoint** | 失败前已完成工具的摘要，Resume 时注入 `<turn-resume-context>`，减少重复只读调用，**不是**断点续跑。 |
| **Hard mid-tool resume** | `TurnCheckpoint`（messages 切片 + `completed_tool_call_ids`）；`AgentRuntime.run_stream(resume_from=...)` 跳过已完成 tool_call。写操作需重新确认，不可盲目 skip。 |
| **TurnOutcome** | Runtime 终态事件：`done` / `turn_cancelled` / `turn_failed`（含 `failure.kind`）。Session 只认这些终态，不再靠 generator 静默结束。 |
| **prepareToolCall** | 工具执行前的统一预检（存在 / schema / scope / 过早提问）；失败以结构化 `code` 回灌模型，不进入 handler。安卓对标：`PackageManager` resolve + permission 检查后再 `startService`。 |
| **Steering** | 忙时注入本轮新指令（`!…` / `/steer`），经 `steering_queue` 在下一跳 model 调用前写入 messages；与排队到下一 turn 的 `input_queue` 不同。安卓对标：改正在跑 Job 的参数，而不是再 enqueue 一个新 Work。 |
| **follow-ups（TUI）** | Agent 忙碌时普通输入进入 `input_queue`，输入框上方列出待发跟进。边框与标题用 `_UI_PALETTES.brand`（品牌主色：transparent 为 ANSI yellow / 终端标准黄，暗色主题琥珀金 `#e6b450`，浅色主题深金 `#9a6700`）。`enter` 立即排队；↑ 把最近一条用户跟进拉回编辑；esc 清空草稿或丢掉队尾跟进。与 Steering 分层。 |
| **Auto-continuation** | 模型停了但工作未完时由 `decide_agent_loop` 自动注入续跑 prompt（截断 / 轮次上限 / 未完成必需工具），最多 2 次；与用户「继续」ResumeTurn 分层。 |
| **FallbackProvider** | Provider 层自动切换备用模型；TUI 状态栏显示实际活跃模型，无效备用配置不会掩盖默认模型的原始可恢复错误。与用户主动 ResumeTurn **分层**，不混为一个概念。 |
| **output tok/s** | 输出生成速率：`output_tokens / generation_seconds`。`generation_seconds` 只累计模型生成窗口（首个 text/thinking delta → 该段 stream/step 结束），多步 tool 循环**不含**工具执行时间。Web 用量横幅末尾标为 `Xs gen`（模型窗口）；CLI footer 末尾 `elapsed` 仍是整轮墙钟。 |
| **cache hit rate** | 提示缓存命中率：`cache_read_tokens / input_tokens`。仅当 provider/网关实际回报了 cache 字段时展示（含 0%）。Anthropic 原始 `input_tokens` 不含 cache，CLI 先归一化为 `input + cache_read + cache_write`。DeepSeek 优先用 `prompt_cache_hit_tokens`。与沙箱 CPU/网络 `usage` 无关。 |
| **stream_chunk_timeout_seconds** | CLI 模型流式空闲超时（秒，默认 120，范围 10–600）：相邻 chunk 间隔（含 TTFT）超限则中断。写入 `~/.wyckoff/wyckoff.json`，控制面板可改。 |
| **tool_timeout_seconds** | CLI 单工具执行超时（秒，默认 60，范围 5–300）。写入 `wyckoff.json`，控制面板可改。与模型空闲超时独立。写工具与 `research_hypothesis` 变更 action 禁用该超时，避免 ToolSurface 放弃式取消后双写。 |

## 15. Web 运行边界

| 名词 | 含义 |
|------|------|
| **Hono Middleware** | Cloudflare Worker API 的请求处理链。公共链负责请求 ID、安全响应头、CORS 和请求体限制，路由链再执行 JWT 鉴权、限流和业务校验。 |
| **Redis 临时协调状态** | 使用 Upstash Redis REST 保存可过期的用户请求额度、每日沙箱 CPU 用量和短期 Agent Run 结果，使不同 Worker 实例看到一致状态；Redis 不保存持仓、订单、交易信号或长期审计真相。 |
| **本地软限流** | 未配置 Redis 或 Redis 临时故障时，单个 Worker 实例内的保护计数。实例回收或扩容后不保证全局一致，响应头通过 `local` / `local-fallback` 明确标识。 |
| **Workers Logs** | Cloudflare Worker 免费日志：未捕获异常和 `console.error` 进控制台，约保留 3 天。不写 Supabase。 |
| **Web Analytics** | Cloudflare 免费网站统计：匿名 PV/UV 和页面访问。可在 Pages 项目里打开，或用公开构建变量 `VITE_CF_WEB_ANALYTICS_TOKEN` 注入 beacon。不做按钮点击率。 |
| **星球会员（Planet Member）** | 已在 `planet_members` 表绑定且未过期的登录账号。会员可使用形态跟踪、策略归因、云端持仓、隔离研究计算、手机遥控和影子纸面账详账等共享云端能力；会员身份不会自动写入用户的私人模型或数据源 Key。云端持仓的 INSERT/UPDATE/DELETE 在 RLS 层也要求有效会员（见 `print_portfolio_rls_membership_ddl.py`），不能只靠 `/api/portfolio` 门控。 |
| **Clarity（星球会员）** | Microsoft Clarity 点击热力图/录屏。只对有效星球会员加载，默认项目 `y6albpfin1`，可用 `VITE_CLARITY_PROJECT_ID` 覆盖。事件进 Clarity，不写业务库。 |
| **新闻打点 / News chart overlay** | 单股分析页和 `analyze_stock` 诊断上的读盘叠加层：用规则过滤东方财富个股新闻，把业绩/监管/股东/交易事件对齐到交易日并标在 K 线上。不进漏斗、不改候选、不构成买卖依据。 |
| **斐波那契画线** | 公开 Web 页 `/fib`，侧栏在「投研终端」，不要求登录或星球会员。K 线和水平线画在同一套前复权日 K 上（lightweight-charts）。免费 TradingView 组件不能官方画线，也读不到价格像素，所以不用它当底图再叠一层。区间默认约 120 个交易日，也可改当月、6 个月、1 年、3 年。价位按该窗口最低到最高向上量（与 `channel_geometry` 的黄金分割房间同一方向）：38.2% 到 100% 是赚钱空间，78.6%–100% 是供给区，161.8% 是扩展目标。只是读盘参考，不进漏斗、不产生买卖指令。 |
| **筹码分布与锚定 VWAP（VPVR & AVWAP）** | 单股分析页（`/analysis`）、读盘室 K 线图与 `analyze_stock` 个股诊断上的量价成本带能力（`core/volume_profile.py` 与 `@wyckoff/shared` 同构实现）。默认 120 日窗口、24 桶三点求积平滑与 40 日半衰期换手衰减，在 K 线右侧绘制横向筹码柱、70% 价值区 `VAL~VAH` 半透明带与 `POC` 控制线（识别 `HVN` 密集带与 `LVN` 真空区），并从阶段高点/低点引出双锚定前复权典型价 VWAP 成本曲线。纯读盘与个股诊断参考，不改变生产漏斗候选或 OMS 决策。 |
| **web_search（读盘室）** | DeepSeek Responses API 的服务端联网搜索工具；在读盘室使用官方 `deepseek-v4-flash` 或 `deepseek-v4-pro` 时注入。用于公开网页/舆情检索，不替代行情与持仓工具；搜索证据仅当轮有效。与 CLI 本机 CDP `browser_research`、以及下面的独立 Search/Fetch 都不是同一条路径。 |
| **deepseek_web_search / deepseek_web_fetch** | DeepSeek 独立 Search（`POST /v1/tools/search`）与 Fetch（`POST /v1/tools/fetch`）。有效星球会员的设置里有官方 `https://api.deepseek.com` 的 DeepSeek Key，且当前轮没有 Responses `web_search` 时，读盘室才注册这两个工具，供非 Responses 模型调用。代理域名上的 Key 和非会员不启用。Search 返回标题、链接、短摘要和长摘要（默认 5 条，工具最多 10 条，不取正文）；Fetch 把单个 http(s) URL 转成 Markdown，且只放行本次请求里 Search 返回的 URL。各约 5 元/千次成功请求，空结果、失败和超时不计费；账号级各 5 QPS。 |
| **DeepSeek V4 思考策略** | 仅官方 DeepSeek V4 端点启用 `thinking` / `reasoning_effort`。读盘室主 Agent 使用 `high`，网页专项报告和后台结构化任务使用 `low`，读盘室嵌套 Chat 调用使用 `off`；TUI/桌面可在 `off/low/high/max` 中配置。无工具报告不会回传会被官方忽略的 `reasoning_content`：纯推理截断时提高预算重试，有正文时只按正文续写；工具型 Agent 才完整回传推理。 |
| **browser_research（CLI）** | TUI/CLI 专用公开网页检索：Playwright 附着本机 Chrome CDP。CDP 未就绪时弹窗授权，同意后自动拉起独立调试 Chrome（`~/.wyckoff/chrome-cdp`），授权本会话有效；可用 `/browser start|status`。 |
| **观察篮临时行情** | 读盘室按当前问题选取观察篮标的后拉取的 TickFlow 快照；浏览器缓存有效期为 45 秒，只作本轮模型上下文，不写入 Redis、持仓或信号表。 |
| **Agent Run** | 一个按 Supabase 用户隔离的短期执行记录。当前只支持 `python_research`：提交后先返回 `queued`，由 Cloudflare Queue 消费并转为 `running`、`completed`、`failed` 或 `cancelled`；结果在 Redis 中自动过期。读盘室工具与 REST 端点复用同一记录。 |
| **Agent Run 队列** | `wyckoff-agent-runs` 是单并发、单消息批次的 Cloudflare Queue 消费者。瞬时基础设施故障最多自动重试三次，之后转入 `wyckoff-agent-runs-dlq` 并把对应记录标为失败；Python 脚本非零退出是业务失败，不自动重跑。 |
| **执行沙箱** | 执行 Agent 生成代码的临时 Vercel Sandbox。当前固定禁用外网与持久化，不注入业务密钥，结束后永久删除；读盘室仅在用户确认后执行，并再次校验星球会员身份、创建次数及累计 CPU 额度；Cloudflare Worker 只承担鉴权、编排和结果返回。 |

## 16. 定时调度与写操作审批

| 名词 | 含义 |
|------|------|
| **调度 daemon** | `wyckoff daemon --foreground` 常驻进程，由 macOS launchd 保活（`com.wyckoff.daemon`）。读 `~/.wyckoff/schedules.json`，每分钟检查 cron 是否到期。UI 关闭后定时任务仍会跑；这是它与 TUI 内 60 秒定时器的根本区别。 |
| **单例锁** | `~/.wyckoff/daemon.lock` 上的 `fcntl.flock`。用 flock 而非 PID 文件，因为 PID 会被系统回收从而误判进程存活。daemon 持锁期间 TUI 检测到后**让出调度权**，只做展示，避免重复触发和 `last_fired` 互相覆盖。 |
| **补跑（catch-up）** | 定时器被长任务拖延时，`pending_check_minutes` 回溯最多 15 分钟内被跳过的 cron 分钟并补触发。上次已检查的那一分钟不再重算，避免同一任务触发两次。 |
| **auto（自动放行）** | 写操作风险分级最低档，按**工具身份**而非参数字段判定：目前仅 `set_stop_loss`。安全性来自该工具签名只接受 `code` / `stop_loss` / `items`，根本不能改股数、成本或现金；靠「检查参数里没有别的字段」防不住批量 `items` 把动作藏在数组里。`update_portfolio` 永远不是 auto。 |
| **review（待审）** | 需要人看一眼的写操作：小额买入成交回填、常规持仓更新、`exec_command`、`write_file`。入待批准队列，不阻塞对话继续。 |
| **confirm（二次确认）** | 最高档：卖出成交回填、不可逆动作（`sell` / `remove` / `delete` / `clear` / `delete_records`），或名义金额超过净值 5%。批量 `items` 逐项判定并取最高档，合计金额也参与阈值比较。 |
| **待批准队列** | `~/.wyckoff/approvals.db`（SQLite，权限 0600）。daemon 无人时保存 review / confirm 调用的精确参数，并记录入队时的 `user_id`。`approve list` 展示脱敏参数；`approve ok/no` 要求当前登录账户与该项一致，再经正常工具注册表执行并记录结果；失败不自动重试，避免重复成交或跨账户误写。 |
| **审批过期** | 待批项 12 小时后自动转 `expired` 且不可批准。这不是清理策略而是安全要求：隔夜批准的调仓会按旧价成交。 |
| **queued（入队回执）** | 工具闸门的第四种回执，与 `deny`（用户明确拒绝）和 `timeout`（弹窗无人应答）分开。措辞必须明确「已提交审批、不是拒绝」，否则模型会把用户从未做过的决定写进回复。 |
| **set_stop_loss** | 只写 `stop_loss` 列的窄工具。`update_portfolio` 没有 `stop_loss` 参数（止损另由 `update_position_stops` 在 `server_job` 上下文写入，供 Step4 用），所以补录缺失止损必须用这个。云端走用户 JWT，本地镜像到 SQLite，只 UPDATE 不新建持仓。daemon / `wyckoff run` 必须先恢复 CLI 登录态，否则会落到 `USER_LIVE:local` 而不是云端持仓。 |
| **WYCKOFF_MCP_ALLOW_WRITES** | MCP 入口写操作开关，默认关闭。MCP 没有任何人机确认环节，放行等于让任意 MCP 客户端绕过审批直接改持仓，因此默认拒绝而非默认允许。显式设为 `1` 才承担风险。 |
| **CHAT_TOOL_APPROVAL_SECRET** | Web 端审批签名专用密钥，建议独立配置。迁移期缺失时对 `SUPABASE_SERVICE_ROLE_KEY` 做单向、域分离的 SHA-256 派生，只把派生值用于审批签名，不直接复用或传播能绕过 RLS 的原值。两者都缺失时拒绝启动聊天。 |

## 17. 外部 MCP 接入（客户端方向）

| 名词 | 含义 |
|------|------|
| **两个方向** | `mcp_server.py`（兼容入口）与 `integrations/public_mcp/`（实现）是本项目**作为 server** 被 Claude Desktop / Cursor 连接；`cli/mcp_client.py` 是本项目**作为客户端**去连第三方 server。两者工具集不同、审批路径不同，不要混谈。 |
| **配置即信任边界** | 接入一个外部 server 等于允许在本机 spawn 它的命令。因此 `~/.wyckoff/mcp_servers.json` 只由用户手写，模型不能新增 server，新增条目默认 `enabled: false`；文件权限固定为 0600。 |
| **工具前缀** | 外部工具统一命名 `mcp__<server>__<tool>`，避免与原生工具撞名。前缀在读写判定时会被剥掉，所以 server 名叫 `deploy` 不会让它的只读工具被误判为写。 |
| **写工具启发式** | MCP 的 `annotations` 是可选的，server 不保证声明副作用。判定顺序：`readOnlyHint=True` → 读；`destructiveHint=True` → 写；工具名含 create/delete/update/send/deploy 等动词 → 写；**其余一律按写**。判错代价不对称：把读当写只多一次确认，把写当读是静默执行了副作用。 |
| **外部工具永不 auto** | 外部写工具映射到 `review` 档，进待批准队列。`AUTO_TOOLS` 只含 `set_stop_loss`，daemon 无人监督时不会执行任何第三方写入。 |
| **失败隔离** | 某个 server 连不上（命令不存在、进程立刻退出、协议超时）只把它自己标为不可用，不影响原生工具和其他 server。SDK 的失败以 `ExceptionGroup` / `FileNotFoundError` 形式抛出，不总是 `McpError`，所以捕获必须宽。 |
| **stderr 重定向** | `stdio_client` 默认把 server 的 stderr 灌到本进程 stderr，会搅乱 Textual 画面。统一重定向到 `~/.wyckoff/logs/mcp-<server>.log`。 |
| **同步桥接** | MCP SDK 只有 async API，而 `ToolRegistry.execute` 是同步的。唯一可行写法是 anyio `start_blocking_portal()` + `portal.wrap_async_context_manager()`；手工 `AsyncExitStack` 配 `portal.call` 会抛 "Attempted to exit a cancel scope that isn't the current task's"，因为 cancel scope 必须在创建它的 task 里退出。 |
| **env 白名单** | `stdio_client` 只继承 `HOME/LOGNAME/PATH/SHELL/USER`，server 需要的 API key 必须在配置的 `env` 里显式给出。 |
| **描述截断** | 外部工具描述会进 system prompt，等于第三方能往模型上下文里写字。描述截断到 600 字符并加 `[外部 MCP: <server>]` 前缀标明来源。 |

## 18. 低波机构静默慢牛（Slow-Bull / FIP Engine）

> 在每日主漏斗（`workflows/wyckoff_funnel.py`）L1 之后**并联运行**、同时支持 `screen_stocks`、`scan_slow_bull` 与 `scripts/scan_slow_bull.py` 的中线（`20~60` 个交易日）只读研究轨道（`core/slow_bull_engine.py`）。复用主漏斗当日 OHLCV 与财务截面直接输出到飞书日报独立【中线机构慢牛底仓】模块、`research_discovery` 与 `review_trace`，与短线 `Step3(8席)/Step4(5日OMS)` 及盘中雷达完全解耦；所有标签均为 `research_only=True`、`new_buy_allowed=False`。

| 名词 | 含义 |
|------|------|
| **slow_bull_emerge（阶段 A）** | 刚启动埋伏主信号（`StageA_Strict`）：前期 60 日低波动窄幅横盘（箱体 ≤ 24%、振幅 ≤ 3%）、`MA20/MA60` 粘合后温和站稳抬头、相对沪深300强弱线创 60 日新高、`vol_ratio_10_60prior ∈ [1.20, 1.85]`、`RPS50` 由 `[25, 55]` 抬升至 `[65, 85]`、近 15 日最大单日涨幅 ≤ `3.5%` 且零涨停。2020-07~2026-11 全市场 PIT 实证具备全天候扣费净超额 |
| **slow_bull_pullback（阶段 B 回踩）** | 在途慢牛缩量低吸信号：40 日对数价格线性拟合度 `log_r2_40 >= 0.80`、涨幅 ≥ 8%、阳线占比 ≥ 55%、40 日零涨停且最大单日 ≤ 4.5%、日均振幅 ≤ 3.0%、40 日回撤 ≤ 5.0%、`MA5 > MA20 > MA60`，等待单日缩量（`vol_ratio_1_20 < 0.80`）回踩 `MA5/MA10` |
| **slow_bull_watch** | 满足阶段 B 在途慢牛趋势条件但尚未出现缩量回踩买点的跟踪观察池 |
| **log_r2_40 / FIP ID** | 近 40 个交易日对数收盘价相对交易日序号的一元线性拟合决定系数（乘斜率符号）及信息离散度（FIP ID = `sign(ret40) × (阴线率 - 阳线率)`），用于过滤高波动脉冲假慢牛 |
| **Moat_Full（机构护城河）** | 中大盘高流动性与基本面底线：总市值 ≥ 150 亿、20 日均成交额 ≥ 1.5 亿且中位数/均值比 ≥ 0.45、换手率 ≥ 0.30%；按报告期 `period_end` 年化 `ROE >= 6%`、非金融行业（豁免银行/保险/证券/多元金融）资产负债率 ≤ 80%、经营现金流/营收 > 0 或股息率 `dv_ttm >= 2%` |
| **tech_rotation_warning** | 当创业板指近 20 日涨幅 ≥ 12% 且跑赢沪深300 ≥ 6%（配合两市放量）时触发的风格抽血预警，提示压缩阶段 B 静态慢牛底仓、优先保留阶段 A 刚启动标的 |

## 对外 MCP 契约

工具发现与业务执行分离；可握手不代表所有工具免认证。写入默认拒绝，业务错误映射为 `isError`。详见 [PUBLIC_MCP.md](docs/PUBLIC_MCP.md)。
