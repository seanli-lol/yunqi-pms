import { useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { ChartColumn, LogOut, ReceiptText, SlidersHorizontal, Users } from 'lucide-react'
import { api, type DashData, type Hotel } from '../api'
import { useAuth } from '../auth'
import { useTheme, type ThemeMode } from '../theme'
import { Badge, PageHead } from '../ui'
import { BottomSheet } from './BottomSheet'

const THEME_OPTIONS: { key: ThemeMode; label: string }[] = [
  { key: 'light', label: '浅色' },
  { key: 'dark', label: '深色' },
  { key: 'system', label: '跟随系统' },
]

export default function MorePage() {
  const nav = useNavigate()
  const { user, activeHotelId, activeHotelName, setActiveHotel, logout } = useAuth()
  const { mode, setMode } = useTheme()
  const [hotelSheetOpen, setHotelSheetOpen] = useState(false)

  const canSwitch = user?.role === 'platform_admin' || (user?.hotel_ids?.length ?? 0) > 1
  const hotels = useQuery({
    queryKey: ['hotels'],
    queryFn: () => api.get<Hotel[]>('/api/hotels'),
    enabled: canSwitch,
  })
  const dash = useQuery({
    queryKey: ['dashboard'],
    queryFn: () => api.get<DashData>('/api/dashboard'),
    enabled: !!activeHotelId,
    staleTime: 30_000,
  })

  const unpaidCount = dash.data?.unpaid_count ?? 0

  const switchHotel = (h: Hotel) => {
    setActiveHotel(h.id, h.name)
    setHotelSheetOpen(false)
    window.location.reload()
  }

  return (
    <>
      <PageHead title="更多" desc="经营模块与账号偏好" />

      <div className="card">
        <div className="list-row">
          <span className="avatar" style={{ width: 40, height: 40, fontSize: 15 }}>
            {user?.name?.charAt(0)}
          </span>
          <div className="list-main">
            <div className="list-title">
              {user?.name} <Badge color="blue">{user?.role_label}</Badge>
            </div>
            <div className="list-sub">{activeHotelName ?? '云栖酒店'}</div>
          </div>
          {canSwitch && (
            <button type="button" className="m-btn ghost" onClick={() => setHotelSheetOpen(true)}>
              切店
            </button>
          )}
        </div>
      </div>

      <div className="m-more-grid">
        <Link to="/billing" className="m-more-tile">
          <span className="m-more-ico"><ReceiptText /></span>
          <div>
            <div className="t">账务中心</div>
            <div className="d">未结账单与收款</div>
          </div>
          {unpaidCount > 0 && <span className="cnt">{unpaidCount}</span>}
        </Link>
        <Link to="/guests" className="m-more-tile">
          <span className="m-more-ico"><Users /></span>
          <div>
            <div className="t">客户档案</div>
            <div className="d">住客与入住历史</div>
          </div>
        </Link>
        <Link to="/reports" className="m-more-tile">
          <span className="m-more-ico"><ChartColumn /></span>
          <div>
            <div className="t">经营报表</div>
            <div className="d">6 档周期趋势</div>
          </div>
        </Link>
        <Link to="/settings" className="m-more-tile">
          <span className="m-more-ico"><SlidersHorizontal /></span>
          <div>
            <div className="t">系统设置</div>
            <div className="d">房型 / 渠道 / 员工</div>
          </div>
        </Link>
      </div>

      <div className="card">
        <div className="list-row">
          <div className="list-main">
            <div className="list-title">外观主题</div>
          </div>
          <div className="m-seg" role="tablist">
            {THEME_OPTIONS.map(o => (
              <button
                key={o.key}
                type="button"
                role="tab"
                aria-selected={mode === o.key}
                className={mode === o.key ? 'active' : ''}
                onClick={() => setMode(o.key)}
              >
                {o.label}
              </button>
            ))}
          </div>
        </div>
      </div>

      <button
        type="button"
        className="m-btn danger-ghost lg"
        style={{ width: '100%', marginTop: 14 }}
        onClick={() => { logout(); nav('/login') }}
      >
        <LogOut size={16} />
        退出登录
      </button>

      <BottomSheet
        open={hotelSheetOpen}
        onClose={() => setHotelSheetOpen(false)}
        title="切换门店"
        bodyStyle={{ paddingTop: 4 }}
      >
        {(hotels.data ?? []).map(h => (
          <button
            key={h.id}
            type="button"
            className="m-act-item"
            onClick={() => switchHotel(h)}
          >
            <span>{h.name}</span>
            {h.id === activeHotelId && <Badge color="blue">当前</Badge>}
          </button>
        ))}
      </BottomSheet>
    </>
  )
}
