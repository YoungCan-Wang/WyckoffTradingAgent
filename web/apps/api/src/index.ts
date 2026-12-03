import { agentLaneRoutes } from './routes/agent-lane'
import { agentRunRoutes } from './routes/agent-runs'
import { createApiApp } from './app'
import { portfolioRoutes } from './routes/portfolio'
import { remoteRoutes } from './routes/remote'
import { settingsRoutes } from './routes/settings'
import { shadowLedgerRoutes } from './routes/shadow-ledger'
import { workerChatRoutes } from './routes/worker-chat'
import { handleAgentRunQueue } from './services/agent-run-queue'
import { handleScheduledWorkflows } from './services/workflow-scheduler'
import type { AgentRunMessage } from './services/agent-run'
import type { Env } from './app'
import { missingWorkerRuntimeSecrets } from './services/runtime-readiness'

export type { Env } from './app'
export { AgentRunNotifier } from './durable/agent-run-notifier'
export { RemoteRelay } from './durable/remote-relay'

export const app = createApiApp(missingWorkerRuntimeSecrets)
app.route('/api/chat', workerChatRoutes)
app.route('/api/agent', agentLaneRoutes)
app.route('/api/agent-runs', agentRunRoutes)
app.route('/api/portfolio', portfolioRoutes)
app.route('/api/settings', settingsRoutes)
app.route('/api/shadow-ledger', shadowLedgerRoutes)
app.route('/api/remote', remoteRoutes)

export default {
  fetch: app.fetch,
  queue: (batch, env) => handleAgentRunQueue(batch, env),
  scheduled: async (controller, env) => {
    await handleScheduledWorkflows(controller, env)
  },
} satisfies ExportedHandler<Env, AgentRunMessage>
