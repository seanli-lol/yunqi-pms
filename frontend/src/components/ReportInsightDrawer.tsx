import { useCallback, useEffect, useRef, useState } from 'react'
import {
  AlertTriangle, CheckCircle2, ChevronDown, ChevronUp, Copy, Download,
  Image as ImageIcon, Info, Lightbulb, RefreshCw, ShieldAlert, Sparkles, X,
} from 'lucide-react'
import {
  api, fmtMoney, type ReportInsightKpi, type ReportInsightResponse,
} from '../api'
import { useAuth } from '../auth'
import { BottomSheet } from '../mobile/BottomSheet'
import { useIsMobileApp } from '../mobile/platform'
import { Badge, Dialog, Drawer, Spinner, useToast } from '../ui'
import { renderInsightCardImage, type InsightImageResult } from '../utils/insightCardImage'

interface Props {
  open: boolean
  onClose: () => void
  fromDate: string
  toDate: string
  periodLabel: string
}

async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch { /* fallback below */ }
  try {
    const ta = document.createElement('textarea')
    ta.value = text
    ta.style.position = 'fixed'
    ta.style.left = '-9999px'
    ta.style.top = '0'
    document.body.appendChild(ta)
    ta.focus()
    ta.select()
    const ok = document.execCommand('copy')
    document.body.removeChild(ta)
    return ok
  } catch {
    return false
  }
}

function fmtDelta(v: number | null | undefined, suffix: string): { text: string; tone: 'up' | 'down' | 'flat' } | null {
  if (v === null || v === undefined || Number.isNaN(v)) return null
  if (Math.abs(v) < 0.05) return { text: `持平`, tone: 'flat' }
  const sign = v > 0 ? '+' : ''
  return { text: `${sign}${v.toFixed(1)}${suffix}`, tone: v > 0 ? 'up' : 'down' }
}

function kpiDeltas(
  key: ReportInsightKpi['key'],
  snapshot: ReportInsightResponse['snapshot'],
): { label: string; delta: { text: string; tone: 'up' | 'down' | 'flat' } }[] {
  const out: { label: string; delta: { text: string; tone: 'up' | 'down' | 'flat' } }[] = []
  const prev = snapshot.vs_previous
  const b30 = snapshot.baseline_30d
  if (key === 'occupancy') {
    const d1 = prev.sold_nights > 0 ? fmtDelta(prev.occupancy_diff, 'pp') : null
    const d2 = b30.occupancy > 0 ? fmtDelta(b30.occupancy_diff, 'pp') : null
    if (d1) out.push({ label: '较上期', delta: d1 })
    if (d2) out.push({ label: '较30天', delta: d2 })
  } else if (key === 'adr') {
    const d1 = fmtDelta(prev.adr_pct, '%')
    const d2 = fmtDelta(b30.adr_pct, '%')
    if (d1) out.push({ label: '较上期', delta: d1 })
    if (d2) out.push({ label: '较30天', delta: d2 })
  } else if (key === 'revpar') {
    const d1 = fmtDelta(prev.revpar_pct, '%')
    const d2 = fmtDelta(b30.revpar_pct, '%')
    if (d1) out.push({ label: '较上期', delta: d1 })
    if (d2) out.push({ label: '较30天', delta: d2 })
  } else if (key === 'revenue') {
    const d1 = fmtDelta(prev.revenue_pct, '%')
    if (d1) out.push({ label: '较上期', delta: d1 })
  }
  return out
}

const HEALTH_BADGE: Record<string, 'green' | 'orange' | 'red' | 'gray'> = {
  good: 'green',
  warn: 'orange',
  risk: 'red',
  empty: 'gray',
}

const PRIO_BADGE: Record<string, { color: 'red' | 'blue' | 'gray'; label: string }> = {
  high: { color: 'red', label: '高优先' },
  medium: { color: 'blue', label: '建议做' },
  low: { color: 'gray', label: '可关注' },
}

