import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Sparkles } from 'lucide-react'
import {
  CartesianGrid, Line, LineChart,
  ResponsiveContainer, Tooltip, XAxis, YAxis,
} from 'recharts'
import { api, fmtMoney, todayIso, type ReportOverview } from '../api'
import { useAuth } from '../auth'
import ReportInsightDrawer from '../components/ReportInsightDrawer'
import { DateRangeInput, DateRangePopover, useDateRangePicker } from '../datePicker'
import { PageHead, Segmented, Spinner, useToast } from '../ui'

type Preset = 'yesterday' | 'today' | '7' | '30' | 'month' | 'custom'

/* ---- 图表配色：一律走 CSS 变量，深浅主题自动跟随 ----
   Recharts 的 tick/contentStyle 需要真实色值，但 var() 在 SVG 属性里可用，
   在内联 style 里也由浏览器解析，因此不需要 useTheme 参与。 */
const AXIS_TICK = { fontSize: 11, fill: 'var(--text-tertiary)' }
const TOOLTIP_STYLE: React.CSSProperties = {
  background: 'var(--bg)',
  border: '1px solid var(--hairline-soft)',
  borderRadius: 12,
  boxShadow: 'var(--shadow-pop)',
  fontSize: 12.5,
  padding: '8px 12px',
}
const TOOLTIP_LABEL: React.CSSProperties = { color: 'var(--text-secondary)', marginBottom: 4 }
const TOOLTIP_ITEM: React.CSSProperties = { color: 'var(--text-primary)' }

