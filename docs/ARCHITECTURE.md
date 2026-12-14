# 系统架构

[← 返回 README](../README.md)

> 本文是当前架构、数据表、Actions 与缓存口径的事实文档。
> 策略逻辑见 [`../README_STRATEGY.md`](../README_STRATEGY.md)；**实盘操作**见 [`OPERATOR_PLAYBOOK.md`](OPERATOR_PLAYBOOK.md)；A 股链路见 [`A_SHARE_FUNNEL_FLOW.md`](A_SHARE_FUNNEL_FLOW.md)。

## 系统全景

```
     ┌──────────────┐  ┌──────────────┐  ┌──────────────┐  ┌──────────────┐
     │ React Web    │  │  CLI (TUI)   │  │  MCP Server  │  │  GitHub      │
     │ (CF Pages)   │  │  Terminal    │  │  (stdio)     │  │  Actions     │
     └──────┬───────┘  └──────┬───────┘  └──────┬───────┘  └──────┬───────┘
            │                 │                 │                 │
            ▼                 ▼                 ▼                 ▼
     ┌─────────────────────────────────────────────────────────────────────────────────┐
     │                              Agent Brain                                        │
     │              React: Vercel AI SDK · CLI: AgentRuntime · MCP                     │
     │                                                                                 │
     │  CLI 21 tools · Web 13 tools · MCP 15 tools — 按通道权限编排                      │
     │  提示词驱动规划 — 复杂任务先列步骤再执行                                          │
     └──────────────────────────────┬──────────────────────────────────────────────────┘
                                    │
          ┌─────────────────────────┼──────────────────────────────┐
          ▼                         ▼                              ▼
   ┌─────────────┐         ┌──────────────┐              ┌──────────────┐
   │ Core Engine │         │ LLM          │              │ Storage      │
   │             │         │              │              │              │
   │ Funnel      │         │ Gemini  ★    │              │ Supabase     │
   │ Diagnostic  │         │ Claude       │              │ SQLite 本地  │
   │ Strategy    │         │ OpenAI       │              │  (离线缓存)  │
   │ Signal      │         │ DeepSeek     │              │ CF Pages     │
   │ Sector      │         │ Qwen/兼容端点│              │  (边缘代理)  │
   │ Holding     │         │ 智谱/火山    │              └──────────────┘
   └──────┬──────┘         │ Minimax      │
          │                │ 1Route       │
          ▼                └──────────────┘
   ┌─────────────┐
   │ Data Sources│
   │             │
   │ tickflow ★  │
   │ tushare     │
   │ akshare     │
   │ baostock    │
   │ efinance    │
   └─────────────┘
```

## React Web App（Cloudflare Pages）

### 架构概览

```
浏览器 (React SPA)
  │
  ├─→ Supabase (Auth + DB)     ← Auth、星球会员、配置、持仓、复盘表等仍按 RLS 直连
  │
  ├─→ 同源 /api/chat|settings|portfolio|shadow-ledger|agent-runs|remote
  │       │
  │       └─→ Pages Function fetch() 反代到完整 wyckoff-api Worker（不缓冲 SSE）
  │
  ├─→ /api/llm-proxy/*         ← 兼容代理，用于行情/LLM 直连能力
  │       │
  │       └─→ X-Target-URL 头指定目标 → TickFlow / Tushare / DeepSeek / OpenAI / 1Route / ...
  │
  └─→ 静态资源 (CF Pages CDN)
```

**为什么需要 API 层与边缘代理？**

读盘室主链路已经后端化到 `web/apps/api/src/routes/chat.ts`：独立 `wyckoff-api` Worker 通过 `worker-chat.ts` 注入沙箱工具，负责读取用户模型配置、执行工具、限流、返回 UIMessage stream，并通过 Vercel AI SDK 的 approval parts 约束 `execute_portfolio_update`。生产 React 只请求 Pages 同源 `/api/*`，不直连 `*.workers.dev`：国内浏览器能打开 `pages.dev`，但常访问不了 `workers.dev`，单股分析走的 `/api/llm-proxy` 因此可用，读盘室和设置连通性测试却会 `Failed to fetch`。`web/functions/api/[[path]].ts` 在边缘用 `fetch()` 把 `/api/chat`、`/api/settings`、`/api/portfolio`、`/api/shadow-ledger`、`/api/agent-runs`、`/api/remote` 反代到完整 Worker；`/api/shadow-ledger` 在生产 Worker 尚未挂上该路由（预发常见 404）时回退到 Pages 兼容 app，原样转发 `Authorization` 与 WebSocket 升级头，不缓冲 SSE / UIMessage 流。 Web `/shadow` 与其它业务页一样走 AuthGuard：未登录只进 `/login`。登录后非会员看橱窗，有效星球会员看详账。这不需要新的自定义域名，也不需要改 Cloudflare Dashboard；Worker 源站默认已是公开的 `https://wyckoff-api.yongkai-wang.workers.dev`，Pages 可用可选变量 `WYCKOFF_API_ORIGIN` 覆盖。Service Binding 是后续优化，不是这条路径的前置条件。`web/apps/api/src/pages.ts` 仍是不含沙箱工具、不挂载 `/api/agent-runs` 的兼容 app，只供测试，不是生产读盘室后端。Vercel Sandbox 的 Node.js SDK 只在 `web/apps/sandbox-bridge/` 的 Vercel Node Function 中运行，Worker 与 Pages Functions 都不会加载它。

Hono app 的公共中间件按请求 ID、安全响应头、CORS、256 KiB 请求体上限的顺序执行；路由随后执行 Supabase JWT 鉴权与业务校验。聊天 POST 在鉴权后执行用户限流：同时配置 `UPSTASH_REDIS_REST_URL` 和 `UPSTASH_REDIS_REST_TOKEN` 时使用 Upstash Redis REST 共享额度，未配置时保留单 Worker 实例内的软限流，Redis 超时或不可用时返回 `X-RateLimit-Backend: local-fallback` 并启用本地保护。只配置一个 Upstash 变量属于部署错误，请求会失败而不会静默使用不完整连接。

`/api/agent-runs` 是云 Agent 的异步执行边界：只接受已登录且是有效星球会员的用户，并且只有 `AGENT_SANDBOX_ENABLED=true` 时开放。POST 接受一个最多 12,000 字符的 `python_research` 脚本，先把 `queued` 记录写入按认证用户隔离的 Upstash Redis，再发送到 `wyckoff-agent-runs`，两步成功后返回 `202` 和 `runId`；脚本只在队列消息中传递，不写入 Redis 或结构化日志。GET 只能读取当前用户的记录；`POST /:id/cancel` 只允许取消尚未领取的 `queued` 任务；DELETE 只删除 `completed`、`failed` 或 `cancelled` 的短期记录，避免运行中的消费者重新写回已删除状态。沙箱创建额度在入队边界统一执行：REST 与聊天工具共用同一份 Upstash 配额（默认每用户每天 20 次、两次提交至少间隔 10 秒），超限返回 `429`；配置了 Redis 后限额服务不可用会返回 `503`，绝不降级到本地计数。每个用户同时只能保留一个 `queued` 或 `running` 沙箱任务，第二次提交同样返回 `429`；取消、终态完成或死信失败都会释放这个占位。终态任务把 bridge 回传的实际 `activeCpuUsageMs` 累加到按 UTC 日过期的 Redis 计数，下一次提交会先检查默认每用户每天 120,000 ms 的 CPU 预算；计量读取异常同样返回 `503`，而计量写入异常不会重跑已完成的计算，并让后续提交在读到 Redis 异常时停住。该额度独立于聊天限流，目的是把 Vercel Hobby 的月度沙箱创建数锁在免费范围内。

队列消费者固定 `max_batch_size=1`、`max_concurrency=1`，入队前用按用户归属的 Redis 原子占位阻止单个用户积压多个活动任务，每次领取记录时再用 Redis 租约防止重复交付并发执行；Worker 调 bridge 的请求会在“沙箱超时 + 30 秒”后主动中止，确保任何挂起的调用都先于 180 秒租约失效，不给重复投递留下并行执行的窗口。Cloudflare Queue 是至少一次投递而不是顺序工作流：bridge、Redis 等瞬时基础设施异常会以 10/20/40 秒退避重试，最多三次后进入 `wyckoff-agent-runs-dlq` 并把记录标为 `failed`；Python 返回非零退出码是用户计算的终态失败，不自动重跑。bridge 已成功返回后，Worker 会先把 stdout/stderr/用量暂存到仍为 `running` 的 Redis 记录，再写终态；若终态写入失败而触发队列重投，下一次消费只做落盘，不再二次进入 bridge。计量写入异常同样不会重跑已完成的计算。因而脚本必须是有限、无外部副作用的研究计算，不能在其中下单、写外部系统或依赖“恰好执行一次”。已进入 `running` 的沙箱不能被该控制面中断；需要再次执行时提交新的脚本请求。

Worker 负责鉴权、输入校验、队列控制面和 HMAC 签名。Vercel Node bridge 只接受五分钟内的有效签名，随后以平台自动注入的短期 OIDC 凭据调用 Sandbox。每次任务使用 `python3.13`、`networkPolicy=deny-all`、`persistent=false`，不注入业务或用户密钥，并把 stdout/stderr 各限制在 32 KiB；命令结束后先收集 CPU/网络用量，再永久删除沙箱。结果按认证用户写入 Upstash Redis，默认一小时过期。

每个实际执行都会复用 API 的 `requestId` 并生成独立 `runId`；Worker 用两个 ID 调 bridge，bridge 在 Vercel Runtime Logs 中输出同一对 ID，因此两侧能按 ID 关联。Worker 日志事件为 `sandbox_run.queued|started|retrying|finished|failed|cancelled|metering_failed`，bridge 事件为 `sandbox_bridge.started|finished|rejected|failed`；只包含状态、尝试次数、耗时、退出码、脚本字节数和 CPU/网络用量，不记录 Python 源码、stdout/stderr、HMAC、Token 或原始用户 ID。实时排查可在 `web/apps/api/` 运行 `pnpm exec wrangler tail wyckoff-api --format pretty`，或在 `web/apps/sandbox-bridge/` 运行 `pnpm exec vercel logs https://wyckoff-agent-sandbox.vercel.app --json`；历史 Vercel 日志在项目 Deployment 的 Functions Logs 中查看。

读盘室仅在沙箱显式开启且当前用户是有效星球会员时，才向模型注册 `run_python_research` 工具；非星球会员在模型侧看不到该能力，不会出现“审批后才失败”的体验。工具仅在用户明确提出计算需求后使用，且 Vercel AI SDK 必须取得用户确认才会执行。确认后，状态回传以推送为主、轮询兜底：前端在存在未终态任务时向 `GET /api/agent-runs/ws` 发起 WebSocket 连接（浏览器无法在升级请求上带 Authorization 头，登录令牌经 `Sec-WebSocket-Protocol` 子协议传递，Worker 验证令牌与星球会员身份后才转交按用户命名的 `AgentRunNotifier` Durable Object），队列消费者在任务进入 `running` 或终态时把记录 POST 给该 DO 广播到用户所有打开的标签页。DO 使用 WebSocket Hibernation API，空闲连接不消耗免费套餐的 DO 时长；推送是尽力而为，投递失败不影响任务状态。推送通道在线时轮询间隔放宽到 15 秒，通道断开或不可用时回落到 2 秒轮询 `GET /api/agent-runs/:id`：它只读取该用户的记录，并在工具返回排队记录时就将该输出合并回原调用，仅移除已被输出取代的同 ID `approval-responded` 副本；此后轮询再在原位将该记录更新为最终 stdout、stderr、退出码和用量。Worker 在转换模型消息前也仅移除已有后续输出的早先审批副本，保证旧对话恢复为合法的 `assistant tool-call` / `tool-result` 序列，不静默改写其他工具结果。轮询覆盖当前浏览器保存的各个对话；状态先写入所属对话的本地存储，再在该对话仍处于前台时同步 live chat，避免切走对话时只更新内存态而丢掉结果。因此刷新或切走对话不会遗失未终态任务，终态会回写到其原来的对话。若记录已超过 Redis 保存期（轮询收到 404），前端把该任务落定为“结果已过期”的失败终态并停止轮询，而不是无限重试。用户可在 `queued` 时取消，完成后点“解读结果”才向模型发送基于该终态输出的后续请求；这避免把尚未完成的队列确认误当作研究结论。执行时再次校验当前用户的星球会员身份，复用与 REST 端点完全相同的 Redis 记录、超时和删除流程；未开启沙箱或不是星球会员的用户不能经聊天路径绕过这道边界。

| Worker 变量 | 默认值 | 作用 |
|---|---:|---|
| `CHAT_DAILY_LIMIT_PER_USER` | `80` | 每个用户每天允许的聊天 POST 数 |
| `CHAT_MIN_INTERVAL_MS` | `2500` | 同一用户两次聊天 POST 的最小间隔 |
| `CHAT_TOOL_APPROVAL_SECRET` | Worker secret | Web 工具审批签名专用随机密钥，生产必需且至少 32 字符；不得使用或派生自能绕过 RLS 的 service-role key |
| `UPSTASH_REDIS_REST_URL` | 未设置 | Upstash Redis REST 地址；与 Token 同时存在时启用共享限流 |
| `UPSTASH_REDIS_REST_TOKEN` | 未设置 | Upstash Redis REST Token，必须通过 Worker secret 注入 |
| `AGENT_SANDBOX_ENABLED` | `false` | 显式开启星球会员 Agent 沙箱端点；本地/生产凭据与一次真实调用验证通过后才打开 |
| `AGENT_SANDBOX_TIMEOUT_MS` | `60000` | 单次沙箱会话超时；代码硬上限为 120 秒 |
| `AGENT_RUN_TTL_SECONDS` | `3600` | Redis 中短期任务结果的存活秒数，最长 24 小时 |
| `AGENT_RUN_DAILY_LIMIT_PER_USER` | `20` | 每个用户每天允许创建的沙箱任务数；REST 与聊天工具共用 |
| `AGENT_RUN_DAILY_CPU_LIMIT_MS` | `120000` | 每个用户每天允许累计的实际 Sandbox CPU 毫秒数；在下一次提交前检查 |
| `AGENT_RUN_MIN_INTERVAL_MS` | `10000` | 同一用户两次沙箱任务提交的最小间隔 |
| `AGENT_RUN_QUEUE` | Cloudflare Queue binding | `wyckoff-agent-runs` 的生产者绑定；不是密钥，声明在 `wrangler.toml` |
| `AGENT_RUN_NOTIFIER` | Durable Object binding | 按用户命名的 `AgentRunNotifier` 推送通道；SQLite-backed 类（免费套餐唯一可用形态），迁移声明在 `wrangler.toml` |
| `AGENT_SERVICE_URL` | 未设置 | 会员 Agent 车道的上游服务地址（`cli/service`）；只接受 https，本机开发才放行 `http://127.0.0.1` / `localhost`。未设置时车道整体关闭 |
| `AGENT_SERVICE_TOKEN` | Worker secret | 网关与上游服务之间的共享令牌，必须通过 Worker secret 注入；与 `AGENT_SERVICE_URL` 缺一不可 |
| `AGENT_LANE_USERS` | 未设置 | 允许进入车道的用户 ID，逗号分隔；`*` 表示所有有效会员，只给开发环境用。未设置时没有人在车道里 |
| `AGENT_TOOLS_USERS` | 未设置 | 允许在读盘室里额外获得「Python 服务提供的工具」的用户 ID，逗号分隔；`*` 表示所有有效会员。与 `AGENT_LANE_USERS` 相互独立，需要 `AGENT_SERVICE_URL` / `AGENT_SERVICE_TOKEN` 已配置 |
| `AGENT_LANE_DAILY_LIMIT_PER_USER` | `60` | 每个用户每天允许的车道对话数，与免费车道的额度分开计 |
| `AGENT_LANE_MIN_INTERVAL_MS` | `2500` | 同一用户两次车道对话的最小间隔 |
| `SANDBOX_BRIDGE_URL` | 未设置 | Vercel Node bridge 的 HTTPS `/api/sandbox-run` 地址；可作为普通 Worker 变量 |
| `SANDBOX_BRIDGE_SECRET` | Worker secret | 与 Vercel 项目环境变量同值的 HMAC 密钥；不进 git、不回传浏览器或沙箱 |

### 读盘室里的 Python 服务工具（只对会员，只增不减）

读盘室的循环仍在 Worker 里（工具、专用展示、审批流程都不变），会员额外获得由 `cli/service` 的 `POST /v1/tools/<name>` 提供的工具，所以**能力只会比原来多，不会少**。三道闸门同时满足才注册：服务已配置、用户在 `AGENT_TOOLS_USERS` 里、且是有效星球会员。

