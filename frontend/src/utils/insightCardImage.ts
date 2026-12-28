import type { ReportInsightKpi, ReportInsightResponse } from '../api'

export interface InsightImageResult {
  dataUrl: string
  blob: Blob
  width: number
  height: number
  filename: string
}

const FONT_FAMILY =
  '-apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Noto Sans CJK SC", sans-serif'

function font(size: number, weight: 400 | 500 | 600 | 700 = 400): string {
  return `${weight} ${size}px ${FONT_FAMILY}`
}

function roundRectPath(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  w: number,
  h: number,
  r: number,
) {
  const rad = Math.min(r, w / 2, h / 2)
  ctx.beginPath()
  ctx.moveTo(x + rad, y)
  ctx.arcTo(x + w, y, x + w, y + h, rad)
  ctx.arcTo(x + w, y + h, x, y + h, rad)
  ctx.arcTo(x, y + h, x, y, rad)
  ctx.arcTo(x, y, x + w, y, rad)
  ctx.closePath()
}

function wrapText(
  ctx: CanvasRenderingContext2D,
  text: string,
  maxWidth: number,
  maxLines?: number,
): string[] {
  const clean = (text || '').replace(/\s+/g, ' ').trim()
  if (!clean) return []
  const lines: string[] = []
  let line = ''
  for (const ch of clean) {
    const next = line + ch
    if (ctx.measureText(next).width > maxWidth && line) {
      lines.push(line)
      line = ch
      if (maxLines && lines.length >= maxLines) {
        const lastIdx = maxLines - 1
        let tail = lines[lastIdx]
        while (tail.length > 1 && ctx.measureText(tail + '…').width > maxWidth) {
          tail = tail.slice(0, -1)
        }
        lines[lastIdx] = tail + '…'
        return lines
      }
    } else {
      line = next
    }
  }
  if (line) {
    if (maxLines && lines.length >= maxLines) {
      const lastIdx = maxLines - 1
      let tail = lines[lastIdx]
      while (tail.length > 1 && ctx.measureText(tail + '…').width > maxWidth) {
        tail = tail.slice(0, -1)
      }
      lines[lastIdx] = tail + '…'
    } else {
      lines.push(line)
    }
  }
  return lines
}

function drawPill(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  text: string,
  opts: {
    bg: string
    color: string
    border?: string
    fontSize?: number
    px?: number
    h?: number
    weight?: 500 | 600 | 700
  },
): number {
  const fs = opts.fontSize ?? 13
  const px = opts.px ?? 11
  const h = opts.h ?? 26
  ctx.font = font(fs, opts.weight ?? 600)
  const tw = ctx.measureText(text).width
  const w = Math.ceil(tw + px * 2)
  roundRectPath(ctx, x, y, w, h, h / 2)
  ctx.fillStyle = opts.bg
  ctx.fill()
  if (opts.border) {
    ctx.strokeStyle = opts.border
    ctx.lineWidth = 1
    ctx.stroke()
  }
  ctx.fillStyle = opts.color
  ctx.textBaseline = 'middle'
  ctx.fillText(text, x + px, y + h / 2 + 0.5)
  return w
}

function primaryDelta(
  key: ReportInsightKpi['key'],
  snap: ReportInsightResponse['snapshot'],
): { text: string; tone: 'up' | 'down' | 'flat' } | null {
  const prev = snap.vs_previous
  const b30 = snap.baseline_30d
  let val: number | null | undefined = null
  let suffix = '%'
  let prefix = '较上期 '

  if (key === 'occupancy') {
    if (prev.sold_nights > 0 && prev.occupancy_diff !== null) {
      val = prev.occupancy_diff
      suffix = 'pp'
    } else if (b30.occupancy > 0 && b30.occupancy_diff !== null) {
      val = b30.occupancy_diff
      suffix = 'pp'
      prefix = '较30天 '
    }
  } else if (key === 'adr') {
    val = prev.adr_pct ?? b30.adr_pct
    if (prev.adr_pct === null && b30.adr_pct !== null) prefix = '较30天 '
  } else if (key === 'revpar') {
    val = prev.revpar_pct ?? b30.revpar_pct
    if (prev.revpar_pct === null && b30.revpar_pct !== null) prefix = '较30天 '
  } else if (key === 'revenue') {
    val = prev.revenue_pct
  }

  if (val === null || val === undefined || Number.isNaN(val)) return null
  if (Math.abs(val) < 0.05) return { text: `${prefix}持平`, tone: 'flat' }
  const sign = val > 0 ? '+' : ''
  return { text: `${prefix}${sign}${val.toFixed(1)}${suffix}`, tone: val > 0 ? 'up' : 'down' }
}

