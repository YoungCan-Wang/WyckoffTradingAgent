import { describe, expect, it, vi } from 'vitest'
import { handleScheduledWorkflows, resolveScheduledWorkflows } from './workflow-scheduler'

describe('resolveScheduledWorkflows', () => {
  it('maps weekday and Sunday-Thursday UTC slots accurately', () => {
    // 2026-12-06 is Sunday, 2026-12-07 is Monday, 2026-12-10 is Thursday, 2026-12-11 is Friday
    expect(resolveScheduledWorkflows(Date.parse('2026-12-07T00:20:00Z'))).toEqual([
      { workflow: 'premarket_risk.yml', inputs: { backstop: 'true' } },
    ])
    expect(resolveScheduledWorkflows(Date.parse('2026-12-06T00:20:00Z'))).toEqual([])

    expect(resolveScheduledWorkflows(Date.parse('2026-12-07T08:10:00Z'))).toEqual([
      { workflow: 'sector_continuity.yml' },
    ])
    expect(resolveScheduledWorkflows(Date.parse('2026-12-07T08:35:00Z'))).toEqual([
      { workflow: 'wyckoff_funnel_hk.yml' },
    ])

    // A-share funnel runs Sunday..Thursday 09:17 UTC (17:17 BJT), never Friday/Saturday
    expect(resolveScheduledWorkflows(Date.parse('2026-12-06T09:17:00Z'))).toEqual([
      { workflow: 'wyckoff_funnel.yml', inputs: { backstop: 'true' } },
    ])
    expect(resolveScheduledWorkflows(Date.parse('2026-12-10T09:17:00Z'))).toEqual([
      { workflow: 'wyckoff_funnel.yml', inputs: { backstop: 'true' } },
    ])
    expect(resolveScheduledWorkflows(Date.parse('2026-12-11T09:17:00Z'))).toEqual([])

    expect(resolveScheduledWorkflows(Date.parse('2026-12-10T15:00:00Z'))).toEqual([
      { workflow: 'recommendation_tracking_reprice.yml' },
    ])
    expect(resolveScheduledWorkflows(Date.parse('2026-12-10T15:30:00Z'))).toEqual([
      { workflow: 'signal_feedback.yml', inputs: { run_weekly_reflection: 'false' } },
    ])
    expect(resolveScheduledWorkflows(Date.parse('2026-12-11T15:30:00Z'))).toEqual([
      { workflow: 'signal_feedback.yml', inputs: { run_weekly_reflection: 'true' } },
    ])

    expect(resolveScheduledWorkflows(Date.parse('2026-12-11T21:35:00Z'))).toEqual([
      { workflow: 'wyckoff_funnel_us.yml' },
    ])
  })
})

describe('handleScheduledWorkflows', () => {
  it('posts workflow_dispatch to GitHub Actions with ref and inputs', async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(new Response(null, { status: 204 }))
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined)

    const outcomes = await handleScheduledWorkflows(
      { cron: '17 9 * * SUN-THU', scheduledTime: Date.parse('2026-12-06T09:17:04Z') },
      { GH_ACTIONS_DISPATCH_TOKEN: 'ghp_test_token', GH_ACTIONS_REPO: 'owner/repo', GH_ACTIONS_REF: 'main' },
      fetchMock,
    )

    expect(outcomes).toEqual([{ workflow: 'wyckoff_funnel.yml', status: 204, ok: true }])
    expect(fetchMock).toHaveBeenCalledTimes(1)
    const [url, init] = fetchMock.mock.calls[0]!
    expect(url).toBe('https://api.github.com/repos/owner/repo/actions/workflows/wyckoff_funnel.yml/dispatches')
    expect(init?.method).toBe('POST')
    expect(JSON.parse(String(init?.body))).toEqual({ ref: 'main', inputs: { backstop: 'true' } })
    warn.mockRestore()
  })

  it('skips cleanly and calls noRetry when GH_ACTIONS_DISPATCH_TOKEN is absent', async () => {
    const fetchMock = vi.fn<typeof fetch>()
    const noRetry = vi.fn()
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined)

    const outcomes = await handleScheduledWorkflows(
      { cron: '17 9 * * SUN-THU', scheduledTime: Date.parse('2026-12-07T09:17:00Z'), noRetry },
      {},
      fetchMock,
    )

    expect(outcomes).toEqual([])
    expect(noRetry).toHaveBeenCalledTimes(1)
    expect(fetchMock).not.toHaveBeenCalled()
    warn.mockRestore()
  })

  it('marks 403 permanent failures as noRetry and throws', async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(new Response('forbidden', { status: 403 }))
    const noRetry = vi.fn()
    const error = vi.spyOn(console, 'error').mockImplementation(() => undefined)

    await expect(
      handleScheduledWorkflows(
        { cron: '35 21 * * MON-FRI', scheduledTime: Date.parse('2026-12-07T21:35:00Z'), noRetry },
        { GH_ACTIONS_DISPATCH_TOKEN: 'bad_token' },
        fetchMock,
      ),
    ).rejects.toThrow('GitHub workflow dispatch failed: wyckoff_funnel_us.yml:403')

    expect(noRetry).toHaveBeenCalledTimes(1)
    error.mockRestore()
  })
})