function shiftDays(iso: string, n: number): string {
  const [y, m, d] = iso.split('-').map(Number)
  const dt = new Date(y, m - 1, d + n)
  const pad = (x: number) => (x < 10 ? '0' : '') + x
  return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}`
}

export default function Reports() {
  const toast = useToast()
  const { user, activeHotelId } = useAuth()
  const canViewInsight = user?.role === 'platform_admin' || user?.role === 'admin'
  const [insightOpen, setInsightOpen] = useState(false)
  const today = todayIso()
  const yesterday = shiftDays(today, -1)
  const [preset, setPreset] = useState<Preset>('yesterday')
  const [cFrom, setCFrom] = useState(shiftDays(today, -29))
  const [cTo, setCTo] = useState(today)
  const [applied, setApplied] = useState<{ from: string; to: string }>({ from: shiftDays(today, -29), to: today })

  const rangePicker = useDateRangePicker({
    start: cFrom,
    end: cTo,
    onStartChange: (v) => setCFrom(v),
    onEndChange: (v) => setCTo(v),
    // 选完第二个日期后直接自动应用自定义时间范围
    onComplete: (from, to) => {
      if (from <= to) {
        setApplied({ from, to })
        toast('已应用自定义时间范围')
      }
    },
    allowSameDay: true,
    startLabel: '开始日期',
    endLabel: '结束日期',
  })

  const range = (() => {
    if (preset === 'yesterday') return { from: yesterday, to: yesterday, label: `统计周期：昨天（${yesterday}）` }
    if (preset === 'today') return { from: today, to: today, label: `统计周期：今天（${today}）` }
    if (preset === '7') return { from: shiftDays(today, -6), to: today, label: '统计周期：近 7 天' }
    if (preset === 'month') {
      const [y, m] = today.split('-').map(Number)
      return { from: `${y}-${String(m).padStart(2, '0')}-01`, to: today, label: `统计周期：本月（${y}年${m}月）` }
    }
    if (preset === 'custom') return { from: applied.from, to: applied.to, label: `统计周期：${applied.from} – ${applied.to}（自定义）` }
    return { from: shiftDays(today, -29), to: today, label: '统计周期：近 30 天' }
  })()

  const overview = useQuery({
    queryKey: ['rep-overview', activeHotelId, range.from, range.to],
    queryFn: () => api.get<ReportOverview>(`/api/reports/overview?from_date=${range.from}&to_date=${range.to}`),
  })
  const summaryData = overview.data?.summary
  const chartData = (overview.data?.trends ?? []).map(x => ({ ...x, label: x.date.slice(5) }))
  const typeRowsData = overview.data?.room_types ?? []

  return (
    <>
      <PageHead
        title="经营报表"
        desc={range.label}
        actions={
          <>
            <Segmented
              value={preset}
              options={[
                { key: 'yesterday', label: '昨天' }, { key: 'today', label: '今天' },
                { key: '7', label: '近 7 天' }, { key: '30', label: '近 30 天' },
                { key: 'month', label: '本月' }, { key: 'custom', label: '自定义' },
              ]}
              onChange={(v) => setPreset(v as Preset)}
            />
            {canViewInsight && (
              <button
                type="button"
                className="btn btn-primary btn-sm insight-trigger-btn"
                onClick={() => setInsightOpen(true)}
              >
                <Sparkles size={14} />
                经营解读
              </button>
            )}
          </>
        }
      />

      {preset === 'custom' && (
        <div className="card card-pad mb-24">
          <div className="day-pick" style={{ display: 'flex', alignItems: 'flex-end', gap: 10, flexWrap: 'wrap' }}>
            <div>
              <div className="label" style={{ marginBottom: 6 }}>开始日期</div>
              <DateRangeInput ctrl={rangePicker} side="start" />
            </div>
            <div>
              <div className="label" style={{ marginBottom: 6 }}>结束日期</div>
              <DateRangeInput ctrl={rangePicker} side="end" />
            </div>
            <button
              className="btn btn-primary"
              onClick={() => {
                if (cFrom > cTo) { toast('开始日期不能晚于结束日期'); return }
                setApplied({ from: cFrom, to: cTo })
                toast('已应用自定义时间范围')
              }}
            >应用</button>
          </div>
          <DateRangePopover ctrl={rangePicker} />
        </div>
      )}

      {overview.isLoading || !summaryData ? <Spinner /> : (
        <div className="stats">
          <div className="card stat">
            <div className="stat-label">平均入住率</div>
            <div className="stat-value">{summaryData.occupancy}<span className="unit">%</span></div>
            <div className="stat-sub">范围内 {summaryData.days} 天 · {summaryData.rooms} 间客房</div>
          </div>
          <div className="card stat">
            <div className="stat-label">平均房价 ADR</div>
            <div className="stat-value">{fmtMoney(summaryData.adr)}</div>
            <div className="stat-sub">已售间夜 {summaryData.days} 天统计</div>
          </div>
          <div className="card stat">
            <div className="stat-label">每间可售房收入 RevPAR</div>
            <div className="stat-value">{fmtMoney(summaryData.revpar)}</div>
            <div className="stat-sub">可售间夜 {summaryData.days * summaryData.rooms}</div>
          </div>
          <div className="card stat">
            <div className="stat-label">期内总营收</div>
            <div className="stat-value">{fmtMoney(summaryData.revenue_total)}</div>
            <div className="stat-sub">房费 {fmtMoney(summaryData.revenue_room)} · 其他 {fmtMoney(summaryData.revenue_other)}</div>
          </div>
        </div>
      )}

      <div className="card mt-24">
        <div className="card-head">
          <div className="card-title">入住率与营收趋势</div>
          <div style={{ display: 'flex', gap: 14, alignItems: 'center', fontSize: 12.5, color: 'var(--text-secondary)', flexWrap: 'wrap' }}>
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
              <i style={{ width: 14, height: 3, borderRadius: 2, background: 'var(--accent)', display: 'inline-block' }} />
              入住率
            </span>
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
              <i style={{ width: 14, height: 3, borderRadius: 2, background: 'var(--success)', display: 'inline-block' }} />
              总营收
            </span>
          </div>
        </div>
        <div className="card-body" style={{ height: 300 }}>
          <ResponsiveContainer width="100%" height="100%">
            <LineChart data={chartData} margin={{ top: 8, right: 8, bottom: 0, left: -4 }}>
              <CartesianGrid strokeDasharray="4 5" stroke="var(--hairline-soft)" />
              <XAxis dataKey="label" tick={AXIS_TICK} interval="preserveStartEnd" />
              <YAxis
                yAxisId="occ"
                tick={AXIS_TICK}
                tickFormatter={(v: number) => `${v}%`}
                domain={[0, (dataMax: number) => Math.max(100, Math.ceil(dataMax / 10) * 10)]}
              />
              <YAxis
                yAxisId="rev"
                orientation="right"
                tick={AXIS_TICK}
                tickFormatter={(v: number) => `¥${v}`}
                domain={[0, 'auto']}
              />
              <Tooltip
                content={({ active, payload, label }) => {
                  if (!active || !payload?.length) return null
                  const row = payload[0]?.payload
                  if (!row) return null
                  return (
                    <div style={TOOLTIP_STYLE}>
                      <div style={TOOLTIP_LABEL}>{label}</div>
                      <div style={{ ...TOOLTIP_ITEM, display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 16 }}>
                        <span style={{ color: 'var(--text-secondary)' }}>
                          <i style={{ display: 'inline-block', width: 7, height: 7, borderRadius: '50%', background: 'var(--accent)', marginRight: 6, verticalAlign: 'middle' }} />
                          入住率
                        </span>
                        <b>{row.occupancy}%</b>
                      </div>
                      <div style={{ ...TOOLTIP_ITEM, display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 16, marginTop: 3 }}>
                        <span style={{ color: 'var(--text-secondary)' }}>
                          <i style={{ display: 'inline-block', width: 7, height: 7, borderRadius: '50%', background: 'var(--success)', marginRight: 6, verticalAlign: 'middle' }} />
                          总营收
                        </span>
                        <b>{fmtMoney(Number(row.revenue))}</b>
                      </div>
                      <div style={{ fontSize: 11.5, color: 'var(--text-tertiary)', marginTop: 4, paddingTop: 4, borderTop: '1px solid var(--hairline-soft)' }}>
                        房费 {fmtMoney(Number(row.revenue_room))} · 其他 {fmtMoney(Number(row.revenue_other))}
                      </div>
                    </div>
                  )
                }}
              />
              {/* 1/3 天视图数据点少，单点不画线——必须显式画点，否则图形空白 */}
              <Line
                yAxisId="occ"
                type="monotone"
                dataKey="occupancy"
                name="入住率"
                stroke="var(--accent)"
                strokeWidth={2.5}
                dot={chartData.length <= 3 ? { r: 3.5 } : false}
                activeDot={{ r: 5 }}
              />
              <Line
                yAxisId="rev"
                type="monotone"
                dataKey="revenue"
                name="总营收"
                stroke="var(--success)"
                strokeWidth={2.5}
                dot={chartData.length <= 3 ? { r: 3.5 } : false}
                activeDot={{ r: 5 }}
              />
            </LineChart>
          </ResponsiveContainer>
        </div>
      </div>

      <div className="card mt-16">
        <div className="card-head">
          <div className="card-title">房型经营对比</div>
          <div className="section-sub">{range.label.slice(5)}</div>
        </div>
        <div className="table-wrap">
          <table className="table">
            <thead>
              <tr><th>房型</th><th className="num">间数</th><th className="num">入住率</th><th className="num">平均房价</th><th className="num">营收</th></tr>
            </thead>
            <tbody>
              {typeRowsData.map(t => (
                <tr key={t.room_type_id}>
                  <td data-label="房型" className="strong">{t.name}</td>
                  <td className="num" data-label="间数">{t.rooms}</td>
                  <td className="num" data-label="入住率">{t.occupancy}%</td>
                  <td className="num" data-label="平均房价">{fmtMoney(t.adr)}</td>
                  <td className="num" data-label="营收">{fmtMoney(t.revenue)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>

      {canViewInsight && (
        <ReportInsightDrawer
          open={insightOpen}
          onClose={() => setInsightOpen(false)}
          fromDate={range.from}
          toDate={range.to}
          periodLabel={range.label}
        />
      )}

    </>
  )
}

