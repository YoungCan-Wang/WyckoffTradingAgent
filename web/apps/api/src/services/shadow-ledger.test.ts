import { describe, expect, it } from 'vitest'
import {
  SHADOW_ACCOUNT_ID,
  SHADOW_SHOWCASE_FORBIDDEN_KEYS,
  assertShadowAccount,
  buildShadowLedgerPayload,
  closedTradesFromEvents,
  crudeWinRate,
  maxDrawdownPct,
  openPositionNetPnl,
  sectorTagFromName,
  shadowTable,
  showcaseLeaksSensitiveFields,
  type ShadowSnapshot,
} from './shadow-ledger'

const snapshot: ShadowSnapshot = {
  account: {
    account_id: SHADOW_ACCOUNT_ID,
    initial_capital: 100000,
    equity: 104000,
    as_of: '2026-09-18',
  },
  navDaily: [
    { as_of: '2026-09-16', cash: 80000, market_value: 20000, equity: 100000, pnl_day: 0, pnl_total: 0 },
    { as_of: '2026-09-17', cash: 60000, market_value: 46000, equity: 106000, pnl_day: 6000, pnl_total: 6000 },
    { as_of: '2026-09-18', cash: 60000, market_value: 44000, equity: 104000, pnl_day: -2000, pnl_total: 4000 },
  ],
  positions: [
    { code: '600373', name: '中文传媒', shares: 1000, avg_cost: 10, last_mark: 11 },
    { code: '000792', name: '盐湖股份', shares: 0, avg_cost: 20, last_mark: 21 },
    { code: '002250', name: '联化科技化工', shares: 500, avg_cost: 8, last_mark: 7.2 },
  ],
  events: [
    {
      as_of: '2026-09-17',
      code: '600373',
      name: '中文传媒',
      event_type: 'buy',
      price: 10,
      qty: 1000,
      reason: '漏斗买许可',
      payload: { status: 'filled' },
    },
    {
      as_of: '2026-09-18',
      code: '002250',
      name: '联化科技化工',
      event_type: 'sell',
      price: 9,
      qty: 400,
      reason: '止损',
      payload: { status: 'filled' },
    },
  ],
}

