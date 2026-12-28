import { useNavigate } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { api, fmtMoney, todayIso, type DashData, type DashRoomTypeSale } from '../api'
import { useAuth } from '../auth'
import { Badge, PageHead, Spinner, Stat } from '../ui'

function fmtSold(n: number): string {
  return Number.isInteger(n) ? String(n) : String(Number(n.toFixed(1)))
}

function OccupancyCard({
  title, dateLabel, occupancy, sold, overnight, hourly, totalRooms, roomTypes,
}: {
  title: string
  dateLabel?: string
  occupancy: number
  sold: number
  overnight: number
  hourly: number
  totalRooms: number
  roomTypes: DashRoomTypeSale[]
}) {
  return (
    <div className="card stat dash-occ-card">
      <div className="dash-occ-top">
        <div className="dash-occ-main">
          <div className="stat-label dash-occ-label">
            <span>{title}</span>
            {dateLabel && <span className="dash-occ-date">{dateLabel}</span>}
          </div>
          <div className="stat-value">
            {occupancy}<span className="unit">%</span>
          </div>
        </div>
        <div className="dash-occ-meta">
          <div>已售 <b>{fmtSold(sold)}</b> ／ 总客房 <b>{totalRooms}</b> 间</div>
          {hourly > 0 && (
            <div className="dash-occ-hourly">全日 {overnight} 间 · 钟点 {hourly} 单</div>
          )}
        </div>
      </div>
      {roomTypes.length > 0 && (
        <div className="dash-rt-grid">
          {roomTypes.map(rt => (
            <div
              key={rt.room_type_id}
              className={`dash-rt-item${rt.sold === 0 ? ' is-zero' : ''}`}
              title={
                rt.hourly > 0
                  ? `${rt.name}：全日 ${rt.overnight} 间 + 钟点 ${rt.hourly} 单（折算 0.5 间夜/单），共 ${rt.total_rooms} 间`
                  : `${rt.name}：已售 ${fmtSold(rt.sold)} 间 / 共 ${rt.total_rooms} 间`
              }
            >
              <span className="dash-rt-name">{rt.name}</span>
              <span className="dash-rt-val">
                <b>{fmtSold(rt.sold)}</b>
                <span className="dash-rt-total">/{rt.total_rooms}间</span>
                {rt.hourly > 0 && <span className="dash-rt-tag">含{rt.hourly}钟</span>}
              </span>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

export default function Dashboard() {
  const nav = useNavigate()
  const { activeHotelId, activeHotelName } = useAuth()
  const { data, isLoading } = useQuery({
    queryKey: ['dashboard', activeHotelId],
    queryFn: () => api.get<DashData>('/api/dashboard'),
    enabled: !!activeHotelId,
    refetchInterval: 30_000,
  })

  if (isLoading || !data) return <Spinner />

  const weekday = ['日', '一', '二', '三', '四', '五', '六'][new Date().getDay()]

  return (
    <>
      <PageHead
        title="仪表盘"
        desc={`${data.today_label} 星期${weekday} · ${activeHotelName || '云栖酒店'}`}
        actions={
          <>
            <button className="btn btn-ghost" onClick={() => nav('/reports')}>经营报表</button>
            <button className="btn btn-primary" onClick={() => nav('/reservations')}>新建预订</button>
          </>
        }
      />

      <div className="dash-occ-grid">
        <OccupancyCard
          title="今日入住率"
          dateLabel={data.today_label}
          occupancy={data.occupancy_today}
          sold={data.sold_today ?? data.occupied}
          overnight={data.overnight_today ?? 0}
          hourly={data.hourly_today ?? 0}
          totalRooms={data.total_rooms}
          roomTypes={data.room_type_sales_today ?? []}
        />
        <OccupancyCard
          title="昨日入住率"
          dateLabel={data.yesterday_label}
          occupancy={data.occupancy_yesterday ?? 0}
          sold={data.sold_yesterday ?? 0}
          overnight={data.overnight_yesterday ?? 0}
          hourly={data.hourly_yesterday ?? 0}
          totalRooms={data.total_rooms}
          roomTypes={data.room_type_sales_yesterday ?? []}
        />
      </div>

      <div className="stats stats-3 mt-16">
        <Stat label="今日抵店" value={data.arrivals} sub={<><b>{data.arrivals_ready}</b> 位可办理入住</>} />
        <Stat
          label="今日离店"
          value={data.departures}
          sub={
            <>
              {(data.overdue_departures ?? 0) > 0 && (
                <><b style={{ color: 'var(--warning-deep)' }}>另逾期 {data.overdue_departures}</b> 间 · </>
              )}
              <b className="down">{data.unpaid_count}</b> 笔未结清
            </>
          }
        />
        <Stat label="今日营收" value={fmtMoney(data.revenue_today)} sub={<>房费 {fmtMoney(data.revenue_room)} · 其他 {fmtMoney(data.revenue_other)}</>} />
      </div>

      <div className="grid-2 mt-16">
        <div className="card">
          <div className="card-head">
            <div className="card-title">营收概览</div>
            <a className="card-link" onClick={() => nav('/billing')} style={{ cursor: 'pointer' }}>账务明细</a>
          </div>
          <div className="card-body">
            <div className="stat-label">今日营收</div>
            <div className="stat-value" style={{ fontSize: 40 }}>{fmtMoney(data.revenue_today)}</div>
            <div className="mt-16">
              <div className="flex-between" style={{ fontSize: 13.5 }}>
                <span style={{ color: 'var(--text-secondary)' }}>房费收入</span>
                <b style={{ fontVariantNumeric: 'tabular-nums' }}>{fmtMoney(data.revenue_room)}</b>
              </div>
              <div style={{ height: 6, borderRadius: 100, background: 'var(--bg-secondary)', marginTop: 8 }}>
                <div style={{ width: `${data.revenue_today ? data.revenue_room / data.revenue_today * 100 : 0}%`, height: '100%', borderRadius: 100, background: 'var(--accent)' }} />
              </div>
            </div>
            <div className="mt-8">
              <div className="flex-between" style={{ fontSize: 13.5 }}>
                <span style={{ color: 'var(--text-secondary)' }}>其他收入</span>
                <b style={{ fontVariantNumeric: 'tabular-nums' }}>{fmtMoney(data.revenue_other)}</b>
              </div>
              <div style={{ height: 6, borderRadius: 100, background: 'var(--bg-secondary)', marginTop: 8 }}>
                <div style={{ width: `${data.revenue_today ? data.revenue_other / data.revenue_today * 100 : 0}%`, height: '100%', borderRadius: 100, background: 'var(--success)' }} />
              </div>
            </div>
          </div>
        </div>

        <div className="card">
          <div className="card-head"><div className="card-title">今日待办</div></div>
          <div className="list">
            {data.pending_confirm > 0 && (
              <a className="list-row" style={{ cursor: 'pointer' }} onClick={() => nav('/reservations', { state: { status: 'pending' } })}>
                <span className="dot dot-orange" />
                <span className="list-main">
                  <span className="list-title">{data.pending_confirm} 单预订待确认</span>
                </span>
                <span className="list-side muted">›</span>
              </a>
            )}
            {data.unpaid_count > 0 && (
              <a className="list-row" style={{ cursor: 'pointer' }} onClick={() => nav('/billing')}>
                <span className="dot dot-red" />
                <span className="list-main">
                  <span className="list-title">{data.unpaid_count} 笔账单未结清</span>
                  <span className="list-sub">应收 {fmtMoney(data.unpaid_amount)}</span>
                </span>
                <span className="list-side muted">›</span>
              </a>
            )}
            {(data.refund_count ?? 0) > 0 && (
              <a className="list-row" style={{ cursor: 'pointer' }} onClick={() => nav('/billing')}>
                <span className="dot dot-orange" />
                <span className="list-main">
                  <span className="list-title">{data.refund_count} 笔多收待退款</span>
                  <span className="list-sub">应退 {fmtMoney(data.refund_amount ?? 0)}</span>
                </span>
                <span className="list-side muted">›</span>
              </a>
            )}
            {data.maintenance_count > 0 && (
              <a className="list-row" style={{ cursor: 'pointer' }} onClick={() => nav('/rooms')}>
                <span className="dot dot-red" />
                <span className="list-main">
                  <span className="list-title">{data.maintenance_count} 间客房维修中</span>
                </span>
                <span className="list-side muted">›</span>
              </a>
            )}
          </div>
        </div>
      </div>

      <div className="grid-2 mt-16">
        <div className="card">
          <div className="card-head">
            <div className="card-title">今日抵店 <span className="muted" style={{ fontWeight: 500, fontSize: 14 }}>{data.arrivals}</span></div>
            <a className="card-link" style={{ cursor: 'pointer' }} onClick={() => nav('/front-desk')}>查看全部</a>
          </div>
          <div className="list">
            {data.arrival_items.map(x => (
              <div className="list-row" key={x.id}>
                <span className="avatar sm">{x.guest_name.charAt(0)}</span>
                <span className="list-main">
                  <span className="list-title">
                    {x.guest_name}
                    {x.vip_level && <Badge color="purple" >{x.vip_level}</Badge>}
                  </span>
                  <span className="list-sub">{x.code} · {x.room_type_name} · {x.check_in.slice(5)} – {x.check_out.slice(5)} · {fmtMoney(x.rate)}</span>
                </span>
                <span className="list-side">
                  <button className="btn btn-primary btn-sm" onClick={() => nav('/front-desk')}>办理入住</button>
                </span>
              </div>
            ))}
            {data.arrival_items.length === 0 && <div className="empty">今日暂无抵店客人</div>}
          </div>
        </div>

        <div className="card">
          <div className="card-head">
            <div className="card-title">
              今日离店 <span className="muted" style={{ fontWeight: 500, fontSize: 14 }}>{data.departures}</span>
              {(data.overdue_departures ?? 0) > 0 && (
                <span style={{ marginLeft: 8 }}><Badge color="orange">逾期 {data.overdue_departures}</Badge></span>
              )}
            </div>
            <a className="card-link" style={{ cursor: 'pointer' }} onClick={() => nav('/front-desk')}>查看全部</a>
          </div>
          <div className="list">
            {data.departure_items.map(x => (
              <div className="list-row" key={x.id}>
                <span className="avatar sm">{x.guest_name.charAt(0)}</span>
                <span className="list-main">
                  <span className="list-title">
                    {x.guest_name}
                    {x.check_out < todayIso() && <Badge color="orange">逾期</Badge>}
                  </span>
                  <span className="list-sub">{x.room_number} · {x.check_in.slice(5)} – {x.check_out.slice(5)} · {x.nights} 晚</span>
                </span>
                <span className="list-side">
                  {x.balance_due > 0
                    ? <Badge color="red">未结清 {fmtMoney(x.balance_due)}</Badge>
                    : <Badge color="gray">已结清</Badge>}
                  <button className="btn btn-ghost btn-sm" onClick={() => nav('/front-desk')}>退房结算</button>
                </span>
              </div>
            ))}
            {data.departure_items.length === 0 && <div className="empty">今日暂无预离客人</div>}
          </div>
        </div>
      </div>
    </>
  )
}
