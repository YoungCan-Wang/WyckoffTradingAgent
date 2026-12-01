import { z } from 'zod'
import type { KlineRow } from './chat-tools'

const DEFAULT_WINDOW = 120
const DEFAULT_BINS = 24
const DEFAULT_HALF_LIFE = 40
const VALUE_AREA_RATIO = 0.70
const MIN_SPAN_PCT = 0.01
const MIN_DIAGNOSIS_BARS = 20
const LVN_DENSITY_MAX = 0.45
const HVN_DENSITY_MIN = 1.50

export const VOLUME_PROFILE_SUMMARY_SCHEMA = z.object({
  window: z.number(),
  poc: z.number(),
  val: z.number(),
  vah: z.number(),
  pocDistPct: z.number(),
  vaPos: z.number(),
  overheadSupplyPct: z.number(),
  localDensity: z.number(),
  densityZone: z.enum(['hvn', 'lvn', 'normal']),
  avwapHigh: z.number(),
  avwapHighDistPct: z.number(),
  avwapHighDate: z.string(),
  avwapLow: z.number(),
  avwapLowDistPct: z.number(),
  avwapLowDate: z.string(),
})

export type VolumeProfileSummary = z.infer<typeof VOLUME_PROFILE_SUMMARY_SCHEMA>

export interface VolumeProfileBin {
  priceLow: number
  priceHigh: number
  shareOfMax: number
  inValueArea: boolean
  role: 'poc' | 'hvn' | 'lvn' | 'normal'
}

export interface AnchoredVwapPoint {
  date: string
  value: number
}

export interface VolumeProfileOverlay {
  summary: VolumeProfileSummary
  bins: VolumeProfileBin[]
  avwapHighSeries: AnchoredVwapPoint[]
  avwapLowSeries: AnchoredVwapPoint[]
}

function buildSmoothedHistogram(rows: KlineRow[], pMin: number, span: number, nBins: number, halfLife: number): number[] {
  const raw = new Array<number>(nBins).fill(0)
  const invBw = nBins / span
  const len = rows.length
  for (let i = 0; i < len; i++) {
    const r = rows[i]!
    const lo = Math.min(r.low, r.high)
    const hi = Math.max(r.low, r.high)
    const cl = Math.min(Math.max(r.close, lo), hi)
    const wVol = r.volume * Math.pow(0.5, (len - 1 - i) / Math.max(halfLife, 1))
    const points: Array<[number, number]> = [
      [0.75 * lo + 0.25 * hi, 0.25],
      [(hi + lo + cl) / 3, 0.50],
      [0.25 * lo + 0.75 * hi, 0.25],
    ]
    for (const [price, share] of points) {
      const idx = Math.min(nBins - 1, Math.max(0, Math.floor((price - pMin) * invBw)))
      raw[idx] = (raw[idx] ?? 0) + wVol * share
    }
  }
  return raw.map((v, i) => 0.25 * (raw[Math.max(0, i - 1)] ?? v) + 0.50 * v + 0.25 * (raw[Math.min(nBins - 1, i + 1)] ?? v))
}

function expandValueArea(
  hist: number[],
  totalVol: number,
  pMin: number,
  binWidth: number,
): { poc: number; val: number; vah: number; pocBin: number; loBin: number; hiBin: number } {
  const nBins = hist.length
  let pocBin = 0
  for (let i = 1; i < nBins; i++) {
    if ((hist[i] ?? 0) > (hist[pocBin] ?? 0)) pocBin = i
  }
  let loBin = pocBin
  let hiBin = pocBin
  let covered = hist[pocBin] ?? 0
  const target = totalVol * VALUE_AREA_RATIO
  while (covered < target && (loBin > 0 || hiBin < nBins - 1)) {
    const downV = loBin > 0 ? (hist[loBin - 1] ?? 0) : -1
    const upV = hiBin < nBins - 1 ? (hist[hiBin + 1] ?? 0) : -1
    if (hiBin < nBins - 1 && (upV >= downV || loBin === 0)) {
      hiBin += 1
      covered += Math.max(upV, 0)
    } else if (loBin > 0) {
      loBin -= 1
      covered += Math.max(downV, 0)
    }
  }
  return { poc: pMin + (pocBin + 0.5) * binWidth, val: pMin + loBin * binWidth, vah: pMin + (hiBin + 1) * binWidth, pocBin, loBin, hiBin }
}