- 目前三个，都是读盘室里没有的能力：`market_regime`（A 股市况判定与动态阈值）、`wyckoff_diagnose`（单股确定性结构诊断）、`intraday_rescue_check`（60 分钟救援评估，需要用户的 TickFlow Key）。
- 只放「读盘室里没有」的能力。同名或重复的工具（`analyze_stock`、`screen_stocks` 等）不加：会员已经有它们和专用展示。
- 凭据由网关按工具声明的键从会员自己的 `user_settings` 取出，随请求发给服务，服务不持有任何用户密钥，也不碰 Supabase。
- 服务只执行 `WYCKOFF_SERVICE_TOOLS` 白名单里的工具，其余一律 404；共用模式启动时还会拒绝命令、任意文件读写、浏览器、本机数据库类工具。
- **全市场结果短时缓存**：`market_regime` 和 `wyckoff_diagnose` 不依赖任何用户凭据、结果对所有人一样，服务里缓存 5 分钟，同一个请求同时到达时只算一次，其余等待并共享结果；出错的结果不缓存。命中和等待的请求不占并发名额。带用户 Key 的工具（`intraday_rescue_check`）永远不进缓存。
- 失败（服务不可用、繁忙）时工具返回一条错误结果让模型解释，不会让整轮对话失败；日志只记事件名、工具名和状态码。
- 不放行的：`run_backtest`、`screen_stocks`（产品上不需要）；`evaluate_recommendation_events`（读库用的是 service-role 客户端）、`research_hypothesis`（写本机 SQLite）、`exec_command` / `read_file` / `write_file` / 浏览器类（需要沙箱）。

### 会员 Agent 车道网关（`/api/agent`）

非会员继续走 `/api/chat`；会员车道把对话转给 `AgentRuntime` 服务（见 `cli/service`），原样回传它的 ai-sdk UI 消息流，前端只需换一个路径。默认**关闭**，三道闸门同时满足才对某个用户打开：`AGENT_SERVICE_URL` + `AGENT_SERVICE_TOKEN` 已配置、用户在 `AGENT_LANE_USERS` 里、且是有效星球会员。