describe('shadow ledger assembly', () => {
  it('keeps showcase payload free of code, name, price, qty and stop fields', () => {
    const payload = buildShadowLedgerPayload(snapshot, 'showcase')
    expect(payload.tier).toBe('showcase')
    expect(payload.ledger).toBeUndefined()
    expect(payload.disclaimer).toContain('纸面账')
    expect(payload.showcase.openPositionCount).toBe(2)
    expect(payload.showcase.sectorTags).toEqual(['传媒', '化工'])
    expect(payload.showcase.periodPnlAmount).toBe(4000)
    expect(payload.showcase.periodPnlPct).toBe(4)
    expect(showcaseLeaksSensitiveFields(payload)).toEqual([])
    for (const key of SHADOW_SHOWCASE_FORBIDDEN_KEYS) {
      expect(JSON.stringify(payload.showcase)).not.toContain(`"${key}"`)
    }
  })

  it('gives members daily nav, filtered events and Feishu-consistent open PnL', () => {
    const payload = buildShadowLedgerPayload(snapshot, 'full', '2026-09-18')
    expect(payload.tier).toBe('full')
    expect(payload.ledger?.navDaily).toHaveLength(3)
    expect(payload.ledger?.events).toEqual([
      expect.objectContaining({
        asOf: '2026-09-18',
        code: '002250',
        name: '联化科技化工',
        eventType: 'sell',
        price: 9,
        qty: 400,
        reason: '止损',
      }),
    ])
    expect(payload.ledger?.positions).toEqual([
      {
        code: '002250',
        name: '联化科技化工',
        shares: 500,
        avgCost: 8,
        lastMark: 7.2,
        netPnlAmount: 500 * 7.2 - 500 * 8,
        netPnlPct: ((500 * 7.2 - 500 * 8) / (500 * 8)) * 100,
      },
      {
        code: '600373',
        name: '中文传媒',
        shares: 1000,
        avgCost: 10,
        lastMark: 11,
        netPnlAmount: 1000,
        netPnlPct: 10,
      },
    ])
  })

  it('lists closed round trips from sell payloads, newest first, members only', () => {
    const roundTrip = (code: string, sellDate: string, extra: Record<string, unknown> = {}) => ({
      code, name: code, qty: 1000, buy_date: '2026-09-01', buy_price: 10.5, sell_date: sellDate, sell_price: 9.8,
      interval_low: 9.1, interval_low_date: sellDate, interval_high: 11.2, interval_high_date: '2026-09-03', ...extra,
    })
    const events = [
      ...snapshot.events,
      { as_of: '2026-09-11', code: '000001', event_type: 'sell', price: 9.8, qty: 1000, payload: { status: 'filled', round_trip: roundTrip('000001', '2026-09-11') } },
      { as_of: '2026-09-16', code: '000002', event_type: 'sell', price: 9.8, qty: 1000, payload: { status: 'filled', round_trip: roundTrip('000002', '2026-09-16', { interval_low: null, interval_low_date: null, interval_high: null, interval_high_date: null }) } },
      { as_of: '2026-09-17', code: '000003', event_type: 'buy', price: 9.8, qty: 1000, payload: { status: 'filled', round_trip: roundTrip('000003', '2026-09-17') } },
    ]
    const trades = closedTradesFromEvents(events)
    expect(trades.map((row) => row.code)).toEqual(['000002', '000001'])
    expect(trades[1]).toEqual({
      code: '000001', name: '000001', qty: 1000, buyDate: '2026-09-01', buyPrice: 10.5, sellDate: '2026-09-11', sellPrice: 9.8,
      intervalLow: 9.1, intervalLowDate: '2026-09-11', intervalHigh: 11.2, intervalHighDate: '2026-09-03',
    })
    expect(trades[0]).toMatchObject({ intervalLow: null, intervalHigh: null, intervalHighDate: null })
    expect(buildShadowLedgerPayload({ ...snapshot, events }, 'full').ledger?.closedTrades).toHaveLength(2)
    expect(buildShadowLedgerPayload({ ...snapshot, events }, 'full', '2026-09-18').ledger?.closedTrades).toHaveLength(2)
    expect(buildShadowLedgerPayload({ ...snapshot, events }, 'showcase').ledger).toBeUndefined()
  })

  it('rejects live accounts and live tables', () => {
    expect(() => assertShadowAccount('USER_LIVE:abc')).toThrow(/USER_SHADOW/)
    expect(() => shadowTable({ from: () => { throw new Error('should not query') } }, 'portfolios')).toThrow(/禁止访问/)
    expect(() => shadowTable({ from: () => { throw new Error('should not query') } }, 'daily_nav')).toThrow(/禁止访问/)
  })
})