function buildAnchoredSeries(rows: KlineRow[], startIdx: number): AnchoredVwapPoint[] {
  const series: AnchoredVwapPoint[] = []
  let num = 0
  let den = 0
  for (let i = startIdx; i < rows.length; i++) {
    const r = rows[i]!
    const lo = Math.min(r.low, r.high)
    const hi = Math.max(r.low, r.high)
    const tp = (hi + lo + Math.min(Math.max(r.close, lo), hi)) / 3
    num += tp * r.volume
    den += r.volume
    if (den > 0) series.push({ date: r.date, value: num / den })
  }
  return series
}

function buildProfileBins(
  hist: number[],
  totalVol: number,
  pMin: number,
  binWidth: number,
  pocBin: number,
  loBin: number,
  hiBin: number,
): VolumeProfileBin[] {
  const maxBin = Math.max(...hist, 1e-9)
  const meanBin = totalVol / hist.length
  return hist.map((vol, idx) => {
    const density = meanBin > 0 ? vol / meanBin : 0
    const role = idx === pocBin ? 'poc' : density <= LVN_DENSITY_MAX ? 'lvn' : density >= HVN_DENSITY_MIN ? 'hvn' : 'normal'
    return {
      priceLow: pMin + idx * binWidth,
      priceHigh: pMin + (idx + 1) * binWidth,
      shareOfMax: Math.min(1, Math.max(0, vol / maxBin)),
      inValueArea: idx >= loBin && idx <= hiBin,
      role,
    }
  })
}

function findExtremeIndices(rows: KlineRow[]): { idxHi: number; idxLo: number } {
  let idxHi = rows.length - 1
  let idxLo = rows.length - 1
  for (let i = rows.length - 2; i >= 0; i--) {
    if (Math.max(rows[i]!.low, rows[i]!.high) > Math.max(rows[idxHi]!.low, rows[idxHi]!.high)) idxHi = i
    if (Math.min(rows[i]!.low, rows[i]!.high) < Math.min(rows[idxLo]!.low, rows[idxLo]!.high)) idxLo = i
  }
  return { idxHi, idxLo }
}

