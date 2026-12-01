/**
 * 价格轴筹码分布（VPVR）画布叠加层：右侧 24 档横向筹码柱 + 70% 价值区底色 + POC 控制线。
 *
 * zOrder 走 'bottom'，确保 K 线实体与上下影线始终位于筹码带之上，不遮挡价格细节。
 */

import type {
  IPrimitivePaneRenderer,
  IPrimitivePaneView,
  ISeriesApi,
  ISeriesPrimitive,
  PrimitivePaneViewZOrder,
  SeriesAttachedParameter,
  Time,
} from 'lightweight-charts'
import type { VolumeProfileBin, VolumeProfileOverlay } from '@wyckoff/shared'

interface RenderBar {
  top: number
  height: number
  shareOfMax: number
  fill: string
}

interface RenderGeometry {
  bars: RenderBar[]
  vaTop: number | null
  vaBottom: number | null
  pocY: number | null
  pocLabel: string
}

const VA_BAND_FILL = 'rgba(14, 165, 233, 0.06)'
const VA_BORDER_STROKE = 'rgba(14, 165, 233, 0.42)'
const POC_STROKE = '#f59e0b'

function binFillColor(bin: VolumeProfileBin): string {
  if (bin.role === 'poc') return 'rgba(245, 158, 11, 0.52)'
  if (bin.role === 'hvn') return 'rgba(14, 165, 233, 0.38)'
  if (bin.inValueArea) return 'rgba(14, 165, 233, 0.24)'
  if (bin.role === 'lvn') return 'rgba(148, 163, 184, 0.10)'
  return 'rgba(100, 116, 139, 0.18)'
}

class VolumeProfileRenderer implements IPrimitivePaneRenderer {
  constructor(private readonly geom: RenderGeometry) {}

  draw(target: Parameters<IPrimitivePaneRenderer['draw']>[0]) {
    target.useMediaCoordinateSpace(({ context, mediaSize }) => {
      const { width } = mediaSize
      const { bars, vaTop, vaBottom, pocY, pocLabel } = this.geom
      context.save()
      if (vaTop != null && vaBottom != null) {
        const y0 = Math.min(vaTop, vaBottom)
        const h = Math.max(1, Math.abs(vaBottom - vaTop))
        context.fillStyle = VA_BAND_FILL
        context.fillRect(0, y0, width, h)
        context.strokeStyle = VA_BORDER_STROKE
        context.lineWidth = 1
        context.setLineDash([4, 4])
        for (const y of [vaTop, vaBottom]) {
          context.beginPath(); context.moveTo(0, y); context.lineTo(width, y); context.stroke()
        }
      }
      const maxBarW = Math.min(width * 0.22, 136)
      for (const bar of bars) {
        const w = Math.max(2, bar.shareOfMax * maxBarW)
        context.fillStyle = bar.fill
        context.fillRect(width - w, bar.top, w, bar.height)
      }
      if (pocY != null) {
        context.strokeStyle = POC_STROKE
        context.lineWidth = 1.25
        context.setLineDash([5, 3])
        context.beginPath(); context.moveTo(0, pocY); context.lineTo(width, pocY); context.stroke()
        context.setLineDash([])
        context.font = '600 10px ui-sans-serif, system-ui, sans-serif'
        context.fillStyle = POC_STROKE
        context.fillText(pocLabel, 8, Math.max(12, pocY - 4))
      }
      context.restore()
    })
  }
}

class VolumeProfilePaneView implements IPrimitivePaneView {
  private geom: RenderGeometry | null = null

  constructor(private readonly source: VolumeProfilePrimitive) {}

  zOrder(): PrimitivePaneViewZOrder {
    return 'bottom'
  }

  update() {
    this.geom = this.source.computeGeometry()
  }

  renderer(): IPrimitivePaneRenderer | null {
    return this.geom && this.geom.bars.length > 0 ? new VolumeProfileRenderer(this.geom) : null
  }
}

export class VolumeProfilePrimitive implements ISeriesPrimitive<Time> {
  private series: ISeriesApi<'Candlestick', Time> | null = null
  private readonly paneView = new VolumeProfilePaneView(this)

  constructor(private readonly overlay: VolumeProfileOverlay) {}

  attached(param: SeriesAttachedParameter<Time>) {
    this.series = param.series as ISeriesApi<'Candlestick', Time>
  }

  detached() {
    this.series = null
  }

  updateAllViews() {
    this.paneView.update()
  }

  paneViews(): readonly IPrimitivePaneView[] {
    return [this.paneView]
  }

  computeGeometry(): RenderGeometry | null {
    const series = this.series
    if (!series) return null
    const bars: RenderBar[] = []
    for (const bin of this.overlay.bins) {
      const yHi = series.priceToCoordinate(bin.priceHigh)
      const yLo = series.priceToCoordinate(bin.priceLow)
      if (yHi == null || yLo == null) continue
      const top = Math.min(yHi, yLo) + 0.5
      const height = Math.max(1.5, Math.abs(yLo - yHi) - 1)
      bars.push({ top, height, shareOfMax: bin.shareOfMax, fill: binFillColor(bin) })
    }
    const { val, vah, poc } = this.overlay.summary
    return {
      bars,
      vaTop: series.priceToCoordinate(vah),
      vaBottom: series.priceToCoordinate(val),
      pocY: series.priceToCoordinate(poc),
      pocLabel: `POC ${poc.toFixed(2)}`,
    }
  }
}
