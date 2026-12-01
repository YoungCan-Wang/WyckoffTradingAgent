import { describe, expect, it } from 'vitest'
import {
  buildKlineDigest,
  buildStockAnalysisContextPack,
  computeVolumeProfileOverlay,
  formatAnalysisContextPack,
  summarizeVolumeProfile,
  type KlineRow,
} from '@wyckoff/shared'

function makeBars(closes: number[], volumes: number[], spread = 0.15): KlineRow[] {
  return closes.map((close, idx) => {
    const day = String((idx % 28) + 1).padStart(2, '0')
    const month = String(Math.floor(idx / 28) + 1).padStart(2, '0')
    return {
      date: `2026-${month}-${day}`,
      open: close,
      high: close + spread,
      low: Math.max(0.01, close - spread),
      close,
      volume: volumes[idx] ?? 1000,
    }
  })
}

describe('volume profile & anchored VWAP', () => {
  it('returns null when history is shorter than 20 bars or price range is flat', () => {
    expect(summarizeVolumeProfile(makeBars(Array(15).fill(10), Array(15).fill(1000)))).toBeNull()
    expect(summarizeVolumeProfile(makeBars(Array(30).fill(10), Array(30).fill(1000), 0))).toBeNull()
    expect(computeVolumeProfileOverlay(makeBars(Array(15).fill(10), Array(15).fill(1000)))).toBeNull()
  })

  it('separates overhead trapped supply from bottom accumulation at identical current price', () => {
    const closes = [...Array(30).fill(10), ...Array(30).fill(14), ...Array(10).fill(11)]
    const topHeavy = summarizeVolumeProfile(
      makeBars(closes, [...Array(30).fill(1000), ...Array(30).fill(20000), ...Array(10).fill(2000)]),
    )
    const bottomAccum = summarizeVolumeProfile(
      makeBars(closes, [...Array(30).fill(20000), ...Array(30).fill(1000), ...Array(10).fill(2000)]),
    )

    expect(topHeavy).not.toBeNull()
    expect(bottomAccum).not.toBeNull()
    expect(topHeavy!.poc).toBeGreaterThan(13)
    expect(bottomAccum!.poc).toBeLessThan(11)
    expect(topHeavy!.overheadSupplyPct).toBeGreaterThan(75)
    expect(bottomAccum!.overheadSupplyPct).toBeLessThan(35)
  })

  it('builds 24 visual histogram bins and anchored VWAP curves whose endpoints match summary', () => {
    const lvnBars = makeBars(
      [...Array(25).fill(10), ...Array(25).fill(20), 15],
      [...Array(25).fill(10000), ...Array(25).fill(10000), 100],
      0.1,
    )
    const overlay = computeVolumeProfileOverlay(lvnBars)
    expect(overlay).not.toBeNull()
    expect(overlay!.bins).toHaveLength(24)
    expect(overlay!.bins.filter((b) => b.role === 'poc')).toHaveLength(1)
    expect(overlay!.bins.find((b) => b.role === 'poc')!.shareOfMax).toBeCloseTo(1, 5)
    expect(overlay!.bins.some((b) => b.role === 'lvn')).toBe(true)
    expect(overlay!.summary.densityZone).toBe('lvn')
    expect(overlay!.avwapHighSeries[0]!.date).toBe(overlay!.summary.avwapHighDate)
    expect(overlay!.avwapLowSeries[0]!.date).toBe(overlay!.summary.avwapLowDate)
    expect(overlay!.avwapHighSeries.at(-1)!.value).toBeCloseTo(overlay!.summary.avwapHigh, 2)
    expect(overlay!.avwapLowSeries.at(-1)!.value).toBeCloseTo(overlay!.summary.avwapLow, 2)
  })

  it('injects VPVR support/resistance bands and anchored VWAP into kline digest and context pack', () => {
    const closes = Array.from({ length: 40 }, (_, i) => 20 + Math.sin(i / 3) * 1.5 + i * 0.05)
    const bars = makeBars(closes, Array(40).fill(8000))

    const digest = buildKlineDigest(bars)
    expect(digest).toContain('筹码分布(40日衰减VPVR): 70%价值区')
    expect(digest).toContain('锚定VWAP(真实换手成本带): 阶段高点')

    const pack = buildStockAnalysisContextPack({
      symbol: '600519',
      name: '贵州茅台',
      kline: bars,
      dataQuality: {
        source: 'tickflow',
        latestTradingDate: bars.at(-1)!.date,
        coverageStart: bars[0]!.date,
        coverageEnd: bars.at(-1)!.date,
        requestedRows: 320,
        returnedRows: bars.length,
        isComplete: false,
        fallbackUsed: false,
      },
      valueSnapshot: { symbol: '600519.SH', source: 'none', metrics: null },
    })

    expect(pack.technical.volumeProfile).not.toBeNull()
    expect(pack.evidence).toHaveLength(2)
    expect(formatAnalysisContextPack(pack)).toContain('70%价值区')
    expect(formatAnalysisContextPack(pack)).toContain('锚定VWAP')
  })
})
