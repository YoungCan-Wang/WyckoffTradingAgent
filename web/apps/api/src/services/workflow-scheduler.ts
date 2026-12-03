import type { Env } from '../app'
import { sanitizeLogText } from './request-observability'

const DEFAULT_REPO = 'YoungCan-Wang/WyckoffTradingAgent'
const DEFAULT_REF = 'main'
const GITHUB_API_BASE = 'https://api.github.com'

export type ScheduledWorkflowDispatch = {
  workflow: string
  inputs?: Record<string, string>
}

export type WorkflowDispatchOutcome = {
  workflow: string
  status: number
  ok: boolean
}

export type ScheduledEventLike = {
  cron: string
  scheduledTime: number
  noRetry?: () => void
}

function logScheduler(level: 'warn' | 'error', event: string, detail: Record<string, unknown>): void {
  const payload = JSON.stringify({ event, timestamp: new Date().toISOString(), ...detail })
  if (level === 'error') {
    console.error(payload)
  } else {
    console.warn(payload)
  }
}

export function resolveScheduledWorkflows(scheduledTimeMs: number): ScheduledWorkflowDispatch[] {
  const dt = new Date(scheduledTimeMs)
  const utcDay = dt.getUTCDay()
  const isMonToFri = utcDay >= 1 && utcDay <= 5
  const isSunToThu = utcDay >= 0 && utcDay <= 4
  const slot = `${dt.getUTCHours()}:${String(dt.getUTCMinutes()).padStart(2, '0')}`

  if (slot === '0:20' && isMonToFri) {
    return [{ workflow: 'premarket_risk.yml', inputs: { backstop: 'true' } }]
  }
  if (slot === '8:10' && isMonToFri) return [{ workflow: 'sector_continuity.yml' }]
  if (slot === '8:35' && isMonToFri) return [{ workflow: 'wyckoff_funnel_hk.yml' }]
  if (slot === '9:17' && isSunToThu) {
    return [{ workflow: 'wyckoff_funnel.yml', inputs: { backstop: 'true' } }]
  }
  if (slot === '15:00' && isMonToFri) return [{ workflow: 'recommendation_tracking_reprice.yml' }]
  if (slot === '15:30' && isMonToFri) {
    return [{
      workflow: 'signal_feedback.yml',
      inputs: { run_weekly_reflection: utcDay === 5 ? 'true' : 'false' },
    }]
  }
  if (slot === '21:35' && isMonToFri) return [{ workflow: 'wyckoff_funnel_us.yml' }]
  return []
}

async function dispatchGithubWorkflow(
  repo: string,
  ref: string,
  token: string,
  spec: ScheduledWorkflowDispatch,
  fetchImpl: typeof fetch,
): Promise<{ status: number; ok: boolean; permanentFailure: boolean; detail?: string }> {
  const url = `${GITHUB_API_BASE}/repos/${repo}/actions/workflows/${encodeURIComponent(spec.workflow)}/dispatches`
  const body = JSON.stringify(spec.inputs ? { ref, inputs: spec.inputs } : { ref })
  const response = await fetchImpl(url, {
    method: 'POST',
    headers: {
      Accept: 'application/vnd.github+json',
      Authorization: `Bearer ${token}`,
      'Content-Type': 'application/json',
      'User-Agent': 'wyckoff-api-workflow-scheduler',
      'X-GitHub-Api-Version': '2022-11-28',
    },
    body,
  })
  if (response.ok) return { status: response.status, ok: true, permanentFailure: false }
  const detail = sanitizeLogText(await response.text().catch(() => ''))
  const permanentFailure = response.status === 401 || response.status === 403 || response.status === 404 || response.status === 422
  return { status: response.status, ok: false, permanentFailure, detail }
}

export async function handleScheduledWorkflows(
  controller: ScheduledEventLike,
  env: Env,
  fetchImpl: typeof fetch = fetch,
): Promise<WorkflowDispatchOutcome[]> {
  if (env.GH_WORKFLOW_SCHEDULER_DISABLED === 'true') {
    logScheduler('warn', 'workflow_scheduler.disabled', { cron: controller.cron })
    return []
  }
  const specs = resolveScheduledWorkflows(controller.scheduledTime)
  if (specs.length === 0) return []

  const token = (env.GH_ACTIONS_DISPATCH_TOKEN || '').trim()
  if (!token) {
    controller.noRetry?.()
    logScheduler('warn', 'workflow_scheduler.missing_token', {
      cron: controller.cron,
      workflows: specs.map((item) => item.workflow),
    })
    return []
  }

  const repo = (env.GH_ACTIONS_REPO || DEFAULT_REPO).trim() || DEFAULT_REPO
  const ref = (env.GH_ACTIONS_REF || DEFAULT_REF).trim() || DEFAULT_REF
  const outcomes: WorkflowDispatchOutcome[] = []
  const errors: string[] = []
  let allPermanent = true

  for (const spec of specs) {
    const res = await dispatchGithubWorkflow(repo, ref, token, spec, fetchImpl)
    outcomes.push({ workflow: spec.workflow, status: res.status, ok: res.ok })
    if (res.ok) {
      logScheduler('warn', 'workflow_scheduler.dispatched', {
        cron: controller.cron,
        workflow: spec.workflow,
        ref,
        status: res.status,
      })
      continue
    }
    if (!res.permanentFailure) allPermanent = false
    errors.push(`${spec.workflow}:${res.status}`)
    logScheduler('error', 'workflow_scheduler.dispatch_failed', {
      cron: controller.cron,
      workflow: spec.workflow,
      ref,
      status: res.status,
      detail: res.detail,
    })
  }

  if (errors.length > 0) {
    if (allPermanent) controller.noRetry?.()
    throw new Error(`GitHub workflow dispatch failed: ${errors.join(', ')}`)
  }
  return outcomes
}
