import { Hono } from 'hono'
import { bodyLimit } from 'hono/body-limit'
import { cors } from 'hono/cors'
import { requestId } from 'hono/request-id'
import { secureHeaders } from 'hono/secure-headers'
import type { AgentRunMessage } from './services/agent-run'
import { logUnhandledWorkerError } from './services/request-observability'

export type Env = {
  SUPABASE_URL?: string
  SUPABASE_ANON_KEY?: string
  SUPABASE_SERVICE_ROLE_KEY?: string
  VITE_SUPABASE_URL?: string
  VITE_SUPABASE_ANON_KEY?: string
  TICKFLOW_API_BASE?: string
  PORTFOLIO_HKD_CNY_RATE?: string
  PORTFOLIO_USD_CNY_RATE?: string
  CHAT_DAILY_LIMIT_PER_USER?: string
  CHAT_MIN_INTERVAL_MS?: string
  CHAT_TOOL_APPROVAL_SECRET?: string
  UPSTASH_REDIS_REST_URL?: string
  UPSTASH_REDIS_REST_TOKEN?: string
  AGENT_SANDBOX_ENABLED?: string
  AGENT_SANDBOX_TIMEOUT_MS?: string
  AGENT_RUN_TTL_SECONDS?: string
  AGENT_RUN_DAILY_LIMIT_PER_USER?: string
  AGENT_RUN_DAILY_CPU_LIMIT_MS?: string
  AGENT_RUN_MIN_INTERVAL_MS?: string
  AGENT_RUN_QUEUE?: Queue<AgentRunMessage>
  AGENT_RUN_NOTIFIER?: DurableObjectNamespace
  REMOTE_RELAY?: DurableObjectNamespace
  SANDBOX_BRIDGE_URL?: string
  SANDBOX_BRIDGE_SECRET?: string
  AGENT_SERVICE_URL?: string
  AGENT_SERVICE_TOKEN?: string
  AGENT_LANE_USERS?: string
  AGENT_TOOLS_USERS?: string
  LLM_USAGE_ANALYTICS?: AnalyticsEngineDataset
  AGENT_LANE_DAILY_LIMIT_PER_USER?: string
  AGENT_LANE_MIN_INTERVAL_MS?: string
  GH_ACTIONS_DISPATCH_TOKEN?: string
  GH_ACTIONS_REPO?: string
  GH_ACTIONS_REF?: string
  GH_WORKFLOW_SCHEDULER_DISABLED?: string
}

export type RuntimeReadinessCheck = (env: Env) => string[]

const LOCAL_DEV_ORIGINS = [
  'http://localhost:5173',
  'http://localhost:5174',
  'http://localhost:5175',
  'http://127.0.0.1:5173',
  'http://127.0.0.1:5174',
  'http://127.0.0.1:5175',
]
const STATIC_PAGES_ORIGINS = new Set([
  'https://wyckoff-analysis.pages.dev',
  'https://wyckoff.pages.dev',
])

export function isAllowedCorsOrigin(origin: string): boolean {
  if (LOCAL_DEV_ORIGINS.includes(origin) || STATIC_PAGES_ORIGINS.has(origin)) return true
  try {
    return new URL(origin).hostname.endsWith('.pages.dev')
  } catch {
    return false
  }
}

export function createApiApp(readinessCheck: RuntimeReadinessCheck = () => []) {
  const app = new Hono<{ Bindings: Env }>()

  app.use('*', requestId({ limitLength: 128 }))
  app.use('*', secureHeaders())
  app.use('*', cors({
    origin: (origin) => (origin && isAllowedCorsOrigin(origin) ? origin : null),
    credentials: true,
  }))
  app.use('/api/*', bodyLimit({
    maxSize: 256 * 1024,
    onError: (c) => c.json({ error: 'Request body is too large', requestId: c.get('requestId') }, 413),
  }))

  app.onError((error, c) => {
    logUnhandledWorkerError(error, c)
    return c.json({ error: 'Internal Server Error', requestId: c.get('requestId') }, 500)
  })
  app.notFound((c) => c.json({ error: 'Not Found', requestId: c.get('requestId') }, 404))
  app.get('/api/health', (c) => {
    const missing = readinessCheck(c.env)
    return missing.length === 0
      ? c.json({ status: 'ok' })
      : c.json({ status: 'unhealthy', missing }, 503)
  })
  return app
}