describe('shadow ledger metrics', () => {
  it('maps sector keywords and falls back to 其他', () => {
    expect(sectorTagFromName('湖北宜化')).toBe('其他')
    expect(sectorTagFromName('扬农化工')).toBe('化工')
    expect(sectorTagFromName('云天化化肥')).toBe('化肥')
    expect(sectorTagFromName('分众传媒')).toBe('传媒')
  })

  it('uses the Feishu open-position formula shares*last_mark - shares*avg_cost', () => {
    expect(openPositionNetPnl(100, 10, 11)).toEqual({ amount: 100, pct: 10 })
    expect(openPositionNetPnl(100, 0, 11)).toEqual({ amount: 1100, pct: null })
  })

  it('computes max drawdown from the equity peak', () => {
    expect(maxDrawdownPct([100, 110, 99])).toBeCloseTo((110 - 99) / 110 * 100)
  })

  it('keeps unit NAV curve and drawdown continuous across a +400,000 cash top-up', () => {
    const toppedUp: ShadowSnapshot = {
      account: {
        account_id: SHADOW_ACCOUNT_ID,
        initial_capital: 500000,
        equity: 494003.9,
        as_of: '2026-12-05',
      },
      navDaily: [
        { as_of: '2026-12-03', cash: 84317.55, market_value: 0, equity: 84317.55, pnl_day: -15682.45, pnl_total: -15682.45 },
        { as_of: '2026-12-04', cash: 484317.55, market_value: 0, equity: 484317.55, pnl_day: 0, pnl_total: -15682.45 },
        { as_of: '2026-12-05', cash: 360000, market_value: 134003.9, equity: 494003.9, pnl_day: 9686.35, pnl_total: -5996.1 },
      ],
      positions: [],
      events: [
        { as_of: '2026-12-04', code: 'CASH', name: '现金充值', event_type: 'deposit', price: 400000, qty: 1 },
      ],
    }
    const payload = buildShadowLedgerPayload(toppedUp, 'showcase')
    expect(payload.showcase.navCurve[0]?.nav).toBeCloseTo(0.8431755, 6)
    expect(payload.showcase.navCurve[1]?.nav).toBeCloseTo(0.8431755, 6)
    expect(payload.showcase.navCurve[2]?.nav).toBeCloseTo(0.8431755 * 1.02, 5)
    expect(payload.showcase.periodPnlAmount).toBeCloseTo(-5996.1, 2)
    expect(payload.showcase.periodPnlPct).toBeCloseTo((0.8431755 * 1.02 - 1) * 100, 3)
    expect(payload.showcase.maxDrawdownPct).toBeCloseTo(0, 5)
  })

  it('does not dilute unit NAV when a same-day top-up overwrites a marked NAV row', () => {
    const beforeTopup: ShadowSnapshot = {
      account: {
        account_id: SHADOW_ACCOUNT_ID,
        initial_capital: 100000,
        equity: 110000,
        as_of: '2026-12-02',
      },
      navDaily: [
        { as_of: '2026-12-01', cash: 100000, market_value: 0, equity: 100000, pnl_day: 0, pnl_total: 0 },
        { as_of: '2026-12-02', cash: 40000, market_value: 70000, equity: 110000, pnl_day: 10000, pnl_total: 10000 },
      ],
      positions: [],
      events: [],
    }
    const afterTopup: ShadowSnapshot = {
      ...beforeTopup,
      account: { ...beforeTopup.account, initial_capital: 200000, equity: 210000 },
      navDaily: [
        beforeTopup.navDaily[0],
        {
          as_of: '2026-12-02',
          cash: 140000,
          market_value: 70000,
          equity: 210000,
          pnl_day: 10000,
          pnl_total: 10000,
        },
      ],
      events: [{ as_of: '2026-12-02', code: 'CASH', name: '现金充值', event_type: 'deposit', price: 100000, qty: 1 }],
    }
    const before = buildShadowLedgerPayload(beforeTopup, 'showcase')
    const after = buildShadowLedgerPayload(afterTopup, 'showcase')
    expect(before.showcase.navCurve[1]?.nav).toBeCloseTo(1.1, 6)
    expect(after.showcase.navCurve[1]?.nav).toBeCloseTo(1.1, 6)
    expect(after.showcase.periodPnlPct).toBeCloseTo(10, 3)
  })

  it('omits crude win rate when there is no closed sell', () => {
    expect(crudeWinRate(snapshot.events)).toEqual({ pct: null, note: '平仓样本不足，未计算粗胜率' })
    const withRoundTrip = [
      { as_of: '2026-09-16', code: '000001', event_type: 'buy', price: 10, qty: 100, payload: { status: 'filled' } },
      { as_of: '2026-09-17', code: '000001', event_type: 'sell', price: 11, qty: 100, payload: { status: 'filled' } },
      { as_of: '2026-09-18', code: '000002', event_type: 'buy', price: 8, qty: 100, payload: { status: 'filled' } },
      { as_of: '2026-09-19', code: '000002', event_type: 'sell', price: 7, qty: 100, payload: { status: 'filled' } },
    ]
    expect(crudeWinRate(withRoundTrip).pct).toBe(50)
    expect(crudeWinRate(withRoundTrip).note).toBeNull()
  })
})