export default function ReportInsightDrawer({ open, onClose, fromDate, toDate, periodLabel }: Props) {
  const toast = useToast()
  const { activeHotelId } = useAuth()
  const isMobile = useIsMobileApp()
  const [data, setData] = useState<ReportInsightResponse | null>(null)
  const [loading, setLoading] = useState(false)
  const [enhancing, setEnhancing] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [showMetrics, setShowMetrics] = useState(false)
  const [imgPreview, setImgPreview] = useState<InsightImageResult | null>(null)
  const [imgBusy, setImgBusy] = useState(false)
  const reqSeq = useRef(0)

  const loadInsights = useCallback(async () => {
    const seq = ++reqSeq.current
    setLoading(true)
    setEnhancing(false)
    setError(null)
    try {
      const snapRes = await api.get<ReportInsightResponse>(
        `/api/reports/insights/snapshot?from_date=${encodeURIComponent(fromDate)}&to_date=${encodeURIComponent(toDate)}`,
      )
      if (seq !== reqSeq.current) return
      setData(snapRes)
      setLoading(false)

      // 阶段二：若已配置大模型且未命中缓存且有有效数据，后台静默升级为 AI 顾问版
      if (snapRes.can_enhance) {
        setEnhancing(true)
        try {
          const aiRes = await api.post<ReportInsightResponse>('/api/reports/insights/enhance', {
            from_date: fromDate,
            to_date: toDate,
            force: false,
          })
          if (seq !== reqSeq.current) return
          setData(aiRes)
        } catch {
          // 阶段二失败不覆盖已展示的规则初诊
        } finally {
          if (seq === reqSeq.current) setEnhancing(false)
        }
      }
    } catch (e: any) {
      if (seq !== reqSeq.current) return
      setLoading(false)
      setError(e?.message || '经营解读加载失败，请稍后重试')
    }
  }, [fromDate, toDate])

  useEffect(() => {
    if (!open) {
      reqSeq.current += 1
      setEnhancing(false)
      setImgPreview(null)
      return
    }
    setShowMetrics(false)
    setImgPreview(null)
    loadInsights()
  }, [open, fromDate, toDate, activeHotelId, loadInsights])

  const handleRegenerate = async () => {
    if (enhancing || loading) return
    const seq = ++reqSeq.current
    setEnhancing(true)
    try {
      const aiRes = await api.post<ReportInsightResponse>('/api/reports/insights/enhance', {
        from_date: fromDate,
        to_date: toDate,
        force: true,
      })
      if (seq !== reqSeq.current) return
      setData(aiRes)
      if (aiRes.fallback_reason) {
        toast(aiRes.fallback_reason)
      } else {
        toast('已重新生成 AI 经营解读')
      }
    } catch (e: any) {
      if (seq !== reqSeq.current) return
      toast(e?.message || '重新生成失败，请稍后再试')
    } finally {
      if (seq === reqSeq.current) setEnhancing(false)
    }
  }

  const handleCopy = async () => {
    if (!data?.report?.copy_text) return
    const ok = await copyText(data.report.copy_text)
    toast(ok ? '已复制精简文字摘要，可直接粘贴发微信' : '复制失败，请手动选中复制')
  }

  const handleGenerateImage = async () => {
    if (!data || imgBusy) return
    setImgBusy(true)
    try {
      const res = await renderInsightCardImage(data, periodLabel)
      setImgPreview(res)
    } catch (e: any) {
      toast(e?.message || '生成简报图片失败，请稍后重试')
    } finally {
      setImgBusy(false)
    }
  }

  const handleDownloadImage = () => {
    if (!imgPreview) return
    const a = document.createElement('a')
    a.href = imgPreview.dataUrl
    a.download = imgPreview.filename
    document.body.appendChild(a)
    a.click()
    document.body.removeChild(a)
    toast('已保存高清经营解读图片')
  }

  const handleCopyImage = async () => {
    if (!imgPreview) return
    try {
      const ClipboardItemCtor = (window as any).ClipboardItem
      if (navigator.clipboard && window.isSecureContext && ClipboardItemCtor) {
        await navigator.clipboard.write([
          new ClipboardItemCtor({ 'image/png': imgPreview.blob }),
        ])
        toast('已复制图片到剪贴板，可直接粘贴到微信发送')
        return
      }
    } catch { /* fallback below */ }
    toast('当前浏览器不支持直接复制图片，请点击「保存图片」后发送')
  }

  const report = data?.report
  const snap = data?.snapshot

  const head = (
    <div className="insight-head">
      <div className="insight-head-main">
        <div className="insight-head-title-row">
          <Sparkles size={17} className="insight-head-icon" />
          <span className="dialog-title">经营解读与指导</span>
          {data && (
            <Badge color={data.source === 'ai' ? 'purple' : 'blue'}>
              {data.source === 'ai' ? 'AI 深度解读' : '规则诊断'}
              {data.cached ? ' · 缓存' : ''}
            </Badge>
          )}
        </div>
        <div className="dialog-sub">
          {periodLabel.replace(/^统计周期：/, '')}
          {snap?.context.hotel_name ? ` · ${snap.context.hotel_name}` : ''}
        </div>
      </div>
      <button className="icon-btn" aria-label="关闭" onClick={onClose}><X size={15} /></button>
    </div>
  )

  const foot = data ? (
    <div className="insight-foot">
      <div className="insight-foot-meta">
        {data.generated_at ? `更新于 ${data.generated_at.slice(11, 16)}` : ''}
        {data.source === 'ai' && data.model ? ` · ${data.model}` : ''}
      </div>
      <div className="insight-foot-actions">
        <button type="button" className="btn btn-ghost btn-sm" onClick={handleCopy}>
          <Copy size={13} />
          复制文字
        </button>
        <button
          type="button"
          className="btn btn-primary btn-sm"
          disabled={imgBusy || loading}
          onClick={handleGenerateImage}
        >
          <ImageIcon size={13} />
          {imgBusy ? '生成中…' : '生成解读图'}
        </button>
        {data.llm_enabled && snap?.context.has_data && (
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            disabled={enhancing || loading}
            onClick={handleRegenerate}
          >
            <RefreshCw size={13} className={enhancing ? 'insight-spin' : undefined} />
            {enhancing ? '生成中…' : '重新生成'}
          </button>
        )}
      </div>
    </div>
  ) : undefined

  const mobileFoot = data ? (
    <>
      <button type="button" className="btn btn-ghost btn-sm" onClick={handleCopy}>
        <Copy size={13} />
        复制文字
      </button>
      <button
        type="button"
        className="btn btn-primary btn-sm grow"
        disabled={imgBusy || loading}
        onClick={handleGenerateImage}
      >
        <ImageIcon size={13} />
        {imgBusy ? '生成中…' : '生成解读图'}
      </button>
      {data.llm_enabled && snap?.context.has_data && (
        <button
          type="button"
          className="btn btn-ghost btn-sm"
          disabled={enhancing || loading}
          onClick={handleRegenerate}
          aria-label="重新生成"
        >
          <RefreshCw size={13} className={enhancing ? 'insight-spin' : undefined} />
          {enhancing ? '生成中' : '重生成'}
        </button>
      )}
    </>
  ) : undefined

  const content = (
    <>
      {loading && <Spinner />}

      {!loading && error && (
        <div className="insight-error">
          <AlertTriangle size={20} />
          <div>{error}</div>
          <button type="button" className="btn btn-ghost btn-sm" onClick={loadInsights}>重试</button>
        </div>
      )}

      {!loading && !error && report && snap && (
        <div className="insight-stack">
          {enhancing && (
            <div className="insight-enhancing" role="status">
              <RefreshCw size={14} className="insight-spin" />
              <span>已呈现精准数据初诊，正在调用 AI 经营顾问深化白话建议…</span>
            </div>
          )}

          {data.fallback_reason && !enhancing && (
            <div className="insight-notice">
              <Info size={14} />
              <span>{data.fallback_reason}</span>
            </div>
          )}

          {/* 1. 一句话总评与健康度 */}
          <section className={`insight-hero insight-hero-${report.health}`}>
            <div className="insight-hero-top">
              <Badge color={HEALTH_BADGE[report.health] ?? 'gray'}>{report.health_label}</Badge>
              {snap.context.is_single_day && snap.baseline_7d && (
                <span className="insight-hero-ref">
                  对照：近7天 {snap.baseline_7d.occupancy}% · 近30天 {snap.baseline_30d.occupancy}%
                </span>
              )}
            </div>
            <h3 className="insight-headline">{report.headline}</h3>
            <p className="insight-summary">{report.summary}</p>
          </section>

          {/* 2. 四大指标大白话 */}
          <section className="insight-section">
            <div className="insight-sec-title">核心指标大白话</div>
            <div className="insight-kpi-grid">
              {report.kpi_explainers.map((k) => {
                const deltas = kpiDeltas(k.key, snap)
                return (
                  <div key={k.key} className="insight-kpi-card">
                    <div className="insight-kpi-top">
                      <span className="insight-kpi-label">{k.label}</span>
                      <span className={`insight-status-dot is-${k.status}`} />
                    </div>
                    <div className="insight-kpi-val">{k.value_text}</div>
                    {deltas.length > 0 && (
                      <div className="insight-kpi-deltas">
                        {deltas.map((d) => (
                          <span key={d.label} className={`insight-delta is-${d.delta.tone}`}>
                            {d.label} {d.delta.text}
                          </span>
                        ))}
                      </div>
                    )}
                    <div className="insight-kpi-plain">通俗说：{k.plain_meaning}</div>
                    <div className="insight-kpi-diag">{k.diagnosis}</div>
                  </div>
                )
              })}
            </div>
          </section>

          {/* 3. 亮点与风险发现 */}
          {report.highlights.length > 0 && (
            <section className="insight-section">
              <div className="insight-sec-title">重点发现与风险体检</div>
              <div className="insight-list">
                {report.highlights.map((h, i) => (
                  <div key={i} className={`insight-finding is-${h.type}`}>
                    <div className="insight-finding-ico">
                      {h.type === 'positive' && <CheckCircle2 size={16} />}
                      {h.type === 'warning' && <AlertTriangle size={16} />}
                      {h.type === 'risk' && <ShieldAlert size={16} />}
                    </div>
                    <div className="insight-finding-body">
                      <div className="insight-finding-title">{h.title}</div>
                      <div className="insight-finding-detail">{h.detail}</div>
                    </div>
                  </div>
                ))}
              </div>
            </section>
          )}

          {/* 4. 可落地经营建议 */}
          {report.actions.length > 0 && (
            <section className="insight-section">
              <div className="insight-sec-title">
                <Lightbulb size={15} />
                <span>下一步经营建议</span>
              </div>
              <div className="insight-list">
                {report.actions.map((a, i) => {
                  const pr = PRIO_BADGE[a.priority] ?? PRIO_BADGE.medium
                  return (
                    <div key={i} className="insight-action">
                      <div className="insight-action-head">
                        <Badge color={pr.color}>{pr.label}</Badge>
                        <span className="insight-action-cat">{a.category}</span>
                      </div>
                      <div className="insight-action-title">{a.title}</div>
                      <div className="insight-action-detail">{a.detail}</div>
                      {a.expected_impact && (
                        <div className="insight-action-impact">预期效果：{a.expected_impact}</div>
                      )}
                    </div>
                  )
                })}
              </div>
            </section>
          )}

          {/* 5. 可折叠扩展数据核对表 */}
          <section className="insight-section">
            <button
              type="button"
              className="insight-collapse-btn"
              aria-expanded={showMetrics}
              onClick={() => setShowMetrics((v) => !v)}
            >
              <span>查看扩展数据核对表（渠道 / 房型折扣 / 客群与风控）</span>
              {showMetrics ? <ChevronUp size={15} /> : <ChevronDown size={15} />}
            </button>

            {showMetrics && (
              <div className="insight-metrics-box">
                <div className="insight-mini-grid">
                  <div className="insight-mini-item">
                    <span>平均折扣率</span>
                    <b>{snap.avg_discount_rate !== null ? `${snap.avg_discount_rate}%` : '—'}</b>
                  </div>
                  <div className="insight-mini-item">
                    <span>OTA 间夜占比</span>
                    <b>{snap.ota_share_pct}%</b>
                  </div>
                  <div className="insight-mini-item">
                    <span>钟点房营收</span>
                    <b>
                      {snap.stay_structure.hourly_orders > 0
                        ? `${fmtMoney(snap.stay_structure.hourly_revenue)}（${snap.stay_structure.hourly_orders}单）`
                        : '无'}
                    </b>
                  </div>
                  <div className="insight-mini-item">
                    <span>平均连住 / 老客复购</span>
                    <b>{snap.stay_structure.avg_los || 0} 晚 · {snap.stay_structure.repeat_guest_rate_pct}%</b>
                  </div>
                  <div className="insight-mini-item">
                    <span>取消 / 未到店</span>
                    <b>{snap.risks.cancelled_count} 单（{snap.risks.cancel_rate_pct}%） / {snap.risks.no_show_count} 单</b>
                  </div>
                  <div className="insight-mini-item">
                    <span>全店挂账 / 待退款</span>
                    <b>
                      {snap.risks.unpaid_amount > 0 ? fmtMoney(snap.risks.unpaid_amount) : '无'}
                      {' / '}
                      {snap.risks.refund_amount > 0 ? fmtMoney(snap.risks.refund_amount) : '无'}
                    </b>
                  </div>
                </div>

                {snap.week_pattern && (
                  <div className="insight-week-card">
                    <div className="insight-sub-head">
                      周末夜（周五/周六）vs 平日夜（{snap.week_pattern.source === 'period' ? '本期' : '近30天基线'}）
                    </div>
                    <div className="insight-week-row">
                      <div>
                        <span>周末夜</span>
                        <b>{snap.week_pattern.weekend_occ}%</b>
                        <small>均价 {fmtMoney(snap.week_pattern.weekend_adr)}</small>
                      </div>
                      <div>
                        <span>平日夜</span>
                        <b>{snap.week_pattern.weekday_occ}%</b>
                        <small>均价 {fmtMoney(snap.week_pattern.weekday_adr)}</small>
                      </div>
                      <div>
                        <span>入住率差</span>
                        <b>{snap.week_pattern.occ_gap > 0 ? '+' : ''}{snap.week_pattern.occ_gap}pp</b>
                        <small>均价差 {fmtMoney(snap.week_pattern.adr_gap)}</small>
                      </div>
                    </div>
                  </div>
                )}

                {snap.channels.length > 0 && (
                  <div className="insight-mini-table-wrap">
                    <div className="insight-sub-head">来源渠道结构</div>
                    <table className="insight-mini-table">
                      <thead>
                        <tr><th>渠道</th><th className="num">间夜占比</th><th className="num">均价</th><th className="num">营收</th></tr>
                      </thead>
                      <tbody>
                        {snap.channels.map((c) => (
                          <tr key={c.name}>
                            <td>
                              {c.name}
                              {c.is_ota && <span className="insight-ota-tag">OTA</span>}
                            </td>
                            <td className="num">{c.nights_share_pct}%</td>
                            <td className="num">{fmtMoney(c.adr)}</td>
                            <td className="num">{fmtMoney(c.revenue)}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}

                {snap.room_types.length > 0 && (
                  <div className="insight-mini-table-wrap">
                    <div className="insight-sub-head">房型定价执行（实际均价 vs 门市基准价）</div>
                    <table className="insight-mini-table">
                      <thead>
                        <tr><th>房型</th><th className="num">门市价</th><th className="num">成交均价</th><th className="num">折扣率</th><th className="num">入住率</th></tr>
                      </thead>
                      <tbody>
                        {snap.room_types.map((rt) => (
                          <tr key={rt.room_type_id}>
                            <td>{rt.name}</td>
                            <td className="num">{fmtMoney(rt.base_price)}</td>
                            <td className="num">{rt.sold_nights > 0 ? fmtMoney(rt.adr) : '—'}</td>
                            <td className="num">{rt.discount_rate !== null ? `${rt.discount_rate}%` : '—'}</td>
                            <td className="num">{rt.occupancy}%</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>
            )}
          </section>
        </div>
      )}
    </>
  )

  if (isMobile) {
    return (
      <>
        <BottomSheet
          open={open}
          onClose={onClose}
          head={head}
          foot={mobileFoot}
        >
          {content}
        </BottomSheet>

        <BottomSheet
          open={!!imgPreview}
          onClose={() => setImgPreview(null)}
          layer2
          title="经营解读一图看懂"
          sub="可点击保存/复制，也可长按图片直接保存发微信"
          foot={
            <>
              <button type="button" className="btn btn-ghost btn-sm" onClick={handleCopyImage}>
                <Copy size={13} />
                复制图片
              </button>
              <button type="button" className="btn btn-primary btn-sm grow" onClick={handleDownloadImage}>
                <Download size={13} />
                保存图片
              </button>
            </>
          }
        >
          {imgPreview && (
            <div className="insight-img-preview-wrap is-mobile">
              <img
                src={imgPreview.dataUrl}
                alt="经营解读简报图"
                className="insight-img-preview"
              />
            </div>
          )}
        </BottomSheet>
      </>
    )
  }

  return (
    <>
      <Drawer
        open={open}
        onClose={onClose}
        lg
        head={head}
        bodyClass="insight-body"
        foot={foot}
        footClass="insight-foot-wrap"
      >
        {content}
      </Drawer>

      <Dialog
        open={!!imgPreview}
        onClose={() => setImgPreview(null)}
        title="经营解读一图看懂"
        sub="高清简报卡片，可直接复制粘贴或保存发微信"
        wide
        foot={
          <>
            <button type="button" className="btn btn-ghost" onClick={() => setImgPreview(null)}>关闭</button>
            <button type="button" className="btn btn-ghost" onClick={handleCopyImage}>
              <Copy size={14} />
              复制图片
            </button>
            <button type="button" className="btn btn-primary" onClick={handleDownloadImage}>
              <Download size={14} />
              保存图片
            </button>
          </>
        }
      >
        {imgPreview && (
          <div className="insight-img-preview-wrap">
            <img
              src={imgPreview.dataUrl}
              alt="经营解读简报图"
              className="insight-img-preview"
            />
          </div>
        )}
      </Dialog>
    </>
  )
}