export function computeVolumeProfileOverlay(
  data: KlineRow[],
  options?: { window?: number; nBins?: number; halfLife?: number },
): VolumeProfileOverlay | null {
  const clean = data.filter((r) => Number.isFinite(r.high) && Number.isFinite(r.low) && Number.isFinite(r.close) && Number.isFinite(r.volume) && r.volume >= 0)
  if (clean.length < MIN_DIAGNOSIS_BARS) return null
  const effWin = Math.min(options?.window ?? DEFAULT_WINDOW, clean.length)
  const nBins = options?.nBins ?? DEFAULT_BINS
  const block = clean.slice(-effWin)
  const closeNow = block[block.length - 1]!.close
  if (!Number.isFinite(closeNow) || closeNow <= 0) return null

  const pMin = Math.min(...block.map((r) => Math.min(r.low, r.high)))
  const pMax = Math.max(...block.map((r) => Math.max(r.low, r.high)))
  const span = pMax - pMin
  if (!(span > Math.abs(closeNow) * (MIN_SPAN_PCT / 100))) return null

  const hist = buildSmoothedHistogram(block, pMin, span, nBins, options?.halfLife ?? DEFAULT_HALF_LIFE)
  const totalVol = hist.reduce((s, v) => s + v, 0)
  if (!(totalVol > 0)) return null
  const binWidth = span / nBins
  const { poc, val, vah, pocBin, loBin, hiBin } = expandValueArea(hist, totalVol, pMin, binWidth)
  const { idxHi, idxLo } = findExtremeIndices(block)
  const avwapHighSeries = buildAnchoredSeries(block, idxHi)
  const avwapLowSeries = buildAnchoredSeries(block, idxLo)
  const avwapHigh = avwapHighSeries.at(-1)?.value ?? 0
  const avwapLow = avwapLowSeries.at(-1)?.value ?? 0
  if (poc <= 0 || vah <= val || avwapHigh <= 0 || avwapLow <= 0) return null

  const overheadVol = hist.reduce((acc, v, idx) => acc + v * Math.min(1, Math.max(0, (pMin + (idx + 1) * binWidth - closeNow) / binWidth)), 0)
  const cBin = Math.min(nBins - 1, Math.max(0, Math.floor(((closeNow - pMin) / span) * nBins)))
  const localDensity = (closeNow >= pMin && closeNow <= pMax ? (hist[cBin] ?? 0) : 0) / (totalVol / nBins)
  const round = (n: number, d = 2) => Number(n.toFixed(d))

  return {
    summary: {
      window: effWin,
      poc: round(poc, 3),
      val: round(val, 3),
      vah: round(vah, 3),
      pocDistPct: round((closeNow / poc - 1) * 100),
      vaPos: round(((closeNow - val) / (vah - val)) * 100),
      overheadSupplyPct: round((overheadVol / totalVol) * 100),
      localDensity: round(localDensity, 3),
      densityZone: localDensity <= LVN_DENSITY_MAX ? 'lvn' : localDensity >= HVN_DENSITY_MIN ? 'hvn' : 'normal',
      avwapHigh: round(avwapHigh, 3),
      avwapHighDistPct: round((closeNow / avwapHigh - 1) * 100),
      avwapHighDate: block[idxHi]!.date,
      avwapLow: round(avwapLow, 3),
      avwapLowDistPct: round((closeNow / avwapLow - 1) * 100),
      avwapLowDate: block[idxLo]!.date,
    },
    bins: buildProfileBins(hist, totalVol, pMin, binWidth, pocBin, loBin, hiBin),
    avwapHighSeries,
    avwapLowSeries,
  }
}

export function summarizeVolumeProfile(
  data: KlineRow[],
  options?: { window?: number; nBins?: number; halfLife?: number },
): VolumeProfileSummary | null {
  return computeVolumeProfileOverlay(data, options)?.summary ?? null
}

export function formatVolumeProfileLines(vp: VolumeProfileSummary): string[] {
  const zoneLabel = vp.densityZone === 'hvn' ? 'HVN筹码密集区' : vp.densityZone === 'lvn' ? 'LVN低量真空区' : '常态换手区'
  const signed = (v: number) => `${v >= 0 ? '+' : ''}${v.toFixed(1)}%`
  return [
    `筹码分布(${vp.window}日衰减VPVR): 70%价值区 ${vp.val.toFixed(2)}~${vp.vah.toFixed(2)} (现价位置${vp.vaPos.toFixed(0)}%)，POC控制点 ${vp.poc.toFixed(2)} (${signed(vp.pocDistPct)})，上方套牢筹码 ${vp.overheadSupplyPct.toFixed(1)}%，当前所处=${zoneLabel}(密度${vp.localDensity.toFixed(2)}x)`,
    `锚定VWAP(真实换手成本带): 阶段高点(${vp.avwapHighDate})=${vp.avwapHigh.toFixed(2)} (${signed(vp.avwapHighDistPct)})，阶段低点(${vp.avwapLowDate})=${vp.avwapLow.toFixed(2)} (${signed(vp.avwapLowDistPct)})`,
  ]
}