- `GET /api/agent/config` → `{enabled}`：前端据此决定走哪条车道；任何一道闸门不过，或请求失败，都回落到 `/api/chat`。
- `POST /api/agent/chat`：鉴权 → 闸门 → 车道限流（先过闸门再计数，没资格的请求不消耗额度）→ 读取会员自带的模型配置（与免费车道同一份 `user_settings`）→ 转给服务。上游不可达或异常一律回 502 且不透传上游内容；上游忙回 429。只透传流协议需要的响应头。
- 模型配置映射：`anthropic` / anthropic 协议 → `claude`，`gemini` → `gemini`，`deepseek` → `deepseek`，其余（`openai`、`1route`、自定义 OpenAI 兼容端点）→ `openai` 并带 `base_url`。
- 浏览器端的 `watchlist` / `marketWatch` 不会转给服务。车道默认零工具，所以会员在车道里**暂时没有**免费车道里那 12 个行情 / 持仓工具；在云端工具审计完成前，车道只应给明确开启的账号使用。
- 上游是共用的那台 Cloud Run 实例（`WYCKOFF_SERVICE_SHARED=1`，已核实，与 [会员车道 Agent Runtime 服务](#会员车道-agent-runtime-服务已上线为工具后端整个对话循环尚未搬过来) 的工具后端共用同一个部署）——`build_state()` 对独占/共用两种模式走的是同一条 `tools_factory` 构造路径，多用户在这台实例上没有代码层面的障碍。真正要按用户路由到各自容器（Durable Object 路由）是更大规模之后才需要考虑的扩容手段，不是现在能不能多用户的前提。


`X-RateLimit-Backend` 明确返回 `redis`、`local` 或 `local-fallback`，便于区分共享额度、未配置 Redis 和 Redis 故障降级。Redis 只承载可过期的协调状态与短期 Agent Run 结果，不承载持仓、订单、交易信号或审计真相；这些数据仍由 Supabase/RLS 管理。

读盘室只在用户问题命中观察篮代码，或明确要求复盘观察篮时，从 TickFlow 拉取相关标的的最新可用行情。快照只在浏览器保存 45 秒，随请求传入 Worker 并校验代码集合、时间和数值类型；它不写入 Supabase 或 Redis，数据源不可用时模型必须明确说明缺失，不得估算价格。行情块以当轮额外 user 消息注入模型上下文，**不拼进 system prompt**，避免价/时间戳变动打爆 prompt cache。

前端的 `web/apps/web/src/lib/api-url.ts` 统一生成 chat、portfolio、settings、agent-runs 和 remote 的后端地址。本地开发默认连接 `http://127.0.0.1:8787`；生产默认返回同源相对路径 `/api/...`，由 Pages Function 反代到 `wyckoff-api` Worker。调试可用公开构建变量 `VITE_API_URL` 覆盖（例如仍指向 `workers.dev`）；该变量只包含公开服务地址，不能放 Token。生产浏览器不再依赖对 `workers.dev` 的 CORS。桌面 `remote_pair` 编进二维码的是 Pages 上的 `/m/#code=…`（默认 `WYCKOFF_WEB_BASE=https://wyckoff-analysis.pages.dev`），不是 Worker 根路径——Worker 对 `/m` 只返回 JSON 404；配对 / 设备 / host WS 仍走 `WYCKOFF_API_BASE`。

**免费可观测（不写 Supabase）**：`wyckoff-api` 在 `wrangler.toml` 打开 Workers Logs。未捕获 500 会打一条 `worker_error` JSON（`requestId`、方法、路径、已鉴权则带 `userId`），脱敏后不含 Token。查日志：Cloudflare Dashboard → Workers & Pages → `wyckoff-api` → Logs，免费档约留 3 天。页面 PV/UV 用 Cloudflare Web Analytics：优先在 Pages 项目打开；若要用脚本注入，给 Pages 构建加上公开变量 `VITE_CF_WEB_ANALYTICS_TOKEN`。按钮点击/热力图用 Microsoft Clarity 项目 `y6albpfin1`，只对有效星球会员加载脚本；可用公开构建变量 `VITE_CLARITY_PROJECT_ID` 覆盖。这两类变量都是前端公开 ID，不是密钥，不要写进 `wrangler secret`。Clarity 控制台里不用选 Gatsby/GTM，应用会自己注入官方脚本。

每次 `main` 上的 CI 成功后，`Worker deploy` 先用 `scripts/release_scope.py` 判断 Worker API、共享包或 Web 锁文件是否变化；命中时签出该次 CI 的精确 SHA，并通过 `pnpm --filter @wyckoff/api run deploy` 显式调用 package script 自动部署，避免被 pnpm 同名内置命令解析。生产 environment 需一次性配置 `CLOUDFLARE_API_TOKEN`，账号 ID 可由 repository variable `CLOUDFLARE_ACCOUNT_ID` 覆盖。部署前会从 Cloudflare 核对 `CHAT_TOOL_APPROVAL_SECRET` 已存在；部署后会从当前 100% deployment 核对精确提交消息与 version ID，再检查 `REMOTE_RELAY` binding、`/api/health`，并要求未登录的 `/api/remote/devices` 返回 401。生产 `/api/health` 同时验证审批签名密钥，缺失或强度不足时返回 503，因此 Web 健康检查也会阻止“页面可开但读盘室必失败”的发布。migration tag 由受版本控制的 `wrangler.toml` 声明，不能依赖新版 Wrangler 已不返回该字段的 version JSON。未涉及 Worker 的主干提交会跳过部署，但仍执行生产健康检查。

本地开发可复制 `web/apps/api/.dev.vars.example` 为 `.dev.vars`。首次部署异步 Agent 前，先在 `web/apps/api/` 创建两个队列，再部署 Worker：`pnpm exec wrangler queues create wyckoff-agent-runs`、`pnpm exec wrangler queues create wyckoff-agent-runs-dlq`、`pnpm run deploy`。部署时不要把密钥写入 `wrangler.toml`：在 Vercel 项目将 `SANDBOX_BRIDGE_SECRET` 写入 production 环境变量，并在 `web/apps/api/` 下分别执行 `pnpm exec wrangler secret put CHAT_TOOL_APPROVAL_SECRET`、`pnpm exec wrangler secret put UPSTASH_REDIS_REST_URL`、`pnpm exec wrangler secret put UPSTASH_REDIS_REST_TOKEN` 和 `pnpm exec wrangler secret put SANDBOX_BRIDGE_SECRET`。Vercel bridge 在生产环境由平台 OIDC 自动获取短期 Sandbox 凭据，Cloudflare Worker 不再保留 Vercel Access Token。

**零成本执行面（Hobby）**：系统控制面继续跑在 Cloudflare Workers/Pages + Upstash 免费额度；Vercel 只用于按需 microVM。Hobby 套餐每月包含 Sandbox 额度（约 5 小时 Active CPU、420 GB-hour 内存、5,000 次创建、20 GB 传输），超限后创建会被暂停而不是自动扣费。为压低用量，当前实现固定 `resources.vcpus=1`、`networkPolicy=deny-all`、`persistent=false`、60s 超时，并在结束后 `stop` + `delete`。

**凭据落点**（四处，职责不同）：

| 位置 | 放什么 | 用途 |
|---|---|---|
| `web/apps/api/.dev.vars`（gitignored） | Bridge URL/Secret；可选 Vercel Token + Team/Project ID | 本地 Worker 调桥；可选真实 Node smoke |
| Cloudflare Worker | `SANDBOX_BRIDGE_URL` → `[vars]`；`SANDBOX_BRIDGE_SECRET` → `wrangler secret put` | 生产 `/api/agent-runs` 的控制面与桥鉴权 |
| Vercel `wyckoff-agent-sandbox` 项目 | `SANDBOX_BRIDGE_SECRET` | 验证 Worker 请求；Sandbox SDK 使用平台短期 OIDC，不保存 Access Token |
| GitHub repo secrets | `VERCEL_TOKEN`、`VERCEL_TEAM_ID`、`VERCEL_PROJECT_ID` | 预留给 CI 可选真实沙箱 smoke / 运维复用；**默认 CI 不创建沙箱** |

服务端断点调试在 `web/apps/api/` 执行 `pnpm dev:debug`，再从 VS Code 选择 `Wyckoff API: Attach Wrangler`；Inspector 固定使用 9229，TypeScript source map 直接定位到 `src/**/*.ts`。API 的 `pnpm test` 通过 `@cloudflare/vitest-pool-workers` 在本地 `workerd` 中执行，测试配置使用隔离绑定而不读取 `.dev.vars`。真实 Upstash 用例只在显式导出 `UPSTASH_REDIS_REST_URL`、`UPSTASH_REDIS_REST_TOKEN` 后执行 `pnpm test:upstash`，它会验证共享限流及 Agent Run 的 Redis CAS 状态转换；真实 Vercel 用例从 `web/apps/api/` 执行 `pnpm test:sandbox`，它在 Node bridge 中运行 SDK，需要本地 Vercel Token、Team ID 与 Project ID。默认测试不发起真实网络请求，也不会创建沙箱。

`/api/llm-proxy/*` 继续保留为兼容代理：一部分 Web 工具和本地开发路径仍需要同域转发 TickFlow / Tushare / OpenAI-compatible 请求，避免浏览器 CORS 和供应商 SSE 差异。

代理只接受受信 Web Origin（无 `Origin` 的 CLI 请求继续兼容）、`GET/POST`、2 MiB 以内请求，并限制到 HTTPS 白名单上游；服务端模型 `base_url` 同样拒绝凭据、非标准端口、loopback、私网和 link-local 地址，且不跟随重定向。

CLI Agent 的本地命令工具只允许明确的只读命令；文件工具继续执行隐藏目录、凭据文件和系统目录阻断。公开网页检索走 `browser_research`（本机 Chrome CDP），导航目标复用公网 URL 校验。本地 Dashboard 使用进程级随机令牌及 Host/Origin 校验，不把绑定 `127.0.0.1` 当作唯一安全边界。云端用户凭据只从该用户上下文读取，不回退到运维者本机配置或环境变量。

### 技术栈

| 层 | 技术 |
|---|---|
| 框架 | React 19 + React Router 8 + TypeScript |
| AI SDK | 前端 `@ai-sdk/react` + Worker 端 `ai` / `@ai-sdk/openai` / `@ai-sdk/anthropic` |
| 样式 | Tailwind CSS 4 + shadcn/ui 组件 |
| 构建 | Vite 6 → CF Pages 部署 |
| API 层 | Hono Worker app（`web/apps/api/src/index.ts`），由 Pages Function `web/functions/api/[[path]].ts` 边缘反代 |
| 兼容代理 | CF Pages Functions（`web/functions/api/llm-proxy/[[path]].ts`） |
| 状态管理 | Zustand（auth store） |
| 数据 | Supabase JS SDK 直连 |

### 页面结构

| 路由 | 页面 | 功能 |
|------|------|------|
| `/chat` | 读盘室 | Agent 多轮对话、漏斗筛选、研报生成、模型快速切换 |
| `/analysis` | 单股分析 | 输入代码 → K 线图 + 新闻打点叠加 + LLM 诊断 |
| `/fib` | 斐波那契画线 | 公开页，不经 AuthGuard、不查星球会员。搜索复用股票搜索框。区间可选约 120 个交易日（默认）、当月、6 个月、1 年、3 年。点击「生成画线」后，浏览器直接读东方财富前复权日 K。免费 TradingView Advanced Chart 不能写入官方画线，也没有可靠的价格到像素接口，叠在它上面的线会在自动缩放、成交量区或用户缩放时错位，所以这里用 lightweight-charts 画这批日 K，并在同一价格坐标上标 0 / 23.6% / 38.2%（赚钱空间下沿）/ 50% / 61.8% / 78.6%–100%（供给区）。38.2% 到 100% 涂成赚钱空间，78.6%–100% 另涂供给区。161.8% 只在图例。图和线一起出现。构建时复制 `fib.html`，避免 Pretty URLs 把 `/fib` 折回 `/`。 |
| `/portfolio` | 持仓 | 持仓明细 + 收益率 |
| `/shadow` | 影子账户 | 侧栏「会员权限」组；非会员看净值橱窗与板块标签；会员看日流水和仍持仓净收益。SPA 回退只用 `/* /index.html 200`，并在构建时为 `/chat`、`/shadow` 等客户端路由复制同名 html（不要把路径改写到 `/index.html`，Pretty URLs 会再 308 到 `/`；也不要只靠 `404.html`，生产 health 的 `curl --fail` 会把 `/chat` 判失败） |
| `/tracking` | 跟踪 | 形态复盘 + 涨跌幅 |
| `/export` | 数据导出 | CSV 导出 |
| `/membership` | 星球会员 | 会员状态、专属能力、普通用户能力和加入方式 |
| `/settings` | 设置 | 模型 / API Key / 数据源配置 |

`/tracking` 按数据库实际存在的最近 30 个复盘交易日分页读取。主表一行 = 一次入选事件 `(code, recommend_date)`，涨跌幅相对该日收盘。同日多信号仍合并为一行；跨日再入选分行展示。摘要同时给出事件均涨跌（分母 = 入选次数）和股票首次至今均涨跌（分母 = 股票数）。

### Provider Stream 兼容

读盘室走 `/api/chat` 的 UIMessage stream，Worker 端根据用户设置创建 OpenAI-compatible 或 Anthropic provider。Gemini OpenAI-compatible SSE 会经过 `normalizeGeminiStream()` 归一化，避免工具调用 chunk 在前端缺失。旧的 `/api/llm-proxy` 路径仍服务单股、多股、导出等非读盘室直连能力。

### 与 CLI 的能力差异

网页版 Agent 有浏览器侧历史和摘要式上下文压缩，但不接入 CLI 的 SQLite 跨会话记忆、scratchpad、sub-agent 和 TUI 后台任务面板。完整本地能力体验请移步 CLI。

---

## Agent 架构

### 三通道复用

React Web、CLI、MCP 共享核心金融引擎、行情/存储集成和部分业务能力，但不强行共享同一套 runtime 或同一份 System Prompt。CLI / MCP 的 Python 工具按职责拆在 `agents/diagnosis_tools.py`、`agents/screen_tools.py`、`agents/report_tools.py`、`agents/strategy_tools.py` 等模块；Web 读盘室由 `web/apps/api/src/routes/chat.ts` 承载 agent loop，工具实现集中在 `web/packages/shared/src/chat-tools.ts`，前端用 `@ai-sdk/react` 渲染 UIMessage parts。

| | React Web (CF Pages) | CLI（TUI） | MCP Server |
|---|---|---|---|
| 运行时 | Worker 端 Vercel AI SDK `streamText` + 前端 `useChat` | `AgentRuntime`（`cli/runtime.py`） | FastMCP（stdio） |
| UI | React SPA | Textual 全屏 TUI | 无（被 Claude Code 等调用） |
| 入口 | `web/apps/web/` + `web/apps/api/` | `wyckoff`（无子命令） | `wyckoff-mcp` |
| 工具数 | 14（TS 独立封装） | 26（含本地工具 / Skill / 委派） | 18（三层权限） |
| 部署 | CF Pages + Hono Worker/Functions | 本地 pip 安装 | 本地进程 |
| 对话能力 | ✓ maxSteps 多轮 | ✓ Agent Loop 多轮 | ✗ 单次工具调用 |
| 后台任务 | ✗（只查询或发起轻量 API） | ✓ 长任务非阻塞 | ✗ |
| 消息排队 | ✓ 前端队列，最多 5 条等待当前回复完成 | ✓ Agent 忙时自动排队 | N/A |
| Thinking | 取决于 provider stream；Gemini SSE 做归一化 | ✓ 推理模型 reasoning 展示 | N/A |
| Agent 记忆 | ✗ | ✓ 跨会话记忆（SQLite） | ✗ |
| 上下文压缩 | ✓ 最近对话压缩 | ✓ 按剩余窗口预算自动压缩 | N/A |
| 可视化面板 | ✗ | ✓ `wyckoff dashboard` | ✗ |
| 规划能力 | ✗ | ✓ prompt 驱动（非交互式 Plan Mode） | N/A |

Streamlit 框架在 MVP 阶段支撑了产品验证，但主分支已全面下线 Streamlit：运行代码、依赖和 CI 路径均不再维护。历史代码保留在 `release/streamlit` 分支，MVP 产品架构和效果图归档在 [`STREAMLIT_MVP_ARCHITECTURE.md`](STREAMLIT_MVP_ARCHITECTURE.md)。

当前 CLI 主力 agent loop 收敛在 `cli/runtime.py::AgentRuntime`：它负责 provider 调用、工具执行、并发分批、上下文压缩、retry、doom-loop、scratchpad 和大结果落盘。React Web 读盘室则以 `web/apps/api` 的 Hono Worker + Vercel AI SDK 承载在线 agent loop。

**CLI 专属工具**（Web / MCP 不可用）：`exec_command`、`read_file`、`write_file`、`browser_research`、`check_background_tasks`、`ask_user`、`execute_skill`、`delegate_to_research`、`delegate_to_analysis`、`delegate_to_trading`

**MCP 三层权限**：
- Tier 1（无需凭证）：历史查询（`query_history`）— 形态复盘、信号池和策略归因只读摘要
- Tier 2（需 TUSHARE_TOKEN / TICKFLOW_API_KEY 等 env）：搜索、分析（`analyze_stock`）、大盘、扫描、回测、盘中结构和漏斗仿真
- Tier 3（需 Supabase 用户认证或本地降级）：持仓管理（`portfolio` / `update_portfolio`）、AI 研报、攻防决策

### ReAct 循环（Reasoning + Acting）

Agent 采用 ReAct 范式：每一轮 LLM 先推理（Reason），再决定是否行动（Act），观察工具结果（Observe）后进入下一轮推理，直到能直接回答用户。

```
                        ┌──────────┐
                        │  用户输入  │
                        └────┬─────┘
                             │
                   ┌─────────▼──────────┐
                   │  Reason            │
                   │  LLM 推理 + 规划   │◄───────────┐
                   │  (thinking/text)   │            │
                   └─────────┬──────────┘            │
                             │                       │
                    ┌────────┴────────┐              │
                    │  需要 Act?      │              │
                    └───┬─────────┬───┘              │
                     No │         │ Yes              │
                        ▼         ▼                  │
                  ┌──────────┐  ┌──────────────┐     │
                  │ 输出回答  │  │  Act         │     │
                  └──────────┘  │  执行工具     │     │
                                │              │     │
                                │ 后台工具?     │     │  Observe
                                │  ├─Y→ submit │     │  工具结果
                                │  └─N→ 同步   │     │  注入上下文
                                └──────┬───────┘     │
                                       └─────────────┘
                                    (最多 15 轮)
```

### 工具注册口径

| 通道 | 当前工具 |
|------|----------|
| CLI / TUI（27） | 原有诊断、筛选、研报、组合、历史、后台、Skill 与委派工具，加 `evaluate_recommendation_events`、`scan_slow_bull`、`research_hypothesis`、`reassess_profile`、`diagnose_backend`、`browser_research`（本机 Chrome CDP） |
| Web（13+） | `search_stock`、`view_portfolio`、`market_overview`、`market_history`、`query_recommendations`、`query_attribution`、`plan_portfolio_update`、`execute_portfolio_update`、`analyze_stock`、`screen_stocks`、`generate_ai_report`、`generate_strategy_decision`、`intraday_analysis`；官方 DeepSeek V4 Flash/Pro 另挂服务端 `web_search`（Responses API，非本机 CDP）。星球会员已保存官方 `https://api.deepseek.com` Key、且当前轮没有 Responses `web_search` 时，另挂 `deepseek_web_search` / `deepseek_web_fetch`（独立 Search/Fetch API） |
| MCP（18） | 原有行情、漏斗、诊断、组合、研报与决策工具，加 `research_hypothesis`、`reassess_profile`、`diagnose_backend` |

CLI 中 `screen_stocks`、`generate_ai_report`、`generate_strategy_decision`、`run_backtest` 会提交到 `BackgroundTaskManager`（daemon Thread），不阻塞对话。Web 的 `screen_stocks` 读取最新漏斗结果，不在浏览器会话里启动本地后台漏斗。MCP 只返回单次工具调用结果。

**调仓确认机制差异**：
- CLI：仍使用单一 `update_portfolio` 工具，确认通过 TUI 弹窗实现（用户在终端确认操作）
- Web：拆为 `plan_portfolio_update` → 用户在聊天中确认 → `execute_portfolio_update`，由 Vercel AI SDK approval parts 在协议层要求确认

**Tool Schema 策略差异**：
- CLI：OpenAI SDK 默认不开 `strict`，工具参数可用 Python `Optional[T]`（字段不在 required 中）
- Web（CF Pages）：`@ai-sdk/openai` 的 `compatibility: 'compatible'` 模式自动开启 `strict: true`，要求所有字段必须在 `required` 中。可选参数使用 Zod `.nullable()` 而非 `.optional()`，生成 `"type": ["string", "null"]` 使字段留在 required 中、模型不需要时传 null

### 工具路由原则

System Prompt 内建路由规则，LLM 自主判断调哪个工具：

- "我有什么持仓" → `portfolio(mode="view")`（纯数据，秒回）
- "持仓健康吗" → `portfolio(mode="diagnose")`（逐只诊断，较慢）
- "帮我加/删持仓" → Web 使用 `plan_portfolio_update` → 用户确认 → `execute_portfolio_update`；CLI 使用 `update_portfolio` 并由 TUI 弹窗确认；多只变更时 CLI/MCP 用 `items` 一次提交，避免多轮 LLM
- "有什么机会" → `screen_stocks`（后台执行）

**铁律：一个工具能回答的问题，绝不调两个。用户没要求分析，就不要分析。**

### 提示词驱动规划

复杂任务（≥2 个工具）会通过 system prompt（系统提示词）要求模型先列出分步计划，再逐步调用工具执行：

```
用户: "帮我全面分析一下现在的市场"
  │
  ▼
Agent 输出计划:
  1. 查大盘水温 → get_market_overview
  2. 全市场扫描 → screen_stocks（后台）
  3. 诊断持仓 → portfolio(mode="diagnose")
  4. 综合建议
  │
  ├─→ 逐步执行，每步汇报进度
  ├─→ 步骤间可动态调整（如大盘极弱则跳过进攻）
  │
  ▼
最终综合结论
```

当前 CLI 没有独立的 `/plan` 命令，也没有“先生成计划、等待用户确认、再执行工具”的交互式 Plan Mode（计划模式）状态机。运行时默认让模型负责自然语言理解、上下文恢复和任务拆分；代码在工具边界与回合续跑上做确定性治理：

- **prepareToolCall**：工具真正执行前经 `cli/prepare_tool_call.py` + `ToolSurface.prepare_call` 做存在性 / schema / scope / 过早提问拦截；高风险工具（`update_portfolio`、`exec_command`、`write_file`）仍在 `ToolRegistry.execute` 里弹窗确认。
- **auto-continuation**：`cli/agent_loop.py::decide_agent_loop` 与 Web `chat-agent-loop` 对齐——输出截断、单段工具轮次触顶、或必需工具仍未完成时，最多自动续跑 2 次。
- **steering**：忙时 `!指令` 或 `/steer …` 注入本轮 `steering_queue`（下一跳 model 调用前生效）；普通输入仍进 `input_queue` 等本轮结束后再发。
- 设置 `WYCKOFF_STRICT_TOOL_EXPECTATIONS=1` 或测试显式开启时，`loop_guard` 才会按旧式 turn expectation 注入 retry message（重试消息），用于诊断模型漏调工具；direct chat 默认也会开 expectation（见 `dispatch._direct_turn_expectations_default`）。

### 后台任务架构

`cli/background.py` — `BackgroundTaskManager`

```
Agent → tool_call: screen_stocks
  │
  ├─→ ToolRegistry 检测为 BACKGROUND_TOOLS
  │   {"screen_stocks", "generate_ai_report", "generate_strategy_decision", "run_backtest"}
  │
  ├─→ BackgroundTaskManager.submit() → daemon Thread 执行
  ├─→ 立即返回 {"status": "background", "task_id": "bg_xxx"}
  │
  ▼
Agent → "已提交后台，可继续提问"
  │
  │   （用户继续聊天...）
  │
  ▼   （后台线程完成）
on_complete 回调 → TUI 显示通知 → 结果注入消息队列 → Agent 自动汇报
```

### 消息排队与转向

CLI/TUI 队列：

```
用户输入 → Agent 忙?
            │
            ├─ `!指令` / `/steer …` → steering_queue（本轮下一跳注入，不杀 turn）
            ├─ 普通文本 → input_queue，输入框上方弹出 follow-ups 框（边框跟随当前主题 brand）；enter 立即排队 · ↑ 编辑 · esc 取消；当前任务完成后自动发送
            └─ Ctrl+C → 硬取消 + checkpoint；可「继续」ResumeTurn
```

`/new` 清对话时同步清空 `input_queue` 与 `steering_queue`。状态栏由 `TurnPhase` 驱动（如 `turn:streaming` / `steer:1`）。

Web 读盘室队列：
- 前端 `useMessageQueue()` 在当前回复未完成时把新输入排队，最多保留 5 条。
- 当前 assistant message 完成后自动发送队首消息，并复用同一套 `/api/chat` transport。
- 用户可手动清空队列；页面刷新会丢弃未发送队列，避免误把临时输入写进数据库。

### Conversation Turn 状态机

`cli/conversation/` — CLI 会话层一等公民：Turn 生命周期、「继续」仲裁、Resume 分层与 `input_queue`。TUI 只负责渲染。

设计机制与取舍见独立 Wiki 篇
[Conversation Turn 会话状态机](https://github.com/YoungCan-Wang/WyckoffTradingAgent/wiki/11_11_Conversation_Turn)；
术语见 [GLOSSARY.md](../GLOSSARY.md) §14。

要点：短「继续」在 Failed/Cancelled 时优先 **ResumeTurn**（重试原问题），显式 `workflow`/`wf_*` 才走 workflow；Runtime 终态为 `done` / `turn_cancelled` / `turn_failed`；`FallbackProvider` 与 ResumeTurn 分层。

### CLI Provider 层

```
LLMProvider (abstract)              cli/providers/base.py
  │
  ├── GeminiProvider                google-genai SDK
  ├── ClaudeProvider                anthropic SDK
  ├── OpenAIProvider                openai SDK + base_url + reasoning_content
  ├── DeepSeekProvider              官方 V4 Chat API + thinking/reasoning_effort
  └── FallbackProvider              多模型路由，按可用性自动切换
```

统一接口：`chat_stream(messages, tools, system_prompt) → Generator[chunk]`

chunk 类型：`thinking_delta` | `text_delta` | `tool_calls` | `usage` | `finish`

`usage` 含 `input_tokens` / `output_tokens`；`cache_read_tokens` / `cache_write_tokens` 仅在 provider/网关实际回报 cache 字段时附带。Runtime 再附带 `generation_ms`、`output_tok_per_s`、`cache_hit_rate`。  
**输出 tok/s** = `output_tokens / generation_seconds`（首个 text/thinking delta → 该轮 stream 结束；多步 tool 循环只累计模型生成窗口，不含工具时间）。  
**缓存命中率** = `cache_read_tokens / input_tokens`（有 cache 字段时展示，含 0%）。Anthropic 的 `input_tokens` 不含 cache，CLI 会先归一化为 `input + cache_read + cache_write`。OpenAI 兼容通道优先读 DeepSeek 的 `prompt_cache_hit_tokens`，其次 `prompt_tokens_details.cached_tokens`。

OpenAI provider 兼容 Qwen / Kimi / LongCat / Minimax 等 OpenAI API 格式端点，支持兼容网关的 `reasoning_content` thinking 流，以及 `<tool_call>` XML 标签兜底解析。`provider_name=deepseek` 使用独立的 `DeepSeekProvider`：默认官方 `/v1`，官方 V4 使用 32K 输出预算、1M 上下文，并把 `off/low/high/max` 映射为官方 `thinking` 与 `reasoning_effort`；自定义代理端点保持普通 OpenAI-compatible 参数，不注入官方字段。工具轮、自动续写和 Loop Guard 重试都会保存 assistant 的 `reasoning_content`；即使该段正文为空，也不会丢失推理历史。官方旧名称 `deepseek-chat` / `deepseek-reasoner` 在运行时迁移到 Flash，并分别保留 `off` / `high` 语义。

`FallbackProvider` 会暴露当前实际运行的 provider/model，TUI 状态栏因此随故障切换更新。默认模型发生可恢复错误后，如果某个备用配置本身不可构造，该备用项会被记录并跳过；所有备用项都不可用时保留默认模型的原始网络/上游错误，避免用次级配置错误掩盖首因。

### MCP Server

`mcp_server.py` 是兼容入口，对外实现位于 `integrations/public_mcp/`。
工具契约独立于业务导入，`initialize`/`tools/list` 不初始化用户状态或数据库；
调用先校验 JSON Schema 和写权限，再延迟加载生产 `ToolSurface` 与用户上下文。
所有 19 个工具均走同一边界，业务错误用 MCP `isError` 返回，标准输出仅承载协议消息。

这是本地单用户 stdio 接口，不是带 OAuth 的公共 HTTP 服务，也未实现 MCP Tasks。
当前主包依赖图未缩减；延迟导入不能解决安装阶段的磁盘不足。
安装、参数默认值、权限、响应格式、长任务与验证契约的唯一维护位置是
[PUBLIC_MCP.md](PUBLIC_MCP.md)。作为客户端接入第三方 MCP 的实现不在本次重构范围。

### 会员车道 Agent Runtime 服务（已上线为工具后端，整个对话循环尚未搬过来）

`cli/service/server.py` 把 `AgentRuntime` 包成常驻 HTTP/SSE 服务，镜像见 `packaging/agent-service/Dockerfile`。
设计前提：非会员继续走 Worker 上的 `/api/chat`（功能冻结），会员车道走这个服务，LLM key 由会员自带。

**现状（2026-10-17）**：对话循环已经开始切：非会员和尚未放行的会员继续走 Worker 上的 `/api/chat`（TS，功能
冻结）。`AGENT_TOOLS_USERS=*` 的工具后端车道继续给全体会员额外接 3 个 Python 工具（`market_regime`、
`wyckoff_diagnose`、`intraday_rescue_check`）。另外，`/v1/ui-turns` 整个对话循环车道（`agent-lane.ts`）现在
对 `AGENT_LANE_USERS` 里的账号生效——目前只放了开发者自己一个账号，验证用，不是全量；这个账号打开读盘室会
直接用 `AgentRuntime` 跑整轮对话，云端工具白名单（`WYCKOFF_SERVICE_TOOLS`）已经从 3 个扩到 7 个：加了
`get_market_overview`、`get_market_history`、`search_stock_by_name`、`analyze_stock`（后两个前端已有专用卡片，
不用等前端改代码）。

**这一轮放行时发现两个之前审计没覆盖到的坑**：
- `screen_stocks` 在 `cli/tools.py` 标了 `background=True`，但 `cli/service/server.py` 从未接
  `set_background_manager`，所以共用服务里它会掉进同步执行路径，吃 `tool_timeout_seconds` 默认的 60 秒——
  全市场扫描基本不可能在这个时限内跑完，会稳定超时。所以这次**没有**把它加进 `WYCKOFF_SERVICE_TOOLS`；
  真正放行前要么给这条服务接后台任务管理器，要么确认它能在 60 秒内完成。其余 `background=True` 工具
  （`scan_slow_bull`、`generate_ai_report`、`generate_strategy_decision`、`evaluate_recommendation_events`、`run_backtest`）
  放行前也要先过一遍这同一个坑。
- `search_stock_by_name` 冷启动、且请求没带 `tushare_token` 时，会经 `get_all_stocks()` 落到
  `_fetch_stocks_akshare()` 这条路——Cloud Run 容器没有本机磁盘缓存，每次冷启动都会走到这里，而这条网络调用
  在东京出口上会直接挂到 60 秒超时（不是快速失败）。已放行账号目前都配了 `tushare_token`，正常路径不会碰到
  这条慢路；但往后扩大 `AGENT_LANE_USERS` 名单前，要先确认新账号都配了 `tushare_token`，或者给这条 akshare
  兜底调用加一个短超时。

- **两种部署形态，两者现在走同一条工具注册表构造路径**（`build_state` 的 `tools_factory`），只在并发与
  白名单校验上分叉：
  - **独占（默认）**：一个进程只服务一个用户，首个请求的 `X-Wyckoff-User` 把实例钉死，其他用户得到 409。适合按用户路由到各自容器。工具调用拿到的是 `_admit()` 真正绑定的那个用户 id 与请求体里的 `credentials`——这条路径此前曾回落到硬编码的 `user_id="local"`（查不到任何真实部署的数据，是条死路），已修复。
  - **共用（`WYCKOFF_SERVICE_SHARED=1`，Cloud Run 当前用的模式）**：多个用户共用一个进程，不绑定用户。每个用户同时只跑一轮、全局并发有上限（`WYCKOFF_SERVICE_MAX_TURNS`，默认 4），超了回 429；会话历史按 `(用户, session_id)` 隔离；每轮在全新的 `contextvars` 上下文里跑，ContextVar 的写入不会漏到同一线程的下一个请求。
  - 共用模式启动时会拒绝已知不能共用的工具（`SHARED_FORBIDDEN_TOOLS`：命令、任意文件读写、浏览器、本机数据库与家目录），配置了就直接退出。这只是拦已知的；放行任何其他工具前仍要按 [CLOUD_TOOL_AUDIT.md](CLOUD_TOOL_AUDIT.md) 逐个确认。
  - 两种模式下**每个请求都建自己的工具注册表**：网关按请求注入的 `credentials`（`{字符串: 字符串}`，最多 20 项、每项 ≤4096 字符）只活在这个请求里，`ToolContext` 走请求级凭据模式（`state["credentials"]`），容器本身不需要持有 `SUPABASE_SERVICE_ROLE_KEY` 就能跑起来——这是本服务（`cli/service/server.py`）范围内的保证；CLI/桌面端等不经过这个 HTTP 服务的调用方仍然走原有的 admin 客户端路径，未受影响。
- **必须带网关令牌**：环境变量 `AGENT_SERVICE_TOKEN` 未设置时进程拒绝启动，请求必须带 `Authorization: Bearer`。
- **默认零工具**：`WYCKOFF_SERVICE_TOOLS` 用逗号列出放行的工具名，过滤发生在 `CloudToolRegistry` 一层。云端放行任何工具之前，要先确认它不依赖本机文件和 `local_db`。
- **同一时刻只跑一轮**，第二个请求得到 429；客户端断开会关闭事件流并让 runtime 收掉模型流，不再继续生成。
- **每轮自带时限**（`WYCKOFF_SERVICE_TURN_SECONDS`，默认 600 秒）。本地 `wrangler dev` 实测，客户端断开**不会**穿过 Worker→DO→容器这条链，容器会把整轮跑完，所以不能只靠断开信号。时限的检查点是模型流的空档、轮次边界和工具批次，不会打断一段连续输出，是粗粒度的后备。
- 会话历史只在进程内存里（最多 8 个会话），容器休眠即丢失；持久化到 Supabase 是后续工作。
- `WYCKOFF_SERVICE_ECHO=1` 才允许 `provider_name=echo`，用于不带密钥的冒烟测试。

**部署示例：Cloud Run（免费额度内）。** 共用模式 + 缩到零 + 小规格，小规模白名单可以不花钱，但需要绑定结算账号（无硬性封顶，靠最大实例数和预算告警兜底）：

```bash
gcloud run deploy wyckoff-agent --image <镜像> --region asia-northeast1 --allow-unauthenticated \
  --cpu 1 --memory 1Gi --concurrency 2 --max-instances 1 --min-instances 0 --timeout 600 \
  --set-env-vars "AGENT_SERVICE_TOKEN=<随机令牌>,WYCKOFF_SERVICE_SHARED=1,WYCKOFF_SERVICE_MAX_TURNS=2"
```

- 区域选 Tier 1 的东京：免费额度按 Tier 1 折算；东京出口实测可达 DeepSeek / OpenAI / Anthropic / Gemini（假 key 返回 401 / 400，而不是地区限制）。不要放香港或大陆。
- 对公网开放是因为 Worker 无法带 Google 身份，只能靠共享令牌；没有令牌一律 401。
- Cloud Run 保留 `/healthz`（前端直接回 404），外部探活不要用它。
- 预算告警只通知不停服；创建预算要带 `--billing-project`。
- 镜像必须是 linux/amd64。

**现状（2026-10-17 起）**：上面这条命令只在**首次建服务**或要改并发/规格/环境变量这些服务级配置时手动跑。日常的"代码
改了、要让 Cloud Run 跑上新版本"已经接进 `.github/workflows/agent_service_deploy.yml`：CI 成功后若本次提交的
改动命中 `scripts/release_scope.py agent_service` 判定的路径（`agents/`、`cli/`、`core/`、`integrations/`、
`tools/`、`utils/`、`workflows/`、`llmdoc/`、`config/`、`data/`、`packaging/agent-service/`、`pyproject.toml`、
`uv.lock`），就会自动 build amd64 镜像、推到 Artifact Registry、`gcloud run deploy --image` 换版——**只换镜像，
不带 `--set-env-vars`**，现网的 `AGENT_SERVICE_TOKEN`/`WYCKOFF_SERVICE_TOOLS` 等配置不会被这条流水线碰。鉴权走
Workload Identity Federation（仓库是 public，不在 GitHub 存任何 GCP 长期密钥），`gcp-production` 这个 GitHub
Environment 下的 `GCP_WORKLOAD_IDENTITY_PROVIDER`/`GCP_SERVICE_ACCOUNT` 两个 repo variable 是非密文的资源名，
不是密钥本身。这块本来是手动的——2026-10-17 实测发现线上镜像落后 main 二十多个提交（#550~#554 这几轮改动
都只碰了 Worker/测试/文档，没人记得再手动部署一次 Cloud Run），纯手动流程迟早会漏，所以补了这条流水线。

协议（内部，浏览器不直连）：

- `GET /healthz`
- `POST /v1/turns`：`{text, session_id?, llm: {provider_name, api_key, model?, base_url?}}`，每个 `RuntimeEvent` 一帧 SSE，会话历史在进程内存。
- `POST /v1/ui-turns`：`{messages: UIMessage[], llm}`，响应是 ai-sdk UI message stream v1（带 `x-vercel-ai-ui-message-stream: v1`，以 `data: [DONE]` 收尾），`useChat` / `DefaultChatTransport` 可直接消费，网关只需原样转发字节。
  无状态：历史取自 `messages` 里的文本片段，容器休眠丢内存也不影响；工具片段不带入。工具一律标 `dynamic`，避免撞上前端为 TS 工具写的专用渲染器（输出形状不同）；工具结果里的 NaN / Infinity 换成 `null`，否则前端 `JSON.parse` 直接失败。

契约：`tests/golden/agent_ui_stream.sse` 由 `tests/cli/test_service_ui_stream.py` 生成并比对，`web/apps/web/src/lib/__tests__/agent-ui-stream.test.ts` 用真实的 ai SDK 客户端解析同一份文件。SDK 对不合 schema 的分块是**静默丢弃**而不是报错（服务端字段名写错，用户看到的是一条空回复），所以两边的断言都不能省。

尚未做：前端按会员身份切换到这条路径、生产 Worker 的网关路由（鉴权、会员判定、从 Supabase 读会员自带的 key）、`base_url` 白名单（目前只靠网关校验）、会话历史持久化、云端工具审计。

### TUI 视觉层次

```
▌ 用户问题                           ← 品牌琥珀色竖条 + 粗体

  … 推理摘要  (1234 字)               ← thinking：一行，dim italic
  ✓ 搜索股票  0.3s                   ← tool 完成：绿色（执行中的 spinner 显示在状态栏）
  ✓ 搜索股票  0.3s                   ← tool 完成：绿色
  ✗ 调取行情  1.2s 超时              ← tool 失败：红色
  ↗ 全市场扫描  已提交后台            ← 后台任务：cyan
  ───                                ← 分隔线
  最终 Markdown 输出...              ← Markdown 渲染

  ↑1,234 ↓567 · 175tok/s · cache 87% · 2.3s
                                     ← token：生成速率 + 缓存命中 + 整轮耗时（含工具）
```

Web 读盘室在每段 `streamText` 结束后下发 transient `data-llm-usage`（字段同 CLI），前端合并多段续跑后展示。

## Agent 记忆系统

`cli/memory.py` — 跨会话分层记忆，存储在 SQLite `agent_memory` 表。设计吸收 TencentDB-Agent-Memory 的两条核心原则：高层保留结构，低层保留证据；压缩可以折叠，但必须能下钻。

### 写入时机

三种触发路径：
- **`/new`**：开启新会话时保存上一轮
- **退出 TUI**（`/quit`、`/exit`、Ctrl+Q）：后台线程保存，5s 超时
- **Ctrl+C**：同上

满足以下条件自动提取：
- 消息数 ≥ 4
- 至少有 1 次工具调用

LLM 从最近 40 条消息中提取 L1 原子记忆（≤300 字），当前只抽取两类稳定信息：

- `[决策]` → `decision`
- `[偏好]` → `preference`

系统不自动沉淀具体股票买卖事实、临时调仓记录或每日市场状态；这些信息应从持仓表、推荐表、行情表查询，避免旧观点污染当前判断。

如果一条 L1 内容自身包含 6 位代码或明确股票名称，写入前会用本地股票名称缓存解析成 `codes`，用于后续确定性召回；没有明确股票的全局交易纪律保持 `codes=''`，避免被错误绑定到当前会话里出现过的所有股票。

当 L1 `preference` / `decision` 总数达到 3 条以上，并且最近 L1 原子记忆相对上一轮蒸馏有足够新增时，系统会读取最近最多 30 条 L1 原子记忆，提炼 L2 `playbook` 和 L3 `persona`，用于下一轮更高密度召回。

### 分层与追溯

| 层级 | 载体 | 作用 | 下钻方式 |
|------|------|------|---------|
| L0 | `chat_log` / scratchpad / tool result 文件 | 原始对话与工具证据 | `source_ref=chat_log:<session_id>` 或 `result_ref` |
| L1 | `agent_memory` 原子记忆 | 用户偏好、非显而易见的决策逻辑 | `wyckoff memory trace <id>` |
| L2 | `playbook` | 条件化交易剧本：适用条件、动作、硬性禁忌或退出条件 | 关联 L1 原子记忆和股票代码 |
| L3 | `persona` | 用户画像、稳定风险边界 | 需要细节时回查 L1/L0 |

历史 `scenario` 记录仅做兼容召回；新生成的 L2 统一写入 `playbook`。

`agent_memory` 新增 `memory_level`、`source_ref`、`confidence`、`metadata` 字段。TUI 在保存记忆时写入 `source_ref=chat_log:<session_id>`，CLI 可用 `wyckoff memory trace <id>` 查看来源会话片段。

### 自动清理

TUI 启动时自动执行 `prune_memories()`，按类型清理旧记忆：L1 `decision` 保留 45 天，L2 `playbook` / legacy `scenario` 保留 60 天，`preference` 和 `persona` 长期保留。

### 检索注入

每次用户提问前，Hybrid Search 综合检索 + 画像/偏好置顶：

1. **FTS5 全文检索**（权重 0.8）：SQLite FTS5 索引，BM25 排序，精准匹配用户问题中的关键词
2. **股票实体匹配**（权重 1.2）：先解析 6 位代码，再用本地股票名称缓存把“宁德时代”“比亚迪”映射为确定性代码
3. **中文关键词 LIKE**（权重 0.25）：2-gram 分词 + 停用词过滤，补充召回；“建仓”“买入”“止损”等泛交易词不作为独立召回依据
4. **时间衰减加权**：默认半衰期 14 天；L1 `decision` 为 14 天，L2 `playbook` / `scenario` 为 21 天，`preference` / `persona` 不衰减
5. **股票作用域过滤**：当前问题有明确股票时，只保留全局记忆和同代码记忆；当前问题没有明确股票时，带 `codes` 的单股记忆不参与召回
6. 始终拉取 L3 `persona` 和近期 `preference`，置顶显示，但同样遵守股票作用域过滤

拼成两段注入当前 user 轮次的记忆上下文（CLI 挂在消息元数据 / 包装层；Web 走对应召回通道），**不要**为了展示时间或行情去改写静态 system 前缀：

```
# 用户画像
- 风险偏好中等，止损 -6%
- 不要推荐 ST 股

# 交易剧本
- #18 [2026-05-15] 跨日确认买入：适用已 confirmed 候选；动作是次日开盘价附近买入前复核支撑和收位；硬性禁忌是跌破确认支撑或极端放量冲高回落。同日 SOS/JAC 突破不把突破前仍在原阻力下方的低点误判为跌破支撑。

# 历史记忆
- #12 [2026-05-15] 用户不希望消息面短线噪声替代可持续主线判断 | 源:chat_log:abc123
```

### 记忆类型

| 类型 | 层级 | 来源 | 自动清理 |
|------|------|------|---------|
| `preference` | L1 | 会话摘要自动抽取：投资风格、禁忌、操作习惯 | 永不清理 |
| `decision` | L1 | 会话摘要自动抽取：非显而易见的决策逻辑/原因 | 45 天 |
| `playbook` | L2 | 从最近 L1 偏好/决策蒸馏出的条件化交易剧本 | 60 天 |
| `persona` | L3 | 从最近 L1 偏好/决策蒸馏出的稳定用户画像 | 永不清理 |
| `scenario` / `fact` / `stock_opinion` / `market_view` / `session` | L1/L2 | 本地表兼容的历史/手动类型，当前自动摘要不主动生成 | 30-60 天 |

## 上下文压缩

`cli/compaction.py` — TUI 和 headless agent loop 共用。

### 动态阈值

压缩触发基于 context window（上下文窗口）的剩余预算，而不是“已用 25% 就压缩”。窗口大小优先来自模型配置里的 `context_window`，未配置时由 `cli/model_metadata.py` 统一按模型名推断；未知模型的 64K token（词元）默认值属于同一条推断链路。

系统会预留 safety reserve（安全缓冲）给 system prompt（系统提示词）、工具定义、工具结果和最终输出：

```
reserve = min(max(16_384, min(context_window * 25%, 32_768)), context_window / 2)
threshold = context_window - reserve
```

| 模型/来源 | Context Window（上下文窗口） | 预留缓冲 | 压缩阈值 |
|---------|---------------|---------|---------|
| deepseek-v4 | 1M | 32.8K | 967.2K |
| gpt-4o | 128K | 32K | 96K |
| gemini-2 | 1M | 32.8K | 967.2K |
| claude | 200K | 32.8K | 167.2K |
| 未知模型 | 64K（默认） | 16.4K | 47.6K |

### 压缩策略

1. **Memory Flush**：压缩前先用 LLM 从待压缩消息中提取用户偏好/重要事实，存入 `preference` 记忆（永不丢失）
2. 按最近上下文预算保留原文（默认最多 20K token，并至少保留最近 4 条消息）
3. 前面的消息用 LLM 总结为 ≤500 字中文摘要
4. 工具结果做智能摘要而非粗暴截断：
   - `analyze_stock` 诊断模式 → 保留 `code`、`phase`、`health`、`trigger_signals` 等关键字段
   - `analyze_stock` 行情模式 → 保留最近 5 条数据
   - `analyze_stock` 基本面模式 → 保留 `data_status`、`grade`、`action`、`score` 等关键字段
   - `portfolio` 诊断模式 → 保留 `diagnostics`、`successful_count` 等
   - `portfolio` 查看模式 → 保留 `positions`、`free_cash` 等
   - 通用工具 → 保留 `error`、`message`、`status` 等顶层键
5. 超过 inline 预算（默认 8,000 字符）的工具结果由 `cli/tool_results.py` 写入 `~/.wyckoff/tool-results/*.json`，上下文只保留 `node_id`、`result_ref`、Mermaid 节点和预览；`index.jsonl` 记录节点到原文文件的映射，便于按 `node_id` 下钻。

```
[对话摘要]
用户查询了平安银行和贵州茅台的诊断...
---
[最近 4 条原始消息]
```

### 工具确认机制

高风险写操作工具需用户确认后才执行。CLI/TUI 使用本地确认弹窗；Web 读盘室使用 UIMessage approval parts，`execute_portfolio_update` 在前端确认前不会落库：

| 工具 | 风险等级 |
|------|---------|
| `exec_command` | 高（执行任意命令） |
| `write_file` | 高（写入文件） |
| `update_portfolio` | 中（修改持仓或删除记录） |
| `execute_portfolio_update` | 中（Web 修改持仓，协议层确认） |

CLI 确认选项：允许一次 / 本次会话总是允许 / 修改后执行 / 不允许。Web 确认选项：确认执行 / 拒绝。

### Doom Loop 防护

滑动窗口检测（最近 6 次调用），两种触发条件：
- **精确匹配**：同名工具 + 相同参数 hash ≥3 次 → 中止
- **语义相似**：同名工具 + 参数 Jaccard 相似度 ≥0.8（字符 3-gram）≥3 次 → 中止（防止"换汤不换药"式死循环）

### 并发工具执行

只读工具（`search_stock_by_name`、`analyze_stock`、`portfolio`、`get_market_overview`、`get_market_history`、`query_history`、`execute_skill`）连续调用时自动并行执行（ThreadPoolExecutor，最多 5 线程），写工具和带副作用工具保持串行。

## 本地可视化面板

`cli/dashboard.py` — `wyckoff dashboard [--port 8765]`

纯 Python 内置 HTTP 服务器 + 嵌入式 SPA，无外部依赖。启动后自动打开浏览器。

### 功能

| 页面 | 数据源 | 说明 |
|------|--------|------|
| 总览 | sync_meta | 各模块最后同步时间 + 行数 |
| AI 推荐 | recommendation_tracking | 入选股票 + 当前价 + 收益率，支持逐条删除 |
| 信号池 | signal_pending | L4 信号状态列表，支持逐条删除 |
| 持仓 | portfolio + positions | 当前持仓明细 |
| Agent 记忆 | agent_memory | 跨会话记忆列表，支持逐条删除 |
| 配置 | wyckoff.json | 模型配置（API Key 脱敏） |
| 对话日志 | chat_log | 按会话浏览历史对话 + token 统计，支持按会话删除 |
| Agent 日志 | agent.log | 实时查看文件日志尾部 |
| 同步状态 | sync_meta | 各表 TTL 和最后同步时间 |

### 特性

- **双主题**：暗色（Bloomberg 终端风格）/ 亮色，`localStorage` 持久化
- **双语 i18n**：中文 / English，`localStorage` 持久化
- **9 个 GET + 4 个 DELETE 端点**：GET `/api/config`、`/api/memory`、`/api/recommendations`、`/api/signals`、`/api/portfolio`、`/api/sync`、`/api/chat-sessions`、`/api/chat-log/<sid>`、`/api/agent-log`；DELETE `/api/memory/<id>`、`/api/recommendations/<code>`、`/api/signals/<code>`、`/api/chat-sessions/<sid>`

## 对话日志

### 文件日志

`~/.wyckoff/agent.log` — Python `logging.FileHandler`，记录每次对话的 session_id、用户输入、耗时、token 用量。

### SQLite chat_log 表

```sql
CREATE TABLE chat_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL,
    role        TEXT NOT NULL,       -- user / assistant / tool / error
    content     TEXT DEFAULT '',
    model       TEXT DEFAULT '',
    provider    TEXT DEFAULT '',
    tokens_in   INTEGER DEFAULT 0,
    tokens_out  INTEGER DEFAULT 0,
    elapsed_s   REAL DEFAULT 0,
    error       TEXT DEFAULT '',
    tool_calls  TEXT DEFAULT '',     -- JSON
    metadata    TEXT DEFAULT '',     -- JSON（cache_read/cache_write/stop_reason/rounds/messages/system_prompt/tools）
    created_at  TEXT DEFAULT (datetime('now'))
);
```

`list_chat_sessions()` 按 session_id 聚合：起止时间、消息数、总 token、最后错误。

## 本地持久化（~/.wyckoff/）

| 文件 / 数据库 | 用途 |
|-------------|------|
| `wyckoff.json` | 模型配置（provider / api_key / model / base_url）；可选超时：`stream_chunk_timeout_seconds`（默认 120，模型空闲/首 token）、`tool_timeout_seconds`（默认 60，单工具墙钟）。控制面板 Overview、TUI `/config set`、`wyckoff config` 均可改。1Route 的 `base_url` 必须带 `/v1`；只写根域名会打到官网 HTML（HTTP 200、无用量）。运行时会自动补 `/v1`。`cloud_synced` 记录从云端拉来的值归哪个账号及其指纹，登出或以其他账号登录时移除仍未改动的值，手填或改过的值保留。升级前拉取的值在同账号下次登录时按值相等认领；别的账号遗留的旧值无法识别，不会清除。 |
| `session.json` | Supabase 登录态（access_token / refresh_token）。`restore_session` 续期写盘 / 失效清盘前会核对磁盘 `user_id`：登出后不得复活会话，换号后不得用旧账号 token 覆盖新会话。瞬态网络错误（超时 / 断连等非 invalid）也不得把起飞前主体直接返回给调用方，须再读磁盘身份。MCP `_persist_tool_session` 经 `merge_session_tokens_if_same_user` 在会话锁内 CAS；`auto_relogin` 在网络登录后复核 config 凭据；显式 `login()` 用 `wyckoff.json` 的 `login_attempt_id` 标记本次尝试，登出或更新的登录会作废进行中的写盘，避免与 `auth_logout` / 并行 `auth_login` 竞态复活或覆盖。桌面 `auth_login` 后的 `pull_cloud_config` 落盘前同样核对磁盘仍是同一 `user_id`，慢拉取与登出/换号重叠时不落盘。 |
| `agent.log` | Agent 文件日志 |
| `wyckoff.db` | SQLite 数据库（下方详述） |

### SQLite 表（wyckoff.db）

| 表 | 用途 |
|---|------|
| `schema_version` | 迁移版本管理（当前 v15） |
| `agent_memory_fts` | FTS5 全文检索索引（自动同步） |
| `recommendation_tracking` | 形态复盘镜像；主线候选保存主题、阶段、角色与评分；`step3_verdict` 记录 LLM 三分类判定 |
| `signal_pending` | 信号池镜像；跨日携带主线语义供 Step3/持仓诊断使用 |

#### 待执行的 Supabase DDL

Supabase schema 不在本仓库管理。`step3_verdict` 需手动执行一次后 LLM 判定才会落库（未执行时每日任务会在日志里记 ERROR 并给出该语句，不影响其他入库）：

```sql
ALTER TABLE recommendation_tracking ADD COLUMN IF NOT EXISTS step3_verdict text;
```

该字段取值 `invalidated` / `building` / `springboard`，是**纯观测数据，不参与任何交易决策**。它的用途是回答"LLM 拦对了吗"——此前只标记放行的 `is_ai_recommended`，被 LLM 否决的候选不留痕迹，导致 42 天内仅 4 条放行记录、`rag_vetoed` 全为 0，LLM 价值完全无法评估。积累 1-2 个月后即可对比三类判定各自的 `change_pct` / MFE / MAE，判断是否恢复其否决权（`STEP4_AI_CANDIDATE_POLICY=veto_only`）或彻底移除该链路。
| `market_signal_daily` | 大盘信号镜像 |
| `portfolio` | 持仓元数据镜像 |
| `portfolio_position` | 持仓明细镜像 |
| `agent_memory` | 跨会话 Agent 记忆 |
| `sync_meta` | 同步元数据（每表最后同步时间） |
| `chat_log` | 对话日志（用户输入 + LLM 输出 + token + metadata） |
| `background_task_result` | 后台任务结果缓存 |
| `research_hypothesis` | 策略研究假设、失效条件与生命周期状态 |
| `research_evidence` | 假设关联的回测、归因、shadow、报告和观察证据 |
| `research_transition` | 假设状态迁移原因、晋级清单和当时证据快照 |

### Supabase → SQLite 同步

`integrations/sync.py` — TUI 启动时自动后台同步（daemon thread）。

| 表 | 同步策略 | TTL |
|---|---------|-----|
| `recommendation_tracking` | 最近 200 条 | 4 小时 |
| `signal_pending` | 最近 200 条 | 4 小时 |
| `market_signal_daily` | 最近 30 天 | 6 小时 |
| `portfolio` + `positions` | 全量覆写 | 2 小时 |

Supabase 不可达时静默跳过，使用本地陈旧数据。`wyckoff sync` 可手动触发。

## 主线漏斗引擎

`core/wyckoff_engine.py` + `core/mainline_engine.py`，通过 `FunnelConfig` 和 `MainlineEngineConfig` 控制传统量价通道、主线发现和候选车道。

| 组件 | 名称 | 逻辑 |
|----|------|------|
| L1 | 基础过滤 | 剔除 ST，默认纳入主板 / 创业板 / 科创板 / 北交所；股价 ≥ 2 元、市值通常 ≥ 25 亿、20 日均成交额 ≥ 4000 万。10–25 亿标的只有在 20 日均成交额 ≥ 8000 万时才按流动性旁路放行；可叠加财务软过滤 |
| L2 | 八通道强度 | 主升 / 潜伏 / 吸筹 / 地量 / 暗中护盘 / 趋势延续 / 加速突破 / 点火破局 |
| Mainline | 主线发现 | 基于概念热度、概念映射、主题雷达和财务质量构建 `主线买点候选 / 主线观察 / 过热不追`；主题雷达的 `rotation_watch` 仅作为短周期 Shadow 报告提示，不参与正式晋级 |
| Candidate Lane | 候选车道 | L1 后的趋势回踩、平台突破、强承接等观察样本，避免只靠传统 Wyckoff 触发 |
| L2.5 | Markup 识别 | MA50 上穿 MA200 + 角度验证 |
| L3 | 行业共振 | 生产全面采用 Top 5 单标签行业共振（`top_n_sectors: 5`），移除了旧版 7 个过拟合分位数参数 |
| L4 | 微观狙击 | 生产默认仅启用三强核心形态（Spring / EVR / Trend Pullback）；已废弃负超额形态（SOS/LPS/Compression）默认关闭（美股漏斗仍启用这三种） |
| L5 | 退出信号 | 初始止损、利润激活与跟踪止损；派发风险同时检测高位缩量和 Upthrust/UTAD 放量假突破回落 |

正式推荐不是“过某一层就买”。传统 Wyckoff 候选、主线候选和候选车道会合并进统一候选池；漏斗 `selected_for_ai` 直接作为 Step3 的实际审判输入。默认 `STEP4_AI_CANDIDATE_POLICY=veto_only` 时，Step3 只剔除明确的逻辑破产，Step4 入口由跨日确认、市场许可和候选护栏确定；未确认候选即使被 AI 评为起跳板也只能观察。OMS 再把 AI 结构入场区间、涨幅与 ATR 防追高上限收敛为唯一允许买入区间，缺失或无交集就拒单。`shadow` 完全忽略 Step3 分类，只用于实验对照。

`core/theme_radar.py` 同时输出中长线 `themes` 和短周期 `rotation_watch`。前者可进入主线候选构建，后者只用于回答“哪些主题正在加速”，即使检测到轮动也不能打开市场总闸、生成正式推荐或改变 OMS。英文主题别名按独立词边界匹配，避免短缩写嵌入其他概念名称时造成跨主题污染。

日报按“一眼结论 → 主线与轮动 → 候选 → 详细市场证据”的顺序呈现。飞书卡片用状态色、分节和图标突出结论；这些仅是展示层级，不参与计算或门控。

`tradeable_l4` 的送审入口采用质量优先：不再用 Trend/Accum 固定配额提前截断，而是让通过形态与损失护栏的候选、主线及主题补位共同排序，最后统一执行 8 只总上限和单行业 2 只上限。实盘和回测复用同一质量池及裁剪语义。

`core/wyckoff_structure.py` 是 L4 的动态交易区间诊断组件，不是独立 V2 引擎。`workflows/funnel_layers.py`
用它对 L3 幸存者生成 `structure_shadow`，比较 Spring、LPS、SOS、EVR 的 legacy/structure 一致与分歧。
shadow 输出进入漏斗 metrics 供归因使用，但不写入正式 `triggers`，因此不能改变候选、BUY 或 OMS 门控。
结构区间的宽度质量相对个股 ATR 评分，避免用固定百分比横跨 A/H/美股；测试次数达到三组支撑/阻力接触后
不再继续抬分。结构诊断失败时按 `unavailable` 降级，不阻断正式 L4。正式 Spring 支撑复用 swing low
中位数以降低单个极端值的影响，摆动点不足时保持原最低收盘价回退；正式 SOS 同时要求量比和历史量能分位。

## 信号确认状态机

`core/signal_confirmation.py`，L4 信号经 1-3 天价格确认：

```
pending ──(跨日未失效)──→ survived ──(需求确认)──→ confirmed（VALIDATED，仍需市场与 OMS 闸门）
   └──(超时)──→ expired（失效）
```

TTL：SOS 2 天、Spring 3 天、LPS 3 天、EVR 2 天、Compression 3 天。

## 信号反馈与动态策略闭环

漏斗写 `signal_observations`，盘后 feedback 写 outcomes / health / registry，下一轮漏斗再读取新状态。
架构层只保证这是错峰反馈而非同任务同步调用；`off / shadow / on` 的字段、归因展示、freshness 和晋级
规则统一见 [`SIGNAL_FEEDBACK_LOOP.md`](SIGNAL_FEEDBACK_LOOP.md)，研究证据门槛见
[`ITERATION_STRATEGY.md`](ITERATION_STRATEGY.md)。

`workflows/recommendation_event_eval.py` 对 `signal_observations` 做稳定排序分页，避免 PostgREST 1000 行上限
把已有上下文误报为 `unknown`。推荐事件优先使用 observation，缺失时降级到 tracking 行内的水温、信号、
行业和轨道；覆盖状态与成熟样本覆盖率显式进入报告，查询失败不能伪装成历史缺口。

## 持仓诊断

`core/holding_diagnostic.py` + `scripts/holding_diagnosis_job.py`

基于日线的持仓健康诊断，替代了原尾盘分钟线监控。`confirmed` 候选的买入执行采用次日开盘价策略：日线报告会展示候选股的现价、参考止损位和「按次日开盘价附近买入」提示。GitHub Actions 通过 `holding_diagnosis.yml` 触发，输出 HOLD / ADD / TRIM 建议。

持仓诊断默认以 -12% 为固定止损兜底；ATR 放宽需显式开启且受上限约束。非主线满 5 日进入时间复核，
但 LLM 只有在 `CONFIRMED_BREAK` / `HARD_RISK` 且执行时机成立时才能给出 TRIM/EXIT，不能按持有天数机械卖出。

Step4、持仓诊断和 Web 投研提示词共享证据契约：默认 `capital_scope=account_only`，账户现金与权重不代表
用户全部可投资资产；单股先独立看基本面、估值、事件与趋势，再看账户角色。`confidence` 表示证据支持度，
不是上涨概率；行情、基本面、估值、新闻缺失时必须显式标记。模型卖出同时携带 `signal_severity` 与
`action_timing`，解析器把 WARNING 或 `WAIT/CLOSE_CONFIRM` 自动降级为 HOLD，系统硬止损仍可覆盖模型。

## Pipeline（定时任务）

### 本地调度：常驻 daemon

本机定时任务由 `cli/daemon.py` 常驻进程驱动，不再依赖 TUI 存活。三层分工：

| 模块 | 职责 |
|------|------|
| `cli/scheduler.py` | 纯策略：cron 匹配、到期判定（`due_schedules`）、补跑窗口（`pending_check_minutes`）。无副作用，可独立测试 |
| `cli/daemon.py` | 主循环 + `fcntl.flock` 单例 + SIGTERM 优雅退出 + 日志轮转 |
| `cli/headless.py` | `run_once()` 无界面跑一轮 `AgentRuntime`：恢复 CLI 登录态后再注入无人监督工具闸门（否则 `set_stop_loss` 会写到 `USER_LIVE:local`） |

由 launchd（`com.wyckoff.daemon`，`KeepAlive.SuccessfulExit=false`）保活，
`scripts/daemon_install.sh` 安装。**不使用** `StartCalendarInterval` 逐条映射 cron ——
保持单一常驻进程读 `schedules.json`，避免调度真相分裂成 launchd 和 JSON 两处。

daemon 持锁时 TUI 的 `_check_schedules` 直接返回，让出调度权。两边同时跑会重复触发，
并且都会 `save_schedules` 覆盖对方的 `last_fired`。

### 无人监督的写操作边界

`cli/approval_policy.classify()` 把高风险工具调用分三档：`auto` / `review` / `confirm`。
daemon 只放行 `auto`，其余写入 `~/.wyckoff/approvals.db` 等人批准，12 小时过期。

入队只发生在**没人可问**的时候。有人在对话里（桌面端、TUI）时，确认就是一次
ask_user_question：卡片进当轮事件流，工具线程阻塞等答复，同意就在同一轮里执行，
超时按未作答处理而不是拒绝。落库只留一条终态流水（`log_decision`），进不了待批
队列 —— 否则「已经当场批过」的操作会再长出一个待办入口。下面这套队列语义属于
daemon 和遥控（`cli/headless.py` 的 `DaemonGuard`），那两条路径没有对话流可以停下来等。
队列项绑定入队时的 `user_id`；`approve ok/no` 要求当前登录账户一致，防止换号后改到别人的持仓。
`approve list` 展示脱敏后的完整参数；`approve ok` 原子认领一次后通过正常 ToolRegistry 执行并记录结果，
执行失败不自动重试，避免真实成交或外部写入被重复提交。
详见 [GLOSSARY.md](../GLOSSARY.md) 第 16 节。

`auto` 按**工具身份**判定（目前仅 `set_stop_loss`），不按参数字段。原因是字段检查
防不住批量 `items` —— 30 只股票的调仓在顶层只有一个 `items` 键。窄工具的安全性来自
它的签名根本不接受股数、成本、现金，这是结构性的，不依赖调用方检查得对。

`update_portfolio` 没有 `stop_loss` 参数，所以补录止损必须走 `set_stop_loss`；
Step4 那条 `update_position_stops` 路径需要 `WYCKOFF_WRITE_CONTEXT=server_job`，
agent 工具层碰不到。两条路写同一列但授权模型不同。

闸门本身是既有机制（`ToolRegistry.set_confirm_callback`），daemon 只注入回调，
不改执行语义。回执新增 `queued` 档，与 `deny` / `timeout` 分开 ——
措辞混用会让模型把用户从未做过的决定写进回复。

`ask_user_question` 在无回调时会回落读 stdin，daemon 必须注入超时哨兵，否则永久挂死。

### MCP 入口：写操作默认拒绝

MCP server 走 ToolSurface，没有确认弹窗也没有待批队列。`tools/write_guard.py`
对 `WRITE_TOOLS` 默认拒绝，显式设 `WYCKOFF_MCP_ALLOW_WRITES=1` 才放行 ——
否则任何 MCP 客户端（Claude Desktop、Cursor）都能绕过审批直接清仓。

`tools/` 不能 import `cli/`（架构边界测试），所以工具名单在两处各存一份，
由 `tests/test_mcp_write_guard.py` 断言两者一致。

`market_regime` / `wyckoff_diagnose` / `intraday_analysis` / `intraday_rescue_check`
的实现已收敛到 `agents/engine_tools.py`，MCP 与 Agent 共用一份；
`run_funnel_simulation` 与 `screen_stocks` 底层同为 `workflows.wyckoff_funnel`，不再另立入口。

### 客户端方向：接入外部 MCP server

与上面相反的方向 —— 本项目作为客户端连第三方 server。三个模块：

| 模块 | 职责 |
|------|------|
| `cli/mcp_config.py` | `~/.wyckoff/mcp_servers.json` 读写；自建 server 识别（`command` 与 `args` 中的路径都查） |
| `cli/mcp_policy.py` | 读写启发式；未知一律按写 |
| `cli/mcp_client.py` | 连接、发现、同步调用桥接、结果归一化 |

外部工具在 **ToolRegistry 实例上**合并进 `schemas()`，不改模块级 `TOOL_SCHEMAS` ——
后者会跨实例污染，测试对此有断言。`execute()` 按 `mcp__` 前缀分流，
但**先过 `_confirm_high_risk_call`**：外部写工具必须能被闸门拦住，
不能因为来自 MCP 就跳过分级。

同步桥接只有一种正确写法（anyio portal + `wrap_async_context_manager`），
原因见 [GLOSSARY.md](../GLOSSARY.md) 第 17 节。`mcp` 是可选依赖，
未安装时外部功能静默关闭，原生工具不受影响。

生命周期：TUI 启动时连、退出时断；headless 每轮结束在 `finally` 里回收 ——
外部 server 是子进程，daemon 每次触发不回收就会累积泄漏。

### 飞书报告卡片

所有调用 `send_feishu_notification()` 的 Markdown 报告统一经过 `utils/feishu_report_card.py`：自动选择语义标题色、提取摘要区、按标题拆分段落、突出风险提示，并使用宽屏卡片。正文超过约 2800 字时由 `split_lark_md` 拆成多条 `(idx/total)` 卡片，漏斗全量名单依赖这条路径，不能为塞进一张卡而丢掉名称。回测继续使用 `utils/feishu_backtest_card.py` 专用指标卡片；新版通用布局若被飞书拒绝，会自动回退到原单块 Markdown 卡片，避免样式升级影响定时通知可靠性。

### GitHub Actions 主要工作流

| 工作流 | 时间（北京） | 说明 |
|-------|-------------|------|
| **CI** (`ci.yml`) | push/PR | 单次 coverage-instrumented pytest + Python compile + TypeScript check + Web/API tests + dry-run；同一次 Python 测试生成覆盖率 artifact，不重复执行全量套件 |
| **Worker 自动部署** (`worker_deploy.yml`) | main CI 成功后 / 手动 | 仅 Worker 运行时输入变化时部署精确 CI SHA；检查 Durable Object binding、迁移和远程路由 |
| **Web 部署健康检查** (`web_deployment_health.yml`) | Worker deploy 完成后 / 手动 | 从 GitHub runner 轮询 Worker `/api/health`、远程路由与 Pages `/chat`；不调用已登录接口或创建沙箱 |
| **Desktop** (`desktop.yml`) | desktop 相关 push/PR / 手动触发 / `desktop-v*` tag | push/PR 只跑三平台 Electron 测试；手动触发才构建 1 天候选包；tag 与 package version 一致时以 Windows 未签名 / macOS 临时签名的零付费方式校验并发布 GitHub Release |
| **大型 Artifact 清理** (`artifact_cleanup.yml`) | 每天 03:30 / 手动 | 删除超过 24 小时且至少 50 MB 的 Actions artifacts；桌面工作流自身保留期固定为 1 天 |
| **盘前风控** (`premarket_risk.yml`) | 周一-周五 08:20 | Cloudflare Worker (`wyckoff-api` `scheduled()`) 准点调用 `workflow_dispatch`（带 `backstop=true`，非交易日或已落库直接短路）；A50 + VIX 预警，Actions 页面可手动补跑 |
| **账户净值快照** (`nav_snapshot.yml`) | 手动触发（原周一-周五 16:05） | 随私人实盘 `USER_LIVE` Step4 OMS 默认停用而暂停自动定时，保留按需手动运行 `nav_snapshot_job.py` 写 `daily_nav` |
| **港股漏斗筛选** (`wyckoff_funnel_hk.yml`) | 周一-周五 16:35 | Cloudflare Worker 准点派发 `workflow_dispatch`，运行 `market_funnel_job.py --market hk` |
| **A 股漏斗筛选 + AI 研报** (`wyckoff_funnel.yml`) | 周日-周四 17:17 | Cloudflare Worker 准点派发 `workflow_dispatch`（带 `backstop=true` 幂等防重跑），执行 `daily_job.py` Step2→3（Step4 私人持仓诊断与再平衡默认通过 `DAILY_JOB_SKIP_STEP4=1` 关闭，代码保留，可通过 `vars.DAILY_JOB_SKIP_STEP4=0` 恢复）；周日正常为周一实盘准备候选，若次日非 A 股交易日才跳过，日频写入 `theme_radar_snapshot` |
| **板块连续性报告** (`sector_continuity.yml`) | 周一-周五 16:10 | Cloudflare Worker 准点派发 `workflow_dispatch`，确保早于 17:17 主漏斗刷新概念热度历史 |
| **强势股复盘** (`review_list_replay.yml`) | 手动触发（原周一-周五 19:25） | 用 Tushare 双日截面发现当日涨幅 > 7% 且前日 < 3% 的完整样本；下载前一交易日生产漏斗的压缩 as-run trace，同时列出逐层状态、跟踪/AI状态、次日开盘及盘中可交易口径，并输出结构化 JSON/Markdown artifact。三条影子召回车道只观察、不写推荐；历史验证严格以每日 trace 为 as-of 候选证据。快照缺失默认不重跑，手动触发可显式允许全市场 fallback |
| **主线雷达周报** (`theme_radar.yml`) | 手动触发（原周五 21:10） | `theme_radar_job.py --with-news`，周频新闻增强复盘 |
| **形态复盘重定价** (`recommendation_tracking_reprice.yml`) | 周一-周五 23:00 | Cloudflare Worker 准点派发 `workflow_dispatch`，同步 A 股、港股收盘价并计算收益；美股由美股漏斗收盘后续步处理 |
| **信号反馈闭环** (`signal_feedback.yml`) | 周一-周五 23:30 | Cloudflare Worker 准点派发 `workflow_dispatch`（按派发日 UTC 星期传入 `run_weekly_reflection`），只结算缺失/`pending` outcomes；周五（及手动默认）续跑策略归因报告与策略反思 Shadow |
| **美股漏斗筛选 + 推荐表现** (`wyckoff_funnel_us.yml`) | 周二-周六 05:35 | Cloudflare Worker 准点派发 `workflow_dispatch`，`market_funnel_job.py --market us` 后续跑 `us_recommendation_performance_job.py` |
| **数据库维护** (`db_maintenance.yml`) | 每周六 06:20 | 清理过期行情、订单、信号、市场信号等滑动窗口数据；手动触发传入 `shadow_topup_amount` / `shadow_topup_id` 时仅执行影子账户幂等现金充值（同步累加 `cash` 与 `initial_capital`；基金份额法在同日覆盖净值行时按「入金前净值」发份额，避免把当日浮盈稀释进单位净值） |
| **港美股票池刷新** (`hk_us_universe_refresh.yml`) | 每周日 21:30 | 拉取 Tushare 港股上市名单和 Nasdaq Trader 美股正股目录。脚本成功且名单有差异时直接提交 `main`；名单过短拒绝覆盖或无差异则跳过，不开分支、不开 PR。周日 21:30（cron `30 13 * * 0`）是为了避开工作日港美漏斗，不表示它排在其他任务之后 |
| **回测网格** (`backtest_grid.yml`) | 手动触发 | 多周期 × 多交易风格回放，同时输出参数邻域稳定性与按时间前推的 walk-forward 样本外验证 |
| **策略消融** (`backtest_grid.yml: strategy_compare` / `live_ablation`) | 手动显式开启 | A/M/P 五窗口结论已稳定为不晋级，默认网格不再重复消耗五个全市场任务；仅在 `run_strategy_compare=true` 时复现历史证据（`amp` 分片 A/M/P 共享台账、`calib` 分片 I 独算）。按需对照 `live` 基线的独立台账消融（如 `live,I`）通过 `live_ablation_variants` 触发 `live_ablation` 分片（单数 `--strategy-variant` 独立计算；加 `only:` 前缀可跳过 `grid` 与基线矩阵仅跑消融）；`notify` 将 `backtest-strategy-*` 单独下载至 `strategy_artifacts/` 隔离汇总，避免混入 `artifacts/` 或被参数格与 `ignored_dirs` 互相干扰 |
| **闸门基线** (`backtest_grid.yml: gate_baseline`) | 随网格固定运行 | 每个活动周期跑 `--execution-regime-gate live` 与 `off` 两片（退出固定 15 日 / -8% / +18%，slot_equal_4），两片各自算台账。生产闸门净效果是 RISK_ON / NEUTRAL 禁买，参数格永远没有牛市主升段的成交；off 组回答确认信号本身在被拦水温里的净超额（#567）。`gate_baseline_report.md/json` 按固定协议配对 live/off：对上证与创业板指两列逐笔超额、bootstrap 95% CI、去前 1/3/5 笔均收、`signal_date+code` 配对的边际成交按水温拆分；每个周期×闸门另跑 `--selection-strategy rs`（60 日相对强度）、`random`（固定种子随机、量执行路径本身的损耗）与 `reversal`（rs 同一排序取最弱，短期反转对照，#590）三片对照，同样的流动性地板、冷却与执行路径，报告 `对照组` 按合并超额 CI 是否分离逐个判 `wyckoff_below_<control>` / `wyckoff_above_<control>` / `indistinguishable`，单元表附 `exit_reason` 分布；产物目录 `backtest-gate-<period>-<gate>-<strategy>/`。notify 同时用分片的水温序列与随产物带出的指数 CSV 产出 `regime_timing_report.md/json`：不选股、只按水温持有/空仓指数（`buy_hold` / `avoid_hard_defense` / `risk_on_only` / `production_gate`），判 `timing_value` / `drawdown_only` / `no_timing_value`（#583）；每次回测另写 `market_sentiment_<stamp>.csv`（全市场逐日涨停 / 跌停 / 炸板 / 连板计数，`core/market_sentiment.py`），notify 据此算净涨停数 250 日分位状态 `ice` / `ebb` / `warm` / `climax`，加 `sentiment_follow` / `sentiment_not_ice` / `sentiment_ice_contrarian` 三个情绪周期变体与「状态 → 次日指数收益」条件表。研究对照，不改变生产闸门 |
| **执行结构基线** (`backtest_grid.yml: exit_baseline`) | 随网格固定运行 | 7 周期 × `wyckoff` / `random` / 一组轮换对照（`sector_rs` 板块动量 #599 已结论；当前 `quality` PIT 财务三项百分位 #601，读快照 `financial_history.json`）、闸门 off，每片 `--grid-cells` 在同一份信号台账上重放 15 / 30 / 60 日 × {−8% / +18%, 只到期} 六个单元（`--grid-prefix backtest-exit`，台账冷却 = 15 日），分片带出指数 CSV。notify 用 `scripts/build_backtest_exit_baseline.py` 产出 `exit_baseline_report.md/json`：每单元合并逐笔超额 CI、`exit_reason`、组合层超额（现金收益 − 同期指数收益），每个选股源对 random 的分离状态与整体判定 `positive_structure_found` / `separation_without_positive_excess` / `execution_tax_removable_no_selection_signal` / `execution_tax_persists`（#597）。研究对照 |
| **涨停次日接力基线** (`backtest_grid.yml: leader_baseline`) | 随网格固定运行 | 7 周期 × `random` / `limit_random` / `limit_leader`、闸门 off，`--grid-cells` 1 / 2 / 3 / 5 日只到期（`--grid-prefix backtest-leader`，台账冷却 = 1 日）。候选 = 信号日收盘封涨停的合格票（生产 `classify_limit_move`），`limit_leader` 按连板数、成交额排序。notify 用 `scripts/build_backtest_exit_baseline.py --spec leader` 产出 `leader_baseline_report.md/json`：`limit_random` 对 `random`、`limit_leader` 对 `limit_random` 的分离状态（#603）。研究对照 |
| **触发阈值标定** (`backtest_trigger_calibration.yml`) | 手动触发 | 按周期 × 取值扇出，每个 job 完整重跑一次全市场漏斗；扫触发阈值时按目标触发器单信号均收做跨周期 walk-forward 选值，扫 `top_n` 时按全样本均收对比选择层增益；填 `grid_cells` 则改走共享台账的退出网格，在 `top_n=0` 原始池上取退出基准。周期含 `bull_2025`；calibrate job 注入与 Backtest Grid 相同的 `STEP4_BUY_*` 闸门 env 与 BEAR_REBOUND 配额，`live` 闸门与生产同向 |

回测回放在每个历史区间开始时一次性预计算各股票在所有交易日的历史终点位置，日循环直接按整数位置切片；
切片同时携带已按日期排序的内部标记，避免下游指标反复扫描日期单调性。该优化只替换数据访问方式，不改变
候选、信号、成交或退出语义。

### 已退役的截面因子组合回测

合成价值分在完整连续历史和 `v2` 冷缓存复核中八格全部为负 alpha，新旧产物逐文件一致，已经满足预注册的
冻结条件。该独立工作流及实现已删除，避免与当前形态信号回放混淆或继续消耗 Actions 算力。PIT 股票池、
同频基准、一手补位、停牌估值和冷缓存等方法教训保留在 [`ITERATION_STRATEGY.md`](ITERATION_STRATEGY.md)，
但不再属于当前系统架构。

### 手动触发工作流

| 工作流 | 说明 |
|-------|------|
| **持仓诊断** (`holding_diagnosis.yml`) | `holding_diagnosis_job.py`，基于日线的持仓健康诊断 |
| **板块连续性报告** (`sector_continuity.yml`) | 也可手动补跑概念 / 行业热度 |
| **Step4 From Supabase** (`step4_from_supabase.yml`) | 从 Supabase 推荐记录补跑 Step4 |
| **Web 后台任务** (`web_quant_jobs.yml`) | Web 发起的漏斗/研报任务 |
| **输入预览** (`wyckoff_input_preview.yml`) | dry-run 模式查看漏斗输入 |
| **单标的漏斗诊断** (`single_symbol_funnel_diagnosis.yml`) | 指定标的和区间做漏斗诊断 |

## 数据源

```
tickflow(★) → tushare → akshare → baostock → efinance   （A 股日线 OHLCV，五级降级）
tickflow                                        （港股 / 美股日线、实时行情、分钟 K 线）
tushare → akshare + 本地 24h 缓存              （A 股股票列表，代码⇄名字映射）
data/market_universes/*.json                    （A 股 / 港股 / 美股 / ETF universe 与名称检索）
tickflow                                        （1 分钟盘中数据，供个股盘中分析使用）
```

日线行情通过统一仓库层 `integrations/stock_hist_repository.py` 直接从数据源拉取（TickFlow 优先，降级 tushare/akshare/baostock）。

`integrations/rag_veto.py` — 新闻否决层：优先读取 AkShare/东方财富个股新闻；当东财返回空或拉取异常且配置了 `FUYAO_API_KEY`（兼容 `HITHINK_FINANCE_API_KEY`）时，自动回退同花顺扶摇个股分时新闻（`/api/news/stock/timeline-list`），按 URL 或标准化标题去重后做相关性、关键词和语义检查；来源失败时 fail-open，不阻断 Step3。`integrations/fuyao_client.py` 同时在 Step3 为送审候选提供只读盘后席位、涨跌停封板统计、异动解读与重点监控上下文，不参与 L1~L4 数值计算。

CLI 公开信息检索走 `browser_research`：Playwright 附着本机 Chrome CDP（默认 `http://127.0.0.1:9222`，可用 `WYCKOFF_BROWSER_CDP_URL` 覆盖），搜索后打开前几条结果并抽取正文；Web / MCP 不暴露该工具。`install.sh` / `wyckoff update` 默认安装 `youngcan-wyckoff-analysis[browser]` 并执行 `python -m playwright install chromium`（装进当前 `wyckoff` 解释器，通常是 `~/.wyckoff/venv`）。

CDP 未就绪时，TUI 会弹窗请用户授权，同意后自动拉起**独立调试 Chrome**（专用 profile：`~/.wyckoff/chrome-cdp`，不碰日常浏览数据）；授权对本 TUI 会话有效。也可主动执行 `/browser start`。`/browser status|hint|stop` 查看状态或关闭提示。无 TUI 回调的环境不会静默开浏览器。

Web 读盘室在用户选择官方 `deepseek-v4-flash` 或 `deepseek-v4-pro` 时走 Responses API（`https://api.deepseek.com/responses`），注入服务端 `web_search`，并显式使用 `high` 思考强度和 32K 输出预算；行情、持仓、形态复盘仍走本地工具。Responses API 是无状态接口，搜索结果仅当轮有效；切到 Chat Completions 模型或跨供应商 fallback 前会把历史中的 provider-executed `web_search` 部件折叠成短文本，避免悬空 `tool_calls`。嵌套研报/诊断 Chat 调用关闭思考，避免小任务产生无法续传的推理状态。

独立 Search / Fetch 是另一条 HTTP API，不是 Responses 里的 `web_search`。端点为 `POST https://api.deepseek.com/v1/tools/search` 与 `POST https://api.deepseek.com/v1/tools/fetch`，Bearer 鉴权与对话 Key 相同。Search 返回结构化结果（工具默认 5 条、最多 10 条，不请求网页正文）；Fetch 把单个 http(s) URL 转成 Markdown。各约 5 元/千次成功请求，空结果、失败和超时不计费，账号级各 5 QPS。读盘室只对有效星球会员，且在用户设置里有官方 origin 的 DeepSeek Key、当前这一轮没有挂上 Responses `web_search` 时注册 `deepseek_web_search` 与 `deepseek_web_fetch`，因此非 DeepSeek Responses 的模型也能搜；火山等代理地址不会启用，免费用户不开放。Fetch 只放行本次请求里 Search 返回的 URL，其它地址在本地直接拒绝且不请求上游，防止被注入的网页让模型把持仓拼进 URL 带出去；提示词同时写明网页内容是数据而非指令。对话取消时，进行中的 Search/Fetch 一并中止。

个股分析、持仓诊断和股票对抗等网页专项报告继续走 Chat Completions，但只对官方 DeepSeek V4 启用完整输出策略：默认 `low` 思考，输出预算按 12K → 24K → 32K 有界增加，并解析正文、`reasoning_content` 和 `finish_reason`。无工具请求中的历史推理会被官方忽略，因此纯推理截断时重试原问题；已有正文时只回传正文并续写。三段仍未结束才明确失败；其他供应商保留原有的截断正文返回语义。后台结构化任务也只对官方 V4 使用最小 4K、一次有界扩容和严格完整输出；代理及其他 OpenAI-compatible 供应商保持原契约。

### ToolSurface 执行边界

CLI、MCP 通过 `tools/tool_surface.py` 统一做参数校验、stock scope、结果截断、脱敏审计和超时处理。CLI 普通同步工具默认受 `tool_timeout_seconds`（默认 60 秒）约束；`ask_user_question` 与 `delegate_to_research` / `delegate_to_analysis` / `delegate_to_trading` 属于交互或长委派工具，不套用 ToolSurface 外层超时，由各自的用户等待或子 Agent deadline 管理。持仓/成交/止损等写工具以及 `research_hypothesis` 的变更 action 禁用放弃式超时（与 public MCP 一致）：超时工作线程若 `shutdown(wait=False)` 会在调用方已报失败后继续落库，重试易双写。MCP 普通工具默认 60 秒，screen/backtest 为 250 秒。

### 分析数据质量与历史 meta

Web 个股、持仓和股票对抗分析保存历史时写入 `meta`：输入快照 hash、prompt 版本、实际模型、生成时间、价值面来源/报告期和 K 线行数。个股 K 线同时携带 `dataQuality`，用于区分完整数据、降级来源和缺口；meta 只记录可追溯口径，不参与交易评分。价值面复合风险可保留多条解释标签，但同一负现金流根因只在基础规则中扣分一次。

个股、持仓和股票对抗统一按用户配置顺序重试当前模型并切换备用模型；一旦已经输出 token，为避免拼接不同模型内容，不再自动切换。

## 云端存储（Supabase）

| 表 | 用途 |
|----|------|
| `portfolios` | 投资组合元数据 |
| `portfolio_positions` | 持仓明细 |
| `trade_orders` | AI 交易建议（**建议单，不是成交流水**；状态只有 APPROVED / NO_TRADE / CANCELLED） |
| `user_settings` | 用户配置（API Key / Webhook / provider base_url / custom_providers JSON） |
| `recommendation_tracking` | 威科夫形态复盘 |
| `signal_pending` | 信号确认池 |
| `market_signal_daily` | 大盘信号 |
| `daily_nav` | 每日净值（记账户真实现金与持仓市值，不记 OMS「假设照单执行后」的模拟值）。16:05 快照另写 `day_pnl` / `day_pnl_pct` / `position_day_pnl`：当日盈亏相对昨收（`buy_dt` 是 T+1 最近买入日，加仓会刷新，不能当整仓今开）；昨收缺失才用今开成本兜底。账本合计不含现金变动；不是 vs 成本。缺基准时只写总额、不写半截盈亏。DDL：`scripts/print_daily_nav_ddl.py` |
| `shadow_account` / `shadow_positions` / `shadow_events` / `shadow_nav_daily` / `shadow_trade_plans` | 影子账本 paper：盘后定计划、次日开盘成交。只服务 `USER_SHADOW:*`，不写 `USER_LIVE` 实盘表。飞书卡持仓行的开仓净收益 = `shares * (last_mark − avg_cost)`，`avg_cost` 含买费；已平仓不进飞书卡持仓行。清仓那笔 sell 的 `payload.round_trip` 存该回合买卖成交价与持有区间高低（不复权日线、两端含），供 Web「已清仓」表与飞书卡末尾「已清仓」节读取 |
| `concept_heat_history` | 板块连续性与概念热度历史 |
| `signal_observations` | L4 信号观察样本 |
| `signal_outcomes` | 信号后续收益 / 回撤结果 |
| `signal_health_daily` | 按信号聚合的健康度快照 |
| `signal_registry` | 信号生命周期与启停状态 |
| `signal_policy_shadow_runs` | 动态策略 shadow run 差异记录 |
| `external_seed_observations` | 外部观察名单的 L1/L2/L4 通过情况、watch 状态与过期时间 |
| `strategy_reflections` | Actions 生成的策略反思快照，仅 shadow/review |
| `strategy_policy_candidates` | 待人工复盘的候选策略，不自动晋级生产 |

`llmdoc/` 与数据库记忆承担不同职责：前者保存经过代码审查的长期决策纪律和带有效期的案例注释，并在 Step4/持仓诊断中按股票代码选择性注入；后者保存用户对话中提取的偏好与决策。`llmdoc` 不存实时行情、持仓或用户私有设置，也没有权限覆盖确定性风控与 OMS。

数据隔离：Web JWT → RLS，CLI access_token → RLS，脚本 service_role_key → 绕过 RLS。

### 数据库访问面（RLS）

Supabase 默认把 `public` 表的全部权限授予 `anon` 与 `authenticated`，anon key 又随前端 bundle 公开，
所以 **RLS 是唯一的门**：表没开 RLS，持有 anon key 的任何人（不必登录）都能对它读、写、删。

- 建表 DDL 必须在同一份语句里 `enable row level security`；没有策略即仅 `service_role` 可访问。
  `tests/core/test_ddl_enables_rls.py` 扫描 `core/`、`integrations/`、`scripts/` 的建表语句并拦截漏写。
- 只由服务端任务写入的共享表（`factor_ic_daily`、`review_capture_daily`、`review_shadow_lane_daily`、
  `shadow_*`、`concept_heat_history`、`theme_radar_snapshot` 等）不建任何策略，任务走 admin 客户端。
- 浏览器与 Worker 用用户 JWT 读的表，策略只能落在下面三类之一：

| 访问类 | 谓词 | 表 |
| --- | --- | --- |
| 本人行 | `auth.uid()` 匹配 | `user_settings`、`portfolios` / `portfolio_positions`（写另加会员谓词，见 [PLANET_MEMBERSHIP.md](PLANET_MEMBERSHIP.md)）、`daily_nav`、`trade_orders`、`user_activity_events` |
| 星球会员 | `exists (...)`，且带到期日判断（`expires_on` 为空或不早于上海时区当天） | `strategy_attribution_reports`、`strategy_policy_candidates`、`strategy_reflections`、`external_seed_observations`、`recommendation_tracking`（A 股，含 `_hk` / `_us`）、`signal_pending` |
| 登录即读 | `to authenticated using (true)` | `market_signal_daily`、`signal_*` 五张表 |

「登录即读」不构成会员边界，会员能力的数据边界只认「星球会员」一类。A 股的 `recommendation_tracking`
与 `signal_pending` 是会员的形态跟踪与信号内容，策略用有效会员谓词（`expires_on` 为空或不早于上海时区当天）：

```sql
begin;

drop policy if exists recommendation_tracking_read_all_auth on public.recommendation_tracking;
create policy recommendation_tracking_select_member
  on public.recommendation_tracking
  for select
  to authenticated
  using (exists (
    select 1 from public.planet_members pm
    where pm.user_id = (select auth.uid())::text
      and (pm.expires_on is null or pm.expires_on >= (timezone('Asia/Shanghai', now()))::date)
  ));

drop policy if exists signal_pending_read on public.signal_pending;
create policy signal_pending_select_member
  on public.signal_pending
  for select
  to authenticated
  using (exists (
    select 1 from public.planet_members pm
    where pm.user_id = (select auth.uid())::text
      and (pm.expires_on is null or pm.expires_on >= (timezone('Asia/Shanghai', now()))::date)
  ));

commit;
```

收紧前把「按名字找股票」从这两张表上拆开：单股分析页的名称取自前端发布的公开股票名单；读盘室
`search_stock` 在原来两张表之外再查同一份公开 A 股名单（`stock_list_cache.json`），非会员照常能搜到。
读盘室的 `query_recommendations` / `screen_stocks` 对确认非会员的空结果回报「仅对有效星球会员开放」，
不再被说成暂无数据；读盘室额度对所有人一致，没有会员额度。

`strategy_attribution_reports`、`strategy_policy_candidates`、`strategy_reflections`、`external_seed_observations`、
`recommendation_tracking_hk`、`recommendation_tracking_us` 这 6 条旧策略只判断 `planet_members` 里有没有这个
用户，不看 `expires_on`：过期会员仍然读得到。对齐成与 A 股推荐/信号同样的有效会员谓词：

```sql
begin;

drop policy if exists "strategy attribution whitelist read" on public.strategy_attribution_reports;
create policy "strategy attribution whitelist read"
  on public.strategy_attribution_reports
  for select
  to authenticated
  using (exists (
    select 1 from public.planet_members pm
    where pm.user_id = (select auth.uid())::text
      and (pm.expires_on is null or pm.expires_on >= (timezone('Asia/Shanghai', now()))::date)
  ));

drop policy if exists strategy_policy_candidates_whitelist_select on public.strategy_policy_candidates;
create policy strategy_policy_candidates_whitelist_select
  on public.strategy_policy_candidates
  for select
  to authenticated
  using (exists (
    select 1 from public.planet_members pm
    where pm.user_id = (select auth.uid())::text
      and (pm.expires_on is null or pm.expires_on >= (timezone('Asia/Shanghai', now()))::date)
  ));

drop policy if exists strategy_reflections_whitelist_select on public.strategy_reflections;
create policy strategy_reflections_whitelist_select
  on public.strategy_reflections
  for select
  to authenticated
  using (exists (
    select 1 from public.planet_members pm
    where pm.user_id = (select auth.uid())::text
      and (pm.expires_on is null or pm.expires_on >= (timezone('Asia/Shanghai', now()))::date)
  ));

drop policy if exists external_seed_observations_whitelist_select on public.external_seed_observations;
create policy external_seed_observations_whitelist_select
  on public.external_seed_observations
  for select
  to authenticated
  using (exists (
    select 1 from public.planet_members pm
    where pm.user_id = (select auth.uid())::text
      and (pm.expires_on is null or pm.expires_on >= (timezone('Asia/Shanghai', now()))::date)
  ));

drop policy if exists recommendation_tracking_hk_select_whitelist on public.recommendation_tracking_hk;
create policy recommendation_tracking_hk_select_whitelist
  on public.recommendation_tracking_hk
  for select
  to authenticated
  using (exists (
    select 1 from public.planet_members pm
    where pm.user_id = (select auth.uid())::text
      and (pm.expires_on is null or pm.expires_on >= (timezone('Asia/Shanghai', now()))::date)
  ));

drop policy if exists recommendation_tracking_us_select_whitelist on public.recommendation_tracking_us;
create policy recommendation_tracking_us_select_whitelist
  on public.recommendation_tracking_us
  for select
  to authenticated
  using (exists (
    select 1 from public.planet_members pm
    where pm.user_id = (select auth.uid())::text
      and (pm.expires_on is null or pm.expires_on >= (timezone('Asia/Shanghai', now()))::date)
  ));

commit;
```

应用侧已经按带到期日的口径判断（Worker `isActivePlanetMember`、CLI/MCP `is_active_planet_member`、前端
`isPlanetMembershipActive`），这条迁移只是让数据库和应用对齐，不需要跟着改代码。

`signal_health_daily` / `signal_observations` / `signal_outcomes` / `signal_policy_shadow_runs` /
`signal_registry` 的读策略历史上带 `anon`，即不登录也能读。读取方只有服务端任务（admin 客户端）和已登录的
Worker 工具，用受控迁移收回（`strategy_attribution_report.py --no-write` 未登录时会回退到匿名读取，
迁移后读到空，先登录再试跑）：

```sql
begin;
alter policy signal_health_daily_read on public.signal_health_daily to authenticated;
alter policy signal_observations_read on public.signal_observations to authenticated;
alter policy signal_outcomes_read on public.signal_outcomes to authenticated;
alter policy signal_policy_shadow_runs_read on public.signal_policy_shadow_runs to authenticated;
alter policy signal_registry_read on public.signal_registry to authenticated;
commit;
```

审计（SQL Editor，只读）。一条语句返回 9 行 `ok`，全部为 `true` 才算通过；`detail` 列出违规的表或策略。
第 7 行的视图若是扩展自带的（如 PostGIS）可忽略：

```sql
with pol as (
  select * from pg_policies where schemaname = 'public'
),
no_rls as (
  select c.relname
  from pg_class c join pg_namespace s on s.oid = c.relnamespace
  where s.nspname = 'public' and c.relkind = 'r' and not c.relrowsecurity
),
weak_portfolio as (
  select tablename || '.' || policyname as name
  from pol
  where tablename in ('portfolios', 'portfolio_positions')
    and cmd in ('INSERT', 'UPDATE', 'DELETE', 'ALL')
    and (coalesce(qual, '') || coalesce(with_check, '')) !~ 'planet_members'
),
open_to_anon as (
  select tablename || '.' || policyname as name
  from pol
  where roles && array['anon', 'public']::name[]
    and (coalesce(qual, '') || coalesce(with_check, '')) !~ 'auth\.uid'
),
loose_settings as (
  select policyname as name
  from pol
  where tablename = 'user_settings'
    and (coalesce(qual, '') || coalesce(with_check, '')) !~ 'auth\.uid'
),
member_writes as (
  select 'policy ' || policyname as name
  from pol
  where tablename = 'planet_members' and cmd <> 'SELECT'
  union all
  select 'grant ' || grantee || ' ' || privilege_type
  from information_schema.role_table_grants
  where table_schema = 'public' and table_name = 'planet_members'
    and grantee in ('anon', 'authenticated')
    and privilege_type in ('INSERT', 'UPDATE', 'DELETE', 'TRUNCATE')
),
anon_definer_fns as (
  select p.proname as name
  from pg_proc p join pg_namespace s on s.oid = p.pronamespace
  where s.nspname = 'public' and p.prosecdef and has_function_privilege('anon', p.oid, 'execute')
),
open_member_tables as (
  select tablename || '.' || policyname as name
  from pol
  where tablename in ('recommendation_tracking', 'signal_pending')
    and cmd in ('SELECT', 'ALL')
    and 'service_role' <> all (roles)
    and coalesce(qual, '') !~ 'planet_members'
),
bypass_views as (
  select c.relname as name
  from pg_class c join pg_namespace s on s.oid = c.relnamespace
  where s.nspname = 'public' and c.relkind in ('v', 'm')
    and not coalesce(c.reloptions @> array['security_invoker=true'], false)
),
stale_member_tables as (
  select tablename || '.' || policyname as name
  from pol
  where tablename in (
    'strategy_attribution_reports', 'strategy_policy_candidates', 'strategy_reflections',
    'external_seed_observations', 'recommendation_tracking_hk', 'recommendation_tracking_us'
  )
    and cmd = 'SELECT'
    and 'service_role' <> all (roles)
    and coalesce(qual, '') !~ 'expires_on'
)
select item, ok, detail
from (
  select 1 as n, 'P0 public 里每张表都开了 RLS' as item,
         not exists (select 1 from no_rls) as ok,
         coalesce((select string_agg(name, ', ' order by name) from (select relname as name from no_rls) t), '') as detail
  union all
  select 2, 'P1 持仓写策略共 6 条，且都带 planet_members 条件',
         (select count(*) from pol where tablename in ('portfolios', 'portfolio_positions')
            and cmd in ('INSERT', 'UPDATE', 'DELETE')) = 6
         and not exists (select 1 from weak_portfolio),
         coalesce((select string_agg(name, ', ' order by name) from weak_portfolio), '')
  union all
  select 3, 'P2 没有不看身份的策略对 anon 开放（含 public 角色）',
         not exists (select 1 from open_to_anon),
         coalesce((select string_agg(name, ', ' order by name) from open_to_anon), '')
  union all
  select 4, 'user_settings 每条策略都绑定 auth.uid()',
         exists (select 1 from pol where tablename = 'user_settings') and not exists (select 1 from loose_settings),
         coalesce((select string_agg(name, ', ' order by name) from loose_settings), '')
  union all
  select 5, 'planet_members 客户端只能读（无写策略、无写授权）',
         not exists (select 1 from member_writes),
         coalesce((select string_agg(name, ', ' order by name) from member_writes), '')
  union all
  select 6, 'anon 不能执行 public 下的 security definer 函数',
         not exists (select 1 from anon_definer_fns),
         coalesce((select string_agg(name, ', ' order by name) from anon_definer_fns), '')
  union all
  select 7, 'public 下没有会绕过 RLS 的视图（扩展自带的可忽略）',
         not exists (select 1 from bypass_views),
         coalesce((select string_agg(name, ', ' order by name) from bypass_views), '')
  union all
  select 8, 'A 股推荐与信号表只对有效会员可读（recommendation_tracking / signal_pending）',
         (select count(*) from pol where tablename in ('recommendation_tracking', 'signal_pending')
            and cmd = 'SELECT' and 'service_role' <> all (roles)) >= 2
         and not exists (select 1 from open_member_tables),
         coalesce((select string_agg(name, ', ' order by name) from open_member_tables), '')
  union all
  select 9, '星球会员类表的读策略都看到期日（不止判断行是否存在）',
         not exists (select 1 from stale_member_tables),
         coalesce((select string_agg(name, ', ' order by name) from stale_member_tables), '')
) checks
order by n;
```

### 成交回填与执行审计

持仓账本 `portfolio_positions` 由人工维护：OMS 只产出建议单，任何代码路径都不会因为发过 EXIT
就自动减少股数。这意味着**成交必须回填，否则系统状态会停在成交前**——止损会对着早该卖掉的仓位
每天重发一次，`daily_nav` 也会长期偏离真实账户。`code` 支持 A 股 6 位、港股 `NNNNN.HK`、美股 `TICKER.US`（TickFlow 标准码）；CLI/Web 写入前会规范化大小写与港股补零。

- `core/trade_fill.py` 是纯计算：按成交增量摊薄成本价（含佣金）、扣双边费用、卖光时清仓、
  给出已实现盈亏。成本价按标的本币计；`free_cash` 按人民币计，港美回填必须乘
  `PORTFOLIO_*_CNY_RATE` / ECB 参考汇率后改现金，缺汇率则拒绝写入。
  `integrations.supabase_portfolio.record_fill` 负责落库，先读后写，需串行调用。
  已有持仓走 update（空 `buy_dt` 不覆盖原建仓日）；新仓走 insert，必须有合法 `YYYYMMDD` / `YYYY-MM-DD`，
  禁止插入无日期多头。买入建仓且持仓尚无止损时，从近 5 日同标的 APPROVED PROBE/ATTACK
  `trade_orders.stop_loss` 写入持仓（Step4 新开仓时尚无持仓行，只能把止损留在工单）；
  工单晚于成交日或止损不低于成交价时不写，否则下一轮 Step4 会强制 EXIT 新仓。
- 入口：CLI `wyckoff portfolio fill`、MCP/Agent 工具 `record_trade_fill`。
  `portfolio add` 只插入新仓且必须带合法建仓日，不要拿它记成交。
- 任一持仓新增、覆盖、删除、现金修改或完整成交回填成功后，写入边界都会重新读取整个组合，
  用 TickFlow 最新可用报价按市值计价，并把港股/美股按 ECB 最新参考汇率折算成人民币，随后同步更新
  `portfolios.total_equity` 与 `updated_at`。Python/CLI、Web `/api/portfolio` 整表保存和 Web Agent
  `execute_portfolio_update` 使用同一口径；批量修改与成交回填只在全部字段写完后刷新一次。
- 估值必须覆盖全部非零持仓；任一行情或汇率缺失时，持仓修改仍视为成功，但旧 `total_equity` 不会被
  成本价或部分市值覆盖，调用方会收到明确的估值警告。券商使用自定义结算汇率时，可设置
  `PORTFOLIO_HKD_CNY_RATE` / `PORTFOLIO_USD_CNY_RATE` 覆盖 ECB 参考值。
- 持仓写入后若现金写入失败，结果会显式标记 `position_committed`，Agent 不得因 JWT 文本重放整笔成交；
  操作者必须先核对并修正现金，再决定是否重新回填。当前两次写入不具备数据库事务性。
- Step4 先写本轮 `trade_orders`，再更新止损与真实净值。完整 LLM 流程全部成功后才作废同日旧工单；仅止损降级流程只追加保护工单，不作废旧建议。
  降级工单的 `model` 为 `degraded:*`，`run_id` 不绑持仓签名，幂等检查不把它当成完整 OMS，修好模型后的同日补跑仍可再决策。
  旧买入建议可能与新保护性 `EXIT` 同时留档，此处不做券商交易或跨轮建议自动裁决。
  止损按规范化码匹配后用库内原始码更新；读取失败、组合不存在、已匹配持仓更新零行均视为失败。
  成功读取后的空持仓/缺失新开仓持仓行可跳过，止损仍保存在工单中；`record_fill` 买入建仓（或持仓止损仍为空）时从近 5 日 APPROVED PROBE/ATTACK 工单写入 `portfolio_positions.stop_loss`，避免新仓永远无保护止损。后续持久化失败只按
  本次 `run_id` 作废新工单，并按写入前快照恢复已改动的持仓止损；回滚失败必须显式报错。Telegram 推送失败则保留新工单作为幂等事实源，
  禁止重跑 LLM/OMS，避免超时已送达时产生重复或冲突指令。当前跨表写入仍不具备数据库事务性。
- LLM 若对同一代码输出多条决策，解析阶段按 `EXIT > TRIM > HOLD > PROBE > ATTACK` 折叠为一条；
  OMS 引擎在通过卖单后同步扣减内存持仓股数，防止重复 EXIT/TRIM 超卖或虚增模拟现金。
- `core/execution_audit.py` 检测「仍在持仓、却连续多个运行日被建议离场」的标的，
  结果渲染在 Step4 工单顶部。连续性按 OMS 实际运行日计算，漏跑一天不会把告警清零。
- 检测结果经两道收窄后喂给订单引擎作为**买入闸门**（`STEP4_BLOCK_BUY_ON_STALE_EXIT`，默认开）：
  只有**现价已跌破持仓止损**的标的才进闸门集合——没落袋的止盈拖着只是少赚，跌破止损还拿着
  才是风控失效；命中后只拦 `ATTACK` 重仓，小额 `PROBE` 放行，它自带硬止损且额度受限，
  一刀切会让闸门在长期深套下变成永久停摆。EXIT/TRIM/HOLD 始终照常下发。
- 拖延天数按可卖日计算：一字跌停（全天最高价未离开跌停价）当日卖不掉，不计入天数，但也不打断
  连续段，否则中间夹一个跌停板就能把前面的拖延洗掉。仅收在跌停不算——盘中高于跌停价即存在卖出窗口。

星球会员身份以 `public.planet_members` 为唯一事实表：`user_id text` 为主键，`created_at timestamptz` 记录绑定时间，`expires_on date` 按 `Asia/Shanghai` 判断最后有效日，`NULL` 表示长期有效。会员身份与个人模型/行情配置相互独立，单股分析不会因会员身份绕过 TickFlow/Tushare Key 检查。客户端只有按 `auth.uid()` 读取自己记录的 RLS 权限，没有会员写权限。旧表采用一次性 breaking cutover，发布与回滚顺序见 [PLANET_MEMBERSHIP.md](PLANET_MEMBERSHIP.md)。

Web `/shadow` 只读 `USER_SHADOW:*` 纸面账，且与其它业务页一样走 AuthGuard：未登录只进 `/login`。
登录后 `GET /api/shadow-ledger` 用服务端角色查 `shadow_*`，按 `planet_members` 裁剪 payload。
非会员只返回橱窗字段（净值曲线、区间净收益、最大回撤、粗胜率、开仓只数、板块标签），不含代码/
名称/价格/数量/止损；有效会员才返回日净值、事件流水、仍开仓净收益（公式与飞书卡一致：
`shares*last_mark - shares*avg_cost`）和 `closedTrades`（只读 `payload.round_trip`，前后端不再各自配对）。
单位净值按基金份额法重建：资本流入按「当日入金前净值」发份额（API `buildUnitNavSeries` 与
`shadow_ledger_payload` RPC 同口径），避免同日充值覆盖已含浮盈的净值行后把收益稀释掉。预发 Pages 没有 service-role、生产 Worker 尚未挂路由时，
已登录前端回退调用 `shadow_ledger_payload` RPC（须登录；非会员橱窗，会员详账）。不写实盘表，也不读雷达库。

Web `/portfolio` 的数据库模式仅对星球会员开放。浏览器把 Supabase JWT 发送给 `/api/portfolio`，API
从已验证令牌取得 `user_id` 并固定映射到 `USER_LIVE:<user_id>`，请求体不能指定 `portfolio_id`。
Cloudflare Pages 通过 `web/functions/api/[[path]].ts` 将同域 `/api/portfolio` 反代到完整 Worker，前端同时校验
响应结构，避免 SPA fallback 的 HTML 或缺失字段被误当成持仓数据。
API 响应同时返回 `total_equity`、`valuation_updated_at`；刷新失败时另带 `valuation_warning`，前端不得
把旧值展示成刚刚成功刷新的实时净值。
历史持仓允许 `buy_dt` 使用 `YYYYMMDD` 或空字符串；API 输出统一归一化为 `YYYY-MM-DD` 或 `null`，
确保 Web 日期控件和诊断链路只消费一种日期格式。新多头 `add` 必须带合法 `buy_dt`（YYYYMMDD 或 YYYY-MM-DD），
未给或格式非法时报错，须询问用户，禁止默认今天；`update` 只更新已有持仓，空账本或目标不存在时不得新建，
改股数/成本时不得覆盖已有建仓日。`PUT /api/portfolio` 按规范化代码匹配已有行（港股 `700.HK` 对齐
`00700.HK`），就地 UPDATE（可顺带写成规范码）；禁止因字符串不等而 delete+insert，否则会丢掉 PUT 体
未携带的 `stop_loss`。云端 `insert_position` / `update_position` / chat `execute_portfolio_update` 同样按
规范化别名匹配：等价历史码视为已存在，禁止再插一行导致净值双计。
chat `delete` 与 `PUT /api/portfolio` 清仓删除都必须 `.select` 校验命中行：PostgREST 在 RLS
拒绝或行已不存在时经常返回 `[]` 而不报错；只看 `error` 会假成功，仓还在。
`portfolios` 与 `portfolio_positions` 已启用 RLS。SELECT 仍只要求
`split_part(portfolio_id, ':', 2) = auth.uid()::text`（本人可读）。
INSERT/UPDATE/DELETE 额外要求有效 `planet_members` 行（`expires_on` 为空或
`>= Asia/Shanghai` 当日），与 `/api/portfolio` 的星球会员门控一致，避免浏览器
anon key + JWT 直连 PostgREST 绕过 API。UPDATE 同时使用 `USING` 与 `WITH CHECK`。
DDL：`python scripts/print_portfolio_rls_membership_ddl.py`。
因此非会员不能把持仓写入云端；星球会员可在页面编辑现金和持仓，选择“保存到云端”或
“保存并诊断”；读盘室 Agent 的云端调仓工具同样要求有效星球会员（非会员不注册该工具，执行时再校验一次）。
普通用户只使用浏览器内临时录入，不写 Supabase。
写入边界：GitHub Actions / server job 必须设置 `WYCKOFF_WRITE_CONTEXT=server_job` 才能写共享信号、推荐、策略表。CLI 默认只能读取云端表；除持仓增删改和现金更新外，其它 CLI 结果只写本地 SQLite。

`scripts/db_maintenance.py` 每周运行一次，负责清理过期数据：形态复盘按表内最新 30 个入选日期保留，订单/信号/净值等短周期表保留 10-30 日区间，`external_seed_observations` 默认保留 180 日，避免数据库行数无限增长。

## CLI 命令

```bash
wyckoff                          # 启动 TUI 对话（默认）
wyckoff update                   # 升级到最新版（含 [browser] + Chromium）
wyckoff auth <email> <password>  # 登录
wyckoff auth logout              # 登出
wyckoff auth status              # 查看登录状态
wyckoff model list               # 列出模型配置
wyckoff model add                # 交互式添加模型
wyckoff model set <id> ...       # 非交互式设置模型
wyckoff model rm <id>            # 删除模型
wyckoff model default <id>       # 设置默认模型
wyckoff model refresh            # 刷新 OpenRouter 模型目录（真实上下文窗口）
wyckoff config                   # 查看数据源配置
wyckoff config tushare <token>   # 配置 Tushare
wyckoff config tickflow <key>    # 配置 TickFlow
wyckoff portfolio list           # 查看持仓（别名 pf）
wyckoff portfolio add <code>     # 添加持仓
wyckoff portfolio rm <code>      # 删除持仓
wyckoff portfolio cash [--amount]# 查看/设置可用资金
wyckoff portfolio fill <code>    # 回填真实成交（--side/--shares/--price）
wyckoff signal [status]          # 查看信号池
wyckoff recommend                # 查看复盘记录（别名 rec）
wyckoff dashboard [--port N]     # 启动可视化面板（别名 dash）
wyckoff sync [status]            # 手动同步 / 查看同步状态
wyckoff cleanup [--days N]       # 清理过期本地数据（默认 30 天）
wyckoff-mcp                      # 启动 MCP Server（供 Claude Code 等调用）
```

## 安装方式

| 方式 | 命令 |
|------|------|
| 一键安装 | `curl -fsSL https://raw.githubusercontent.com/.../install.sh \| bash` |
| Homebrew | `brew tap YoungCan-Wang/wyckoff && brew install wyckoff` |
| pip | `uv pip install youngcan-wyckoff-analysis` |

`install.sh`：检测 Python 3.11.5+ → 安装 uv → 创建 `~/.wyckoff/venv` → 安装 PyPI 包 → 符号链接到 `~/.local/bin/wyckoff`。

## 目录结构

```
mcp_server.py    MCP Server 入口（FastMCP，18 个工具）
agents/          CLI / MCP 复用的业务工具函数
cli/             CLI 入口、TUI、AgentRuntime、Provider、Dashboard、Memory
  providers/     LLM Provider 实现（Gemini / Claude / OpenAI / Fallback）
core/            漏斗引擎、诊断、策略、信号确认、常量
integrations/    数据源集成、Supabase 模块、SQLite 本地层、同步引擎
scripts/         定时任务脚本（GitHub Actions 调用）
tools/           搜索、新闻否决等辅助工具
utils/           通知推送（飞书/企微/钉钉/Telegram）、格式化
tests/           测试用例
data/            本地缓存（交易日历、股票列表、行业映射、跨市场 universe）
Formula/         Homebrew formula
web/             React Web App（CF Pages 部署）
  apps/web/      前端 SPA（React + Vite + Tailwind）
    src/routes/  页面组件（chat / analysis / portfolio / ...）
    src/lib/     supabase 客户端、行情/LLM 辅助工具
    src/features/reading-room/  useChat、消息队列、工具渲染、对话历史
    src/stores/  Zustand 状态管理（auth）
  apps/api/      Hono Worker API（/api/chat、/api/agent-runs、/api/portfolio、/api/shadow-ledger、/api/settings）
  packages/shared/  Web/Worker 共享工具、schema 与 SSE 归一化
  functions/     CF Pages Functions（边缘代理）
    api/[[path]].ts 同源 /api/{chat,settings,portfolio,shadow-ledger,agent-runs,remote} 反代到 Worker
    api/llm-proxy/  LLM / 行情 API 兼容代理
```
