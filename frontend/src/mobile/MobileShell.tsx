import { useEffect, useRef } from 'react'
import { NavLink, Outlet, useLocation, useNavigate } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import {
  BedDouble, BellRing, CalendarDays, Ellipsis, LayoutDashboard,
} from 'lucide-react'
import { api, type DashData, type Hotel, type HourlyOvertimeItem } from '../api'
import { useAuth } from '../auth'
import { useToast } from '../ui'
import OtaSyncListener from '../OtaSyncListener'
import { bindAndroidBackButton, exitNativeApp } from './platform'

const MORE_ROUTES = ['/more', '/billing', '/guests', '/reports', '/settings']

export default function MobileShell() {
  const loc = useLocation()
  const nav = useNavigate()
  const toast = useToast()
  const lastBackRef = useRef(0)
  const { user, activeHotelId, setActiveHotel } = useAuth()

  const canSwitch = user?.role === 'platform_admin' || (user?.hotel_ids?.length ?? 0) > 1
  const hotels = useQuery({
    queryKey: ['hotels'],
    queryFn: () => api.get<Hotel[]>('/api/hotels'),
    enabled: canSwitch,
  })
  const dash = useQuery({
    queryKey: ['dashboard', activeHotelId],
    queryFn: () => api.get<DashData>('/api/dashboard'),
    enabled: !!activeHotelId,
    staleTime: 30_000,
  })
  const overtime = useQuery({
    queryKey: ['hourly-overtime', activeHotelId],
    queryFn: () => api.get<HourlyOvertimeItem[]>('/api/reservations/overtime'),
    refetchInterval: 30_000,
    staleTime: 15_000,
    enabled: !!activeHotelId,
  })

  // 平台管理员首次登录自动选中首家酒店
  useEffect(() => {
    if (user?.role === 'platform_admin' && !activeHotelId && hotels.data?.length) {
      setActiveHotel(hotels.data[0].id, hotels.data[0].name)
    }
  }, [user, activeHotelId, hotels.data, setActiveHotel])

  // Android 硬件/手势返回键兜底：非房态首页先回 /rooms，再按两次退出 App
  useEffect(() => {
    return bindAndroidBackButton(() => {
      if (loc.pathname !== '/rooms') {
        if (MORE_ROUTES.includes(loc.pathname) && loc.pathname !== '/more') {
          nav('/more')
        } else {
          nav('/rooms')
        }
        return
      }
      const now = Date.now()
      if (now - lastBackRef.current < 2000) {
        exitNativeApp()
      } else {
        lastBackRef.current = now
        toast('再按一次返回退出云栖 PMS')
      }
    })
  }, [loc.pathname, nav, toast])

  const isRooms = loc.pathname === '/rooms'
  const isMore = MORE_ROUTES.includes(loc.pathname)
  const arrivalsReady = dash.data?.arrivals_ready ?? 0
  const pendingConfirm = dash.data?.pending_confirm ?? 0
  const unpaidCount = dash.data?.unpaid_count ?? 0
  const hasOvertime = (overtime.data?.length ?? 0) > 0

  return (
    <div className="m-app">
      <OtaSyncListener />
      <div className="m-app-body">
        {isRooms ? (
          <Outlet />
        ) : (
          <main className="m-page-scroll">
            <Outlet />
          </main>
        )}
      </div>

      <nav className="m-tabbar" aria-label="主导航">
        <NavLink to="/rooms" className={({ isActive }) => `m-tab${isActive ? ' active' : ''}`}>
          <BedDouble />
          <span>房态</span>
          {hasOvertime && <span className="t-dot" aria-label="有超时钟点房" />}
        </NavLink>
        <NavLink to="/front-desk" className={({ isActive }) => `m-tab${isActive ? ' active' : ''}`}>
          <BellRing />
          <span>前台</span>
          {arrivalsReady > 0 && <span className="t-badge">{arrivalsReady}</span>}
        </NavLink>
        <NavLink to="/reservations" className={({ isActive }) => `m-tab${isActive ? ' active' : ''}`}>
          <CalendarDays />
          <span>预订</span>
          {pendingConfirm > 0 && <span className="t-badge orange">{pendingConfirm}</span>}
        </NavLink>
        <NavLink to="/" end className={({ isActive }) => `m-tab${isActive ? ' active' : ''}`}>
          <LayoutDashboard />
          <span>仪表盘</span>
        </NavLink>
        <NavLink to="/more" className={() => `m-tab${isMore ? ' active' : ''}`}>
          <Ellipsis />
          <span>更多</span>
          {unpaidCount > 0 && <span className="t-dot" aria-label={`${unpaidCount} 笔未结`} />}
        </NavLink>
      </nav>
    </div>
  )
}