const HEALTH_THEME: Record<string, { badgeBg: string; badgeFg: string; accent: string }> = {
  good: { badgeBg: '#10B981', badgeFg: '#FFFFFF', accent: '#34D399' },
  warn: { badgeBg: '#F59E0B', badgeFg: '#FFFFFF', accent: '#FBBF24' },
  risk: { badgeBg: '#EF4444', badgeFg: '#FFFFFF', accent: '#F87171' },
  empty: { badgeBg: '#64748B', badgeFg: '#FFFFFF', accent: '#94A3B8' },
}

const FINDING_STYLE: Record<string, { label: string; bar: string; bg: string; fg: string }> = {
  positive: { label: '亮点', bar: '#10B981', bg: '#ECFDF5', fg: '#047857' },
  warning: { label: '注意', bar: '#F59E0B', bg: '#FFFBEB', fg: '#B45309' },
  risk: { label: '风险', bar: '#EF4444', bg: '#FEF2F2', fg: '#B91C1C' },
}

const ACTION_STYLE: Record<string, { label: string; bar: string; numBg: string; pillBg: string; pillFg: string }> = {
  high: { label: '高优先', bar: '#E11D48', numBg: '#E11D48', pillBg: '#FFF1F2', pillFg: '#BE123C' },
  medium: { label: '建议做', bar: '#2563EB', numBg: '#2563EB', pillBg: '#EFF6FF', pillFg: '#1D4ED8' },
  low: { label: '可关注', bar: '#64748B', numBg: '#64748B', pillBg: '#F1F5F9', pillFg: '#475569' },
}

/**
 * 将经营解读渲染为适合手机微信阅读的高清 PNG 简报卡片（2x Retina，纯 Canvas 2D 零外部依赖）。
 */
export async function renderInsightCardImage(
  data: ReportInsightResponse,
  periodLabel: string,
): Promise<InsightImageResult> {
  const W = 750
  const DPR = 2
  const PAD = 28
  const INNER = W - PAD * 2

  // 测量用临时画布
  const measureCanvas = document.createElement('canvas')
  const mctx = measureCanvas.getContext('2d')
  if (!mctx) throw new Error('浏览器不支持 Canvas 绘图')

  const { report, snapshot: snap } = data
  const hotelName = snap.context.hotel_name || '云栖酒店'
  const cleanPeriod = periodLabel.replace(/^统计周期：/, '').trim()
  const highlights = report.highlights.slice(0, 3)
  const actions = report.actions.slice(0, 3)
  const kpis = report.kpi_explainers.slice(0, 4)

  // ---------- 1. 预先精确测量每一段高度 ----------
  mctx.font = font(24, 700)
  const headlineLines = wrapText(mctx, report.headline, INNER - 56, 2)
  mctx.font = font(15, 400)
  const summaryLines = wrapText(mctx, report.summary, INNER - 56, 2)
  const heroH = 156 + headlineLines.length * 34 + (summaryLines.length ? 10 + summaryLines.length * 23 : 0) + 26

  // KPI 2x2
  const kpiGap = 14
  const kpiW = (INNER - kpiGap) / 2
  const kpiRowHeights: number[] = [0, 0]
  const kpiDiagWrapped: string[][] = kpis.map((k, idx) => {
    mctx.font = font(13, 400)
    const lines = wrapText(mctx, k.diagnosis || k.plain_meaning, kpiW - 36, 2)
    const cardH = 88 + Math.max(1, lines.length) * 19 + 16
    const row = Math.floor(idx / 2)
    kpiRowHeights[row] = Math.max(kpiRowHeights[row], cardH)
    return lines
  })
  const kpiSectionH = 34 + kpiRowHeights[0] + (kpis.length > 2 ? kpiGap + kpiRowHeights[1] : 0)

  // 核心发现（最多 3 条）
  const findingLayouts = highlights.map((h) => {
    mctx.font = font(16, 600)
    const titleLines = wrapText(mctx, h.title, INNER - 108, 2)
    mctx.font = font(14, 400)
    const detailLines = wrapText(mctx, h.detail, INNER - 54, 2)
    const hPx = 16 + titleLines.length * 23 + 6 + detailLines.length * 21 + 16
    return { item: h, titleLines, detailLines, hPx }
  })
  const findingsSectionH =
    findingLayouts.length > 0
      ? 36 + findingLayouts.reduce((s, f) => s + f.hPx, 0) + Math.max(0, findingLayouts.length - 1) * 10
      : 0

  // 接下来马上做（最多 3 条）
  const actionLayouts = actions.map((a) => {
    mctx.font = font(17, 700)
    const titleLines = wrapText(mctx, a.title, INNER - 92, 2)
    mctx.font = font(14.5, 400)
    const detailLines = wrapText(mctx, a.detail, INNER - 92, 3)
    mctx.font = font(13, 500)
    const impactLines = a.expected_impact
      ? wrapText(mctx, `预期效果：${a.expected_impact}`, INNER - 92, 2)
      : []
    const hPx =
      18 +
      26 + // tag row
      8 +
      titleLines.length * 24 +
      6 +
      detailLines.length * 22 +
      (impactLines.length ? 8 + impactLines.length * 19 : 0) +
      18
    return { item: a, titleLines, detailLines, impactLines, hPx }
  })
  const actionsSectionH =
    actionLayouts.length > 0
      ? 36 + actionLayouts.reduce((s, a) => s + a.hPx, 0) + Math.max(0, actionLayouts.length - 1) * 12
      : 0

  const footerH = 56
  const totalH =
    PAD +
    heroH +
    22 +
    kpiSectionH +
    (findingsSectionH ? 24 + findingsSectionH : 0) +
    (actionsSectionH ? 24 + actionsSectionH : 0) +
    18 +
    footerH

  // ---------- 2. 正式高清绘制 ----------
  const canvas = document.createElement('canvas')
  canvas.width = W * DPR
  canvas.height = Math.ceil(totalH) * DPR
  const ctx = canvas.getContext('2d')
  if (!ctx) throw new Error('Canvas 上下文初始化失败')
  ctx.scale(DPR, DPR)

  // 背景底色
  ctx.fillStyle = '#F2F5FA'
  ctx.fillRect(0, 0, W, totalH)

  let y = PAD
  const hTheme = HEALTH_THEME[report.health] ?? HEALTH_THEME.warn

  // === Hero 卡片 ===
  ctx.save()
  ctx.shadowColor = 'rgba(15, 39, 68, 0.14)'
  ctx.shadowBlur = 24
  ctx.shadowOffsetY = 8
  roundRectPath(ctx, PAD, y, INNER, heroH, 22)
  const grad = ctx.createLinearGradient(PAD, y, PAD + INNER, y + heroH)
  grad.addColorStop(0, '#0E2442')
  grad.addColorStop(0.55, '#153866')
  grad.addColorStop(1, '#1B4982')
  ctx.fillStyle = grad
  ctx.fill()
  ctx.restore()

  // Hero 右上角柔光装饰
  ctx.save()
  roundRectPath(ctx, PAD, y, INNER, heroH, 22)
  ctx.clip()
  const glow = ctx.createRadialGradient(PAD + INNER - 40, y + 20, 10, PAD + INNER - 40, y + 20, 260)
  glow.addColorStop(0, 'rgba(96, 165, 250, 0.24)')
  glow.addColorStop(1, 'rgba(96, 165, 250, 0)')
  ctx.fillStyle = glow
  ctx.fillRect(PAD, y, INNER, heroH)
  ctx.restore()

  // Hero 顶部标签行
  const hx = PAD + 28
  let hy = y + 26
  const brandW = drawPill(ctx, hx, hy, '云栖 PMS · 经营一图看懂', {
    bg: 'rgba(255,255,255,0.14)',
    color: '#E2EEFF',
    fontSize: 12.5,
    px: 12,
    h: 26,
    weight: 600,
  })
  drawPill(ctx, hx + brandW + 8, hy, data.source === 'ai' ? 'AI 解读' : '规则诊断', {
    bg: data.source === 'ai' ? 'rgba(167, 139, 250, 0.26)' : 'rgba(56, 189, 248, 0.22)',
    color: '#F5F3FF',
    fontSize: 12,
    px: 10,
    h: 26,
    weight: 600,
  })

  // 右侧健康度胶囊
  ctx.font = font(13, 700)
  const healthBadgeW = Math.ceil(ctx.measureText(report.health_label).width + 26)
  drawPill(ctx, PAD + INNER - 28 - healthBadgeW, hy, report.health_label, {
    bg: hTheme.badgeBg,
    color: hTheme.badgeFg,
    fontSize: 13,
    px: 13,
    h: 28,
    weight: 700,
  })

  // 酒店名 + 周期
  hy += 44
  ctx.fillStyle = '#FFFFFF'
  ctx.font = font(26, 700)
  ctx.textBaseline = 'top'
  ctx.fillText(hotelName, hx, hy)

  hy += 36
  ctx.fillStyle = 'rgba(219, 234, 254, 0.82)'
  ctx.font = font(14, 500)
  ctx.fillText(`统计周期：${cleanPeriod}`, hx, hy)

  // 细分割线
  hy += 30
  ctx.fillStyle = 'rgba(255, 255, 255, 0.14)'
  ctx.fillRect(hx, hy, INNER - 56, 1)

  // 一句话核心结论
  hy += 18
  ctx.fillStyle = '#FFFFFF'
  ctx.font = font(24, 700)
  for (const line of headlineLines) {
    ctx.fillText(line, hx, hy)
    hy += 34
  }

  // 短评
  if (summaryLines.length) {
    hy += 6
    ctx.fillStyle = 'rgba(226, 236, 250, 0.88)'
    ctx.font = font(15, 400)
    for (const line of summaryLines) {
      ctx.fillText(line, hx, hy)
      hy += 23
    }
  }

  y += heroH + 22

  // === 模块标题 helper ===
  const drawSectionHeader = (title: string, sub: string, barColor: string) => {
    roundRectPath(ctx, PAD, y + 3, 5, 18, 2.5)
    ctx.fillStyle = barColor
    ctx.fill()
    ctx.fillStyle = '#0F172A'
    ctx.font = font(18, 700)
    ctx.textBaseline = 'top'
    ctx.fillText(title, PAD + 13, y)
    if (sub) {
      const tw = ctx.measureText(title).width
      ctx.fillStyle = '#64748B'
      ctx.font = font(13, 400)
      ctx.fillText(sub, PAD + 13 + tw + 10, y + 4)
    }
  }

  // === 1. 核心数据 2x2 ===
  drawSectionHeader('核心数据', `可售 ${snap.current.available_nights} 间夜 · 已售 ${snap.current.sold_nights} 间夜`, '#2563EB')
  y += 34

  kpis.forEach((k, idx) => {
    const col = idx % 2
    const row = Math.floor(idx / 2)
    const cx = PAD + col * (kpiW + kpiGap)
    const cy = y + (row === 1 ? kpiRowHeights[0] + kpiGap : 0)
    const ch = kpiRowHeights[row]

    ctx.save()
    ctx.shadowColor = 'rgba(15, 23, 42, 0.04)'
    ctx.shadowBlur = 10
    ctx.shadowOffsetY = 3
    roundRectPath(ctx, cx, cy, kpiW, ch, 16)
    ctx.fillStyle = '#FFFFFF'
    ctx.fill()
    ctx.restore()

    roundRectPath(ctx, cx, cy, kpiW, ch, 16)
    ctx.strokeStyle = '#E4EAF3'
    ctx.lineWidth = 1
    ctx.stroke()

    // 指标名称
    ctx.fillStyle = '#64748B'
    ctx.font = font(13.5, 500)
    ctx.textBaseline = 'top'
    const shortLabel = k.label.replace(/\s*\([^)]+\)/, '')
    ctx.fillText(shortLabel, cx + 18, cy + 16)

    // 环比胶囊
    const d = primaryDelta(k.key, snap)
    if (d) {
      const dStyle =
        d.tone === 'up'
          ? { bg: '#ECFDF5', fg: '#047857' }
          : d.tone === 'down'
            ? { bg: '#FEF2F2', fg: '#B91C1C' }
            : { bg: '#F1F5F9', fg: '#64748B' }
      ctx.font = font(11.5, 600)
      const dw = Math.ceil(ctx.measureText(d.text).width + 16)
      drawPill(ctx, cx + kpiW - 16 - dw, cy + 13, d.text, {
        bg: dStyle.bg,
        color: dStyle.fg,
        fontSize: 11.5,
        px: 8,
        h: 22,
        weight: 600,
      })
    }

    // 主值
    ctx.fillStyle = '#0F172A'
    ctx.font = font(29, 700)
    ctx.textBaseline = 'top'
    ctx.fillText(k.value_text, cx + 18, cy + 46)

    // 精简判断
    ctx.fillStyle = '#475569'
    ctx.font = font(13, 400)
    let dy = cy + 88
    for (const line of kpiDiagWrapped[idx]) {
      ctx.fillText(line, cx + 18, dy)
      dy += 19
    }
  })

  y += kpiRowHeights[0] + (kpis.length > 2 ? kpiGap + kpiRowHeights[1] : 0)

  // === 2. 核心发现 ===
  if (findingLayouts.length > 0) {
    y += 24
    drawSectionHeader('重点发现', `精选 ${findingLayouts.length} 条最关键信号`, '#F59E0B')
    y += 36

    for (let i = 0; i < findingLayouts.length; i++) {
      const f = findingLayouts[i]
      const st = FINDING_STYLE[f.item.type] ?? FINDING_STYLE.warning

      ctx.save()
      ctx.shadowColor = 'rgba(15, 23, 42, 0.035)'
      ctx.shadowBlur = 8
      ctx.shadowOffsetY = 2
      roundRectPath(ctx, PAD, y, INNER, f.hPx, 14)
      ctx.fillStyle = '#FFFFFF'
      ctx.fill()
      ctx.restore()

      roundRectPath(ctx, PAD, y, INNER, f.hPx, 14)
      ctx.strokeStyle = '#E4EAF3'
      ctx.lineWidth = 1
      ctx.stroke()

      // 左侧语义色条
      roundRectPath(ctx, PAD, y + 10, 4.5, f.hPx - 20, 2.5)
      ctx.fillStyle = st.bar
      ctx.fill()

      // 标签 + 标题
      const tagW = drawPill(ctx, PAD + 18, y + 14, st.label, {
        bg: st.bg,
        color: st.fg,
        fontSize: 12,
        px: 9,
        h: 22,
        weight: 700,
      })

      ctx.fillStyle = '#0F172A'
      ctx.font = font(16, 600)
      ctx.textBaseline = 'top'
      let ty = y + 15
      f.titleLines.forEach((line, li) => {
        ctx.fillText(line, PAD + 18 + (li === 0 ? tagW + 10 : 0), ty)
        ty += 23
      })

      // 精简说明
      ctx.fillStyle = '#475569'
      ctx.font = font(14, 400)
      let dy = y + 16 + f.titleLines.length * 23 + 6
      for (const line of f.detailLines) {
        ctx.fillText(line, PAD + 18, dy)
        dy += 21
      }

      y += f.hPx + (i < findingLayouts.length - 1 ? 10 : 0)
    }
  }

  // === 3. 接下来马上做 ===
  if (actionLayouts.length > 0) {
    y += 24
    drawSectionHeader('接下来马上做', '按优先级排序，直接照着落地', '#E11D48')
    y += 36

    for (let i = 0; i < actionLayouts.length; i++) {
      const a = actionLayouts[i]
      const st = ACTION_STYLE[a.item.priority] ?? ACTION_STYLE.medium

      ctx.save()
      ctx.shadowColor = 'rgba(15, 23, 42, 0.045)'
      ctx.shadowBlur = 10
      ctx.shadowOffsetY = 3
      roundRectPath(ctx, PAD, y, INNER, a.hPx, 16)
      ctx.fillStyle = '#FFFFFF'
      ctx.fill()
      ctx.restore()

      roundRectPath(ctx, PAD, y, INNER, a.hPx, 16)
      ctx.strokeStyle = '#E2E8F0'
      ctx.lineWidth = 1
      ctx.stroke()

      // 左侧粗色条
      roundRectPath(ctx, PAD, y + 12, 5, a.hPx - 24, 2.5)
      ctx.fillStyle = st.bar
      ctx.fill()

      // 圆形序号标
      const cx = PAD + 34
      const cy = y + 32
      ctx.beginPath()
      ctx.arc(cx, cy, 15, 0, Math.PI * 2)
      ctx.fillStyle = st.numBg
      ctx.fill()
      ctx.fillStyle = '#FFFFFF'
      ctx.font = font(15, 700)
      ctx.textAlign = 'center'
      ctx.textBaseline = 'middle'
      ctx.fillText(String(i + 1), cx, cy + 0.5)
      ctx.textAlign = 'left'

      const tx = PAD + 62
      let ty = y + 18

      // 优先级 + 分类胶囊
      const pW = drawPill(ctx, tx, ty, st.label, {
        bg: st.pillBg,
        color: st.pillFg,
        fontSize: 12,
        px: 9,
        h: 22,
        weight: 700,
      })
      if (a.item.category) {
        drawPill(ctx, tx + pW + 8, ty, a.item.category, {
          bg: '#F1F5F9',
          color: '#475569',
          fontSize: 12,
          px: 9,
          h: 22,
          weight: 500,
        })
      }

      // 动作标题
      ty += 30
      ctx.fillStyle = '#0F172A'
      ctx.font = font(17, 700)
      ctx.textBaseline = 'top'
      for (const line of a.titleLines) {
        ctx.fillText(line, tx, ty)
        ty += 24
      }

      // 落地说明
      ty += 4
      ctx.fillStyle = '#334155'
      ctx.font = font(14.5, 400)
      for (const line of a.detailLines) {
        ctx.fillText(line, tx, ty)
        ty += 22
      }

      // 预期效果
      if (a.impactLines.length) {
        ty += 6
        ctx.fillStyle = '#047857'
        ctx.font = font(13, 500)
        for (const line of a.impactLines) {
          ctx.fillText(line, tx, ty)
          ty += 19
        }
      }

      y += a.hPx + (i < actionLayouts.length - 1 ? 12 : 0)
    }
  }

  // === 页脚 ===
  y += 22
  ctx.fillStyle = '#DCE3EE'
  ctx.fillRect(PAD, y, INNER, 1)

  y += 16
  ctx.fillStyle = '#94A3B8'
  ctx.font = font(12.5, 500)
  ctx.textBaseline = 'top'
  ctx.fillText('云栖 PMS · 智能经营解读简报', PAD, y)

  const tsText = data.generated_at ? `生成于 ${data.generated_at.slice(0, 16)}` : ''
  if (tsText) {
    ctx.textAlign = 'right'
    ctx.fillText(tsText, PAD + INNER, y)
    ctx.textAlign = 'left'
  }

  const blob = await new Promise<Blob>((resolve, reject) => {
    canvas.toBlob((b) => (b ? resolve(b) : reject(new Error('生成图片失败'))), 'image/png')
  })
  const dataUrl = canvas.toDataURL('image/png')
  const safeHotel = hotelName.replace(/[\\/:*?"<>|\s]+/g, '') || '酒店'
  const filename = `${safeHotel}-经营解读-${snap.context.from_date}_${snap.context.to_date}.png`

  return { dataUrl, blob, width: W, height: Math.ceil(totalH), filename }
}
