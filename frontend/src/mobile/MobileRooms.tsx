import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  AlarmClock, Calendar, ChevronDown, ChevronRight, Clock, Filter, HelpCircle, LogOut, MoreHorizontal, X,
} from 'lucide-react'
import {
  api, addDaysIso, fmtMoney, maskPhone, md, mdt, moneyInputText, payMethodLabel, round2, todayIso,
  OP_ACTION_COLOR, OP_ACTION_LABEL, ROOM_STATUS_LABEL, usePayMethods,
  type Board, type BoardRoom, type CalBlock, type Channel, type Folio, type Hotel,
  type HourlyOvertimeItem, type OpLog, type PaidTotalBody, type RegistrationBody, type Reservation, type Room,
} from '../api'
import { useAuth } from '../auth'
import { AddPaymentDialog, CheckInDialog, EditBookingDialog, ExtendDialog } from '../dialogs'
import { GuestNameInput } from '../GuestNameInput'
import { Badge, RES_STATUS_BADGE, Spinner, useToast } from '../ui'
import { boardRoomToRoom, layoutRoomBlocks, shortRoomType, stayNights } from '../roomBoardUtils'
import { BottomSheet } from './BottomSheet'
import { hapticLight, useBackHandler } from './platform'

const BOARD_DAYS = 21

interface CellSelection {
  roomId: number
  fromCol: number
  toCol: number
}

interface BookingLine {
  room: Room
  checkIn: string
  nights: number
  totalText: string
  unitRef: number | null
}

interface MoveState {
  block: CalBlock
  fromRoom: BoardRoom
  pendingTarget: { room: BoardRoom; col: number } | null
}

function fmtShort(n: number): string {
  const v = round2(n)
  return '¥' + (Number.isInteger(v) ? String(v) : v.toFixed(2))
}

export default function MobileRooms() {
  const toast = useToast()
  const qc = useQueryClient()
  const loc = useLocation()
  const nav = useNavigate()
  const { user, activeHotelId, activeHotelName, setActiveHotel } = useAuth()

  const gridWrapRef = useRef<HTMLDivElement>(null)
  const gridCanvasRef = useRef<HTMLDivElement>(null)
  const longPressTimerRef = useRef<number>(0)
  const longPressFiredRef = useRef(false)
  const didInitialScrollRef = useRef(false)

  const [view, setView] = useState<'cal' | 'single'>('cal')
  const [singleFilter, setSingleFilter] = useState<'all' | 'vacant_clean' | 'vacant_dirty' | 'occupied'>('all')
  const [start, setStart] = useState(() => addDaysIso(todayIso(), -2))
  const [density, setDensity] = useState<5 | 7>(5)
  const [filterOpen, setFilterOpen] = useState(false)
  const [filterStatus, setFilterStatus] = useState<'all' | 'free' | 'dirty' | 'owe'>('all')
  const [filterType, setFilterType] = useState<number>(0)
  const [collapsedGroups, setCollapsedGroups] = useState<Record<number, boolean>>({})
  const [dismissedOvertime, setDismissedOvertime] = useState<Set<number>>(new Set())
  const [todayFab, setTodayFab] = useState<string | null>(null)

  // 交互状态
  const [selections, setSelections] = useState<CellSelection[]>([])
  const [bookOpen, setBookOpen] = useState(false)
  const [bookLines, setBookLines] = useState<BookingLine[]>([])
  const [moveMode, setMoveMode] = useState<MoveState | null>(null)

  // 底部抽屉状态
  const [hotelSheet, setHotelSheet] = useState(false)
  const [dateSheet, setDateSheet] = useState(false)
  const [legendSheet, setLegendSheet] = useState(false)
  const [quickRoom, setQuickRoom] = useState<BoardRoom | null>(null)
  const [detailResId, setDetailResId] = useState<number | null>(null)
  const [orderTab, setOrderTab] = useState<'detail' | 'logs'>('detail')
  const [payFoldOpen, setPayFoldOpen] = useState(true)
  const [moreActionsOpen, setMoreActionsOpen] = useState(false)
  const [depSheet, setDepSheet] = useState<{ roomNo: string; day: string; list: CalBlock[] } | null>(null)
  const [chainSheet, setChainSheet] = useState<{ roomNo: string; parts: CalBlock[] } | null>(null)

  // 二级业务弹层
  const [payAddOpen, setPayAddOpen] = useState(false)
  const [checkinRes, setCheckinRes] = useState<Reservation | null>(null)
  const [extendRes, setExtendRes] = useState<Reservation | null>(null)
  const [adjustRes, setAdjustRes] = useState<Reservation | null>(null)
  const [editInRes, setEditInRes] = useState<Reservation | null>(null)
  const [editPaidRes, setEditPaidRes] = useState<Reservation | null>(null)
  const [confirmState, setConfirmState] = useState<{
    title: string
    sub?: string
    msg: string
    dangerNote: string
    confirmText: string
    onConfirm: () => void
  } | null>(null)

  // 支持从外部深链进入指定订单详情
  useEffect(() => {
    const openId = (loc.state as { openResId?: number } | null)?.openResId
    if (openId) {
      setDetailResId(openId)
      nav(loc.pathname, { replace: true, state: null })
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [loc.state])

  // Android 返回键分层关闭：调房态 / 选格态 / 筛选条
  useBackHandler(!!moveMode, useCallback(() => setMoveMode(null), []))
  useBackHandler(selections.length > 0 && !bookOpen, useCallback(() => setSelections([]), []))
  useBackHandler(filterOpen, useCallback(() => setFilterOpen(false), []))

  const canSwitchHotel = user?.role === 'platform_admin' || (user?.hotel_ids?.length ?? 0) > 1
  const hotels = useQuery({
    queryKey: ['hotels'],
    queryFn: () => api.get<Hotel[]>('/api/hotels'),
    enabled: canSwitchHotel,
  })
  const board = useQuery({
    queryKey: ['board', start, BOARD_DAYS],
    queryFn: () => api.get<Board>(`/api/rooms/board?start=${start}&days=${BOARD_DAYS}`),
    staleTime: 10_000,
  })
  const channels = useQuery({
    queryKey: ['channels'],
    queryFn: () => api.get<Channel[]>('/api/channels'),
  })
  const overtimeQuery = useQuery({
    queryKey: ['hourly-overtime'],
    queryFn: () => api.get<HourlyOvertimeItem[]>('/api/reservations/overtime'),
    refetchInterval: 30_000,
    staleTime: 0,
    enabled: !!activeHotelId,
  })
  const pms = usePayMethods()

  const detailResQuery = useQuery({
    queryKey: ['reservation', detailResId],
    enabled: detailResId !== null,
    queryFn: () => api.get<Reservation>(`/api/reservations/${detailResId}`),
    staleTime: 0,
  })
  const detailFolioQuery = useQuery({
    queryKey: ['folio', detailResId],
    enabled: detailResId !== null,
    queryFn: () => api.get<Folio>(`/api/reservations/${detailResId}/folio`),
    staleTime: 0,
  })
  const logsQuery = useQuery({
    queryKey: ['reservation-logs', detailResId],
    enabled: detailResId !== null && orderTab === 'logs',
    queryFn: () => api.get<OpLog[]>(`/api/reservations/${detailResId}/logs`),
    staleTime: 0,
  })

  useEffect(() => {
    if (detailResId !== null) {
      setOrderTab('detail')
      setPayFoldOpen(true)
    }
  }, [detailResId])

  const invalidate = useCallback(() => {
    qc.invalidateQueries({ queryKey: ['board'] })
    qc.invalidateQueries({ queryKey: ['rooms'] })
    qc.invalidateQueries({ queryKey: ['dashboard'] })
    qc.invalidateQueries({ queryKey: ['reservation'] })
    qc.invalidateQueries({ queryKey: ['reservations'] })
    qc.invalidateQueries({ queryKey: ['folio'] })
    qc.invalidateQueries({ queryKey: ['reservation-logs'] })
    qc.invalidateQueries({ queryKey: ['hourly-overtime'] })
  }, [qc])

  /* ---------- Mutations ---------- */
  const statusMut = useMutation({
    mutationFn: (p: { room_id: number; status: string; label: string }) =>
      api.patch(`/api/rooms/${p.room_id}`, { status: p.status }),
    onSuccess: (_d, p) => { hapticLight(); toast(p.label); invalidate() },
    onError: (e: any) => toast(e.message ?? '操作失败'),
  })

  const moveMut = useMutation({
    mutationFn: (p: { id: number; body: { room_id: number; check_in?: string; check_out?: string }; label: string }) =>
      api.patch(`/api/reservations/${p.id}`, p.body),
    onSuccess: (_d, p) => { hapticLight(); toast(`已调整：${p.label}`); setMoveMode(null); invalidate() },
    onError: (e: any) => toast(e.message ?? '调整失败'),
  })

  const bookMut = useMutation({
    mutationFn: async (p: {
      guest_name: string; guest_phone: string; channel_id: number | null; notes: string
      lines: { room_id: number; check_in: string; check_out: string; rate: number; total_amount: number; nights: number; stay_type: 'normal' | 'hourly'; hours: number }[]
      deposit?: { amount: number; method: string; remark: string }
    }) => {
      const created: Reservation[] = []
      for (let i = 0; i < p.lines.length; i++) {
        const l = p.lines[i]
        try {
          const r = await api.post<Reservation>('/api/reservations', {
            guest_name: p.guest_name, guest_phone: p.guest_phone,
            room_id: l.room_id, check_in: l.check_in, check_out: l.check_out,
            channel_id: p.channel_id, notes: p.notes,
            stay_type: l.stay_type, hours: l.hours, rate: l.rate, total_amount: l.total_amount,
            ...(i === 0 && p.deposit ? {
              deposit_amount: p.deposit.amount, deposit_method: p.deposit.method, deposit_remark: p.deposit.remark,
            } : {}),
          })
          created.push(r)
        } catch (e: any) {
          const roomNo = bookLines[i]?.room.room_number ?? `第 ${i + 1} 间`
          throw Object.assign(e ?? new Error('创建失败'), {
            createdCount: created.length,
            friendly: `第 ${i + 1} 间（${roomNo}）失败：${e?.message ?? '创建失败'}${created.length ? `；前面 ${created.length} 间已成功` : ''}`,
          })
        }
      }
      return created
    },
    onSuccess: (rs) => {
      hapticLight()
      const absorbed = rs.filter(r => r.merged)
      const created = rs.filter(r => !r.merged)
      const parts: string[] = []
      if (created.length) parts.push(`已创建 ${created.length} 间预订`)
      absorbed.forEach(r => parts.push(`已并入连住订单 ${r.code}（共 ${r.nights} 晚）`))
      toast(parts.join('；'))
      setBookOpen(false)
      setSelections([])
      invalidate()
    },
    onError: (e: any) => {
      toast(e.friendly ?? e.message ?? '创建失败')
      const done = Number(e?.createdCount ?? 0)
      if (done > 0) {
        setBookLines(prev => (prev.length > done ? prev.slice(done) : []))
        if (bookLines.length <= done) setBookOpen(false)
        setSelections([])
        invalidate()
      }
    },
  })

  const resActionMut = useMutation({
    mutationFn: (p: { path: string; body?: any; label: string; keepOpen?: boolean }) =>
      api.post(`/api/reservations/${p.path}`, p.body ?? {}),
    onSuccess: (_d, p) => {
      toast(p.label)
      if (!p.keepOpen) setDetailResId(null)
      invalidate()
      qc.invalidateQueries({ queryKey: ['reservation-logs'] })
    },
    onError: (e: any) => toast(e.message ?? '操作失败'),
  })

  const checkinMut = useMutation({
    mutationFn: (p: { body: { room_id: number; amount_received: number; payment_method: string }; label: string }) =>
      api.post(`/api/reservations/${checkinRes!.id}/check-in`, p.body),
    onSuccess: (_d, p) => { toast(p.label); setCheckinRes(null); setDetailResId(null); invalidate() },
    onError: (e: any) => toast(e.message ?? '入住失败'),
  })

  const extendMut = useMutation({
    mutationFn: (p: { id: number; body: { nights: number; hours: number; rate: number; total_amount?: number } }) =>
      api.post(`/api/reservations/${p.id}/extend`, p.body),
    onSuccess: (_d, p) => {
      toast(p.body.hours > 0 ? `已延住 ${p.body.hours} 小时` : `已延住 ${p.body.nights} 晚`)
      setExtendRes(null)
      invalidate()
    },
    onError: (e: any) => toast(e.message ?? '延住失败'),
  })

  const addPayMut = useMutation({
    mutationFn: (p: { id: number; method: string; amount: number; remark: string }) =>
      api.post(`/api/reservations/${p.id}/payments`, { method: p.method, amount: p.amount, remark: p.remark }),
    onSuccess: () => {
      toast('收款成功，已计入订单账目')
      setPayAddOpen(false)
      invalidate()
      qc.invalidateQueries({ queryKey: ['reservation-logs'] })
    },
    onError: (e: any) => toast(e.message ?? '收款失败'),
  })

  const delPayMut = useMutation({
    mutationFn: (p: { rid: number; pid: number }) =>
      api.delete(`/api/reservations/${p.rid}/payments/${p.pid}`),
    onSuccess: () => {
      toast('已删除该笔收款')
      invalidate()
      qc.invalidateQueries({ queryKey: ['reservation-logs'] })
    },
    onError: (e: any) => toast(e.message ?? '删除失败'),
  })

  const adjustMut = useMutation({
    mutationFn: (p: { id: number; body: any }) => api.patch(`/api/reservations/${p.id}`, p.body),
    onSuccess: () => { toast('预订已更新'); setAdjustRes(null); invalidate() },
    onError: (e: any) => toast(e.message ?? '保存失败'),
  })

  const editInMut = useMutation({
    mutationFn: async (p: { id: number; reg: RegistrationBody; paid: PaidTotalBody }) => {
      await api.patch(`/api/reservations/${p.id}/registration`, p.reg)
      await api.patch(`/api/reservations/${p.id}/paid-total`, p.paid)
    },
    onSuccess: () => { toast('登记信息与实收已更新'); setEditInRes(null) },
    onError: (e: any) => toast(e.message ?? '保存失败'),
    onSettled: invalidate,
  })

  const editPaidMut = useMutation({
    mutationFn: (p: { id: number; body: PaidTotalBody }) =>
      api.patch(`/api/reservations/${p.id}/paid-total`, p.body),
    onSuccess: () => { toast('实收总额已更正'); setEditPaidRes(null); invalidate() },
    onError: (e: any) => toast(e.message ?? '更正失败'),
  })

  const chainMergeMut = useMutation({
    mutationFn: (ids: number[]) => api.post<Reservation>('/api/reservations/merge-chain', { ids }),
    onSuccess: (keep) => {
      toast(`已合并为一笔：共 ${keep.nights} 晚`)
      setChainSheet(null)
      invalidate()
      setDetailResId(keep.id)
    },
    onError: (e: any) => toast(e.message ?? '合并失败'),
  })

  /* ---------- 动态列宽计算 & 「回今天」检测 ---------- */
  const bd = board.data
  const allRooms = useMemo(() => (bd?.groups ?? []).flatMap(g => g.rooms), [bd])
  const roomMap = useMemo(() => new Map(allRooms.map(r => [r.id, r])), [allRooms])
  const todayCol = useMemo(() => (bd?.day_list ?? []).findIndex(d => d.is_today), [bd])

  const updateTodayFab = useCallback(() => {
    const wrap = gridWrapRef.current
    const canvas = gridCanvasRef.current
    if (!wrap || !canvas || !bd) return
    const cellW = parseFloat(canvas.style.getPropertyValue('--m-cell-w')) || 66
    const labW = parseFloat(getComputedStyle(wrap).getPropertyValue('--m-lab-w')) || 58
    const viewW = wrap.clientWidth - labW
    if (todayCol < 0) {
      setTodayFab(bd.start > todayIso() ? '← 回今天' : '回今天 →')
      return
    }
    const x = todayCol * cellW
    const sl = wrap.scrollLeft
    if (x + cellW < sl + 10) setTodayFab('← 回今天')
    else if (x > sl + viewW - 10) setTodayFab('回今天 →')
    else setTodayFab(null)
  }, [bd, todayCol])

  const syncCellWidth = useCallback(() => {
    const wrap = gridWrapRef.current
    const canvas = gridCanvasRef.current
    if (!wrap || !canvas || !bd) return
    const w = wrap.clientWidth
    if (!w) return
    const labW = parseFloat(getComputedStyle(wrap).getPropertyValue('--m-lab-w')) || 58
    const cellW = (w - labW) / density
    canvas.style.setProperty('--m-cell-w', `${cellW.toFixed(2)}px`)
    canvas.style.setProperty('--m-total-days', String(bd.day_list.length))
    updateTodayFab()
  }, [bd, density, updateTodayFab])

  const scrollToToday = useCallback((smooth: boolean) => {
    const wrap = gridWrapRef.current
    const canvas = gridCanvasRef.current
    if (!wrap || !canvas) return
    if (todayCol < 0) {
      didInitialScrollRef.current = false
      setStart(addDaysIso(todayIso(), -2))
      return
    }
    const cellW = parseFloat(canvas.style.getPropertyValue('--m-cell-w')) || 66
    const targetX = Math.max(0, (todayCol - 1) * cellW)
    wrap.scrollTo({ left: targetX, behavior: smooth ? 'smooth' : 'auto' })
  }, [todayCol])

  useEffect(() => {
    if (view !== 'cal' || !bd) return
    syncCellWidth()
    const wrap = gridWrapRef.current
    if (!wrap) return
    const ro = new ResizeObserver(syncCellWidth)
    ro.observe(wrap)
    if (!didInitialScrollRef.current) {
      didInitialScrollRef.current = true
      requestAnimationFrame(() => {
        syncCellWidth()
        scrollToToday(false)
      })
    }
    return () => ro.disconnect()
  }, [view, bd, syncCellWidth, scrollToToday])

  // 切换 5天 / 7天 密度：等 React 提交新 density 后再重算列宽并贴齐起始列（避免闭包读到旧密度）
  const prevDensityRef = useRef<5 | 7>(density)
  useEffect(() => {
    if (prevDensityRef.current === density) return
    prevDensityRef.current = density
    if (view !== 'cal' || !bd) return
    syncCellWidth()
    scrollToToday(false)
  }, [density, view, bd, syncCellWidth, scrollToToday])

  const switchDensity = (d: 5 | 7) => setDensity(d)

  /* ---------- 空白格连续点选 & 冲突检测 ---------- */
  const hasConflictInRoom = (room: BoardRoom, fromCol: number, toCol: number, excludeId?: number) => {
    return room.blocks.some(b => {
      if (b.id === excludeId || b.status === 'checked_out' || b.status === 'cancelled') return false
      const bEnd = b.col_start + b.nights - 1
      return b.col_start <= toCol && fromCol <= bEnd
    })
  }

  const onCellTap = (room: BoardRoom, col: number) => {
    if (!bd) return
    if (room.status === 'maintenance' || room.notes.includes('维修')) {
      toast(`${room.number} 维修中，暂不可操作`)
      return
    }
    if (moveMode) {
      if (moveMode.block.stay_type === 'hourly' && col !== moveMode.block.col_start) {
        toast('钟点房不可改期，请点选同一天的其他空房')
        return
      }
      const n = stayNights(moveMode.block)
      if (hasConflictInRoom(room, col, col + n - 1, moveMode.block.id)) {
        toast('目标时段存在冲突预订，请换其他空位')
        return
      }
      hapticLight()
      setMoveMode({ ...moveMode, pendingTarget: { room, col } })
      return
    }

    // 空白格点选开单
    hapticLight()
    setSelections(prev => {
      const idx = prev.findIndex(s => s.roomId === room.id)
      if (idx >= 0) {
        const cur = prev[idx]
        if (col === cur.toCol) {
          if (cur.fromCol === cur.toCol) return prev.filter((_, i) => i !== idx)
          return prev.map((s, i) => (i === idx ? { ...s, toCol: s.toCol - 1 } : s))
        }
        if (col === cur.fromCol) {
          return prev.map((s, i) => (i === idx ? { ...s, fromCol: s.fromCol + 1 } : s))
        }
        if (col > cur.toCol) {
          if (hasConflictInRoom(room, cur.fromCol, col)) {
            toast('中间日期已有预订，无法跨单连选')
            return prev
          }
          return prev.map((s, i) => (i === idx ? { ...s, toCol: col } : s))
        }
        if (col < cur.fromCol) {
          if (hasConflictInRoom(room, col, cur.toCol)) {
            toast('中间日期已有预订，无法跨单连选')
            return prev
          }
          return prev.map((s, i) => (i === idx ? { ...s, fromCol: col } : s))
        }
        return prev.filter((_, i) => i !== idx)
      }
      if (hasConflictInRoom(room, col, col)) {
        toast('该日期已有占用')
        return prev
      }
      return [...prev, { roomId: room.id, fromCol: col, toCol: col }]
    })
  }

  const openBookFromSelections = () => {
    if (!bd || !selections.length) return
    const lines: BookingLine[] = selections.map(s => {
      const rm = roomMap.get(s.roomId)!
      const n = s.toCol - s.fromCol + 1
      return {
        room: boardRoomToRoom(rm),
        checkIn: bd.day_list[s.fromCol].date,
        nights: n,
        totalText: String(round2(n * rm.base_price)),
        unitRef: null,
      }
    })
    setBookLines(lines)
    setBookOpen(true)
  }

  /* ---------- 过滤房间 ---------- */
  const today = todayIso()
  const roomMatchesFilter = (r: BoardRoom, typeId: number) => {
    if (filterType && typeId !== filterType) return false
    if (filterStatus === 'dirty') return r.status === 'vacant_dirty'
    if (filterStatus === 'free') {
      const busy = r.blocks.some(b =>
        (b.status === 'pending' || b.status === 'confirmed' || b.status === 'checked_in') && b.check_in <= today && today < b.check_out,
      )
      return r.status !== 'maintenance' && !busy
    }
    if (filterStatus === 'owe') {
      return r.blocks.some(b => (b.status === 'checked_in' || b.status === 'checked_out') && b.balance_due > 0)
    }
    return true
  }

  const activeFilterCount = (density === 7 ? 1 : 0) + (filterStatus !== 'all' ? 1 : 0) + (filterType !== 0 ? 1 : 0)
  const overtimeItems = (overtimeQuery.data ?? []).filter(x => !dismissedOvertime.has(x.reservation_id))
  const shortHotelName = (activeHotelName ?? '云栖酒店').replace(/^云栖酒店\s*·\s*/, '')
  const channelList = useMemo(() => channels.data ?? [], [channels.data])

  // 选中条汇总
  const dockSummary = useMemo(() => {
    if (!selections.length) return null
    let total = 0
    const parts = selections.map(s => {
      const rm = roomMap.get(s.roomId)
      const n = s.toCol - s.fromCol + 1
      if (rm) total += n * rm.base_price
      return `${rm?.number ?? ''}(${n}晚)`
    })
    return { total: round2(total), text: parts.join('、') }
  }, [selections, roomMap])

  const detailR = detailResQuery.data ?? null
  const detailFolio = detailFolioQuery.data ?? null

  if (board.isLoading) {
    return (
      <div className="m-rooms-page">
        <Spinner />
      </div>
    )
  }
  if (board.isError || !bd) {
    return (
      <div className="m-rooms-page" style={{ padding: 24, textAlign: 'center', justifyContent: 'center' }}>
        <p className="hint warn" style={{ marginBottom: 14 }}>
          房态盘加载失败：{(board.error as any)?.message ?? '请检查网络后重试'}
        </p>
        <button type="button" className="m-btn primary" onClick={() => void board.refetch()}>
          重新加载
        </button>
      </div>
    )
  }

  const firstMonth = `${Number(bd.day_list[0].date.split('-')[1])}月`

  return (
    <div className="m-rooms-page">
      {/* 44dp 极简顶条 */}
      <header className="m-topbar">
        {canSwitchHotel ? (
          <button type="button" className="m-hotel-btn" onClick={() => setHotelSheet(true)}>
            <span>{shortHotelName}</span>
            <ChevronDown />
          </button>
        ) : (
          <span className="m-hotel-static">{shortHotelName}</span>
        )}

        <div className="m-seg" role="tablist" aria-label="房态视图">
          <button type="button" className={view === 'cal' ? 'active' : ''} onClick={() => setView('cal')}>日历</button>
          <button type="button" className={view === 'single' ? 'active' : ''} onClick={() => setView('single')}>单日</button>
        </div>

        <div className="m-top-actions">
          <button type="button" className="m-icon-btn" aria-label="跳转日期" onClick={() => setDateSheet(true)}>
            <Calendar />
          </button>
          <button
            type="button"
            className={`m-icon-btn${filterOpen ? ' active' : ''}`}
            aria-label="筛选与视图密度"
            onClick={() => setFilterOpen(v => !v)}
          >
            <Filter />
            {activeFilterCount > 0 && <span className="dot-ind" />}
          </button>
          <button type="button" className="m-icon-btn" aria-label="图例说明" onClick={() => setLegendSheet(true)}>
            <HelpCircle />
          </button>
        </div>
      </header>

      {/* 钟点房超时顶部警报条 */}
      {overtimeItems.length > 0 && !moveMode && (
        <div className="m-overtime-bar" role="alert">
          <button
            type="button"
            className="m-overtime-main"
            onClick={() => setDetailResId(overtimeItems[0].reservation_id)}
          >
            <span className="ot-pulse" />
            <span className="ot-txt">
              {overtimeItems[0].room_number} {overtimeItems[0].guest_name} 钟点房已超时 {overtimeItems[0].overtime_minutes} 分
              {overtimeItems.length > 1 ? ` · 等 ${overtimeItems.length} 间` : ' · 点击处理'}
            </span>
            <ChevronRight size={14} />
          </button>
          <button
            type="button"
            className="ot-x"
            aria-label="暂时关闭"
            onClick={() => setDismissedOvertime(new Set((overtimeQuery.data ?? []).map(x => x.reservation_id)))}
          >
            <X size={14} />
          </button>
        </div>
      )}

      {/* 调房目标选择态引导条 */}
      {moveMode && (
        <div className="m-move-bar">
          <span className="txt">
            调房中：<b>{moveMode.fromRoom.number} {moveMode.block.guest_name}</b>
            （{moveMode.block.stay_type === 'hourly' ? '钟点仅可换房' : `${stayNights(moveMode.block)}晚`}）· 点选目标空位
          </span>
          <button type="button" className="exit-btn" onClick={() => setMoveMode(null)}>退出</button>
        </div>
      )}

      {/* 可折叠筛选与列宽密度条 */}
      {filterOpen && view === 'cal' && (
        <div className="m-filter-panel">
          <div className="m-chip-scroll">
            <span className="m-chip-label">视图</span>
            <button type="button" className={`m-chip accent${density === 5 ? ' active' : ''}`} onClick={() => switchDensity(5)}>5天标准</button>
            <button type="button" className={`m-chip accent${density === 7 ? ' active' : ''}`} onClick={() => switchDensity(7)}>7天紧凑</button>
            <span className="m-chip-sep" />
            {([['all', '全部'], ['free', '今日空房'], ['dirty', '脏房'], ['owe', '欠款']] as const).map(([k, lbl]) => (
              <button
                key={k}
                type="button"
                className={`m-chip${filterStatus === k ? ' active' : ''}`}
                onClick={() => setFilterStatus(k)}
              >
                {lbl}
              </button>
            ))}
          </div>
          <div className="m-chip-scroll">
            <span className="m-chip-label">房型</span>
            <button type="button" className={`m-chip${filterType === 0 ? ' active' : ''}`} onClick={() => setFilterType(0)}>全部房型</button>
            {bd.groups.map(g => (
              <button
                key={g.room_type_id}
                type="button"
                className={`m-chip${filterType === g.room_type_id ? ' active' : ''}`}
                onClick={() => setFilterType(g.room_type_id)}
              >
                {g.name}
              </button>
            ))}
          </div>
        </div>
      )}

      {/* ==================== 多日房态网格 ==================== */}
      {view === 'cal' ? (
        <div className="m-cal-stage">
          <div
            className={`m-grid-wrap${density === 7 ? ' compact' : ''}`}
            ref={gridWrapRef}
            onScroll={updateTodayFab}
          >
            <div className="m-grid-canvas" ref={gridCanvasRef}>
              {/* 冻结表头（日期行 + 余房行） */}
              <div className="m-grid-head">
                <div className="m-head-days">
                  <div className="m-corner">
                    <span className="mo">{firstMonth}</span>
                    <span className="cnt">{allRooms.length}间</span>
                  </div>
                  {bd.day_list.map(d => {
                    const wknd = d.weekday === '五' || d.weekday === '六'
                    return (
                      <div key={d.date} className={`m-day-h${d.is_today ? ' today' : ''}${wknd ? ' wknd' : ''}`}>
                        <span className="dt">{d.is_today ? '今' : md(d.date)}</span>
                        <span className="wk">{d.weekday}</span>
                      </div>
                    )
                  })}
                </div>
                <div className="m-head-remain">
                  <div className="m-corner">余房</div>
                  {bd.remain.map((n, i) => {
                    const isToday = bd.day_list[i]?.is_today
                    return (
                      <div
                        key={i}
                        className={`m-rem-c${isToday ? ' today' : ''}${n === 0 ? ' full' : n <= 3 ? ' low' : ''}`}
                      >
                        {n === 0 ? '满' : <b>{n}</b>}
                      </div>
                    )
                  })}
                </div>
              </div>

              {/* 分组与房间行 */}
              {bd.groups.map(g => {
                const tRooms = g.rooms.filter(r => roomMatchesFilter(r, g.room_type_id))
                if (!tRooms.length) return null
                const collapsed = !!collapsedGroups[g.room_type_id]
                return (
                  <div key={g.room_type_id}>
                    <div className={`m-group-row${collapsed ? ' collapsed' : ''}`}>
                      <button
                        type="button"
                        className="m-group-btn"
                        onClick={() => setCollapsedGroups(prev => ({ ...prev, [g.room_type_id]: !prev[g.room_type_id] }))}
                      >
                        <span className="chev">▾</span>
                        {g.name} · {tRooms[0]?.floor}F <span className="g-cnt">{tRooms.length}间</span>
                      </button>
                    </div>
                    {!collapsed && tRooms.map(room => {
                      const layout = layoutRoomBlocks(room.blocks)
                      const isMaint = room.status === 'maintenance' || room.notes.includes('维修')
                      const isDirty = room.status === 'vacant_dirty'
                      const sel = selections.find(s => s.roomId === room.id)
                      return (
                        <div
                          key={room.id}
                          className={`m-room-row${isMaint ? ' is-maint' : ''}${moveMode && isMaint ? ' move-blocked' : ''}`}
                        >
                          {/* 左侧 58px 冻结房号柱 */}
                          <button
                            type="button"
                            className={`m-room-lab${isDirty ? ' dirty' : isMaint ? ' maint' : ''}`}
                            onPointerDown={() => {
                              longPressFiredRef.current = false
                              if (room.status === 'occupied') return
                              window.clearTimeout(longPressTimerRef.current)
                              longPressTimerRef.current = window.setTimeout(() => {
                                longPressFiredRef.current = true
                                const nextSt = (room.status === 'vacant_dirty' || room.status === 'maintenance')
                                  ? 'vacant_clean' : 'vacant_dirty'
                                statusMut.mutate({
                                  room_id: room.id,
                                  status: nextSt,
                                  label: `${room.number} 已快速设为${nextSt === 'vacant_clean' ? '净房' : '脏房'}`,
                                })
                              }, 380)
                            }}
                            onPointerMove={() => window.clearTimeout(longPressTimerRef.current)}
                            onPointerUp={() => window.clearTimeout(longPressTimerRef.current)}
                            onPointerLeave={() => window.clearTimeout(longPressTimerRef.current)}
                            onPointerCancel={() => window.clearTimeout(longPressTimerRef.current)}
                            onClick={() => {
                              if (longPressFiredRef.current) return
                              setQuickRoom(room)
                            }}
                          >
                            <span className="rn">{room.number}</span>
                            <span className="rs">{isDirty ? '脏' : isMaint ? '修' : shortRoomType(room.room_type_name)}</span>
                          </button>

                          {/* 右侧日期轨道 */}
                          <div className="m-room-track">
                            {bd.day_list.map((d, col) => {
                              const disallowed = !!moveMode && moveMode.block.stay_type === 'hourly' && col !== moveMode.block.col_start
                              return (
                                <div
                                  key={d.date}
                                  className={`m-cell${d.is_today ? ' today' : ''}${disallowed ? ' move-disallowed' : ''}`}
                                  onClick={() => onCellTap(room, col)}
                                />
                              )
                            })}

                            {/* 空白格连选高亮 */}
                            {sel && (
                              <div
                                className="m-sel-block"
                                style={{
                                  left: `calc(${sel.fromCol} * var(--m-cell-w) + 2px)`,
                                  width: `calc(${sel.toCol - sel.fromCol + 1} * var(--m-cell-w) - 4px)`,
                                }}
                              >
                                <span>{sel.toCol - sel.fromCol + 1}晚</span>
                                <span className="sub">{fmtShort((sel.toCol - sel.fromCol + 1) * room.base_price)}</span>
                              </div>
                            )}

                            {/* 调房目标预览 */}
                            {moveMode?.pendingTarget && moveMode.pendingTarget.room.id === room.id && (
                              <div
                                className="m-move-preview"
                                style={{
                                  left: `calc(${moveMode.pendingTarget.col} * var(--m-cell-w) + 2px)`,
                                  width: `calc(${Math.min(stayNights(moveMode.block), bd.day_list.length - moveMode.pendingTarget.col)} * var(--m-cell-w) - 4px)`,
                                }}
                              >
                                调至此
                              </div>
                            )}

                            {isMaint ? (
                              <div className="m-maint-bar">维修{room.notes ? ` · ${room.notes}` : ''}</div>
                            ) : (
                              <>
                                {layout.lanes.map(({ b, span, lane }) => {
                                  const cls = b.status === 'checked_in' ? 'stay' : b.status === 'checked_out' ? 'past' : 'future'
                                  const hourly = b.stay_type === 'hourly'
                                  const hourlyLive = hourly && b.status !== 'checked_out'
                                  const overtime = hourlyLive && (b.overtime_minutes ?? 0) > 0
                                  const hasOwe = (b.status === 'checked_in' || b.status === 'checked_out') && b.balance_due > 0
                                  const hasOver = b.paid_total > b.items_total
                                  const hasBadge = hasOwe || hasOver
                                  const chained = !!b.chain?.length
                                  const inlineBadge = span === 1 && hourlyLive && hasBadge && lane === 0

                                  const leftExpr = `calc(${b.col_start} * var(--m-cell-w) + 2px)`
                                  const widthExpr = b.truncated && b.stub_cut
                                    ? `calc(${span} * var(--m-cell-w) - var(--m-cell-w) * 0.67 - 2px)`
                                    : `calc(${span} * var(--m-cell-w) - 4px)`

                                  const chShort = (b.channel_name || '直客').slice(0, 2)
                                  const totalChainNights = chained ? b.chain!.reduce((s, p) => s + stayNights(p), 0) : stayNights(b)
                                  const sub = hourlyLive
                                    ? (span >= 2 ? `${chShort}·${b.hours ?? 0}h` : `${b.hours ?? 0}h`)
                                    : (span >= 2 ? `${chShort} · ${totalChainNights}晚` : chShort)

                                  return (
                                    <div
                                      key={b.id}
                                      className={`m-block ${cls}${hourlyLive ? ' hourly' : ''}${overtime ? ' overtime' : ''}${hasBadge && !inlineBadge ? ' has-badge' : ''}${inlineBadge ? ' has-inline-badge' : ''}${lane ? ` lane-${lane}` : ''}${span === 1 ? ' span-1' : ''}${moveMode?.block.id === b.id ? ' is-moving-src' : ''}`}
                                      style={{ left: leftExpr, width: widthExpr, ['--src' as any]: b.channel_color }}
                                      onPointerDown={() => {
                                        longPressFiredRef.current = false
                                        if (b.status === 'checked_out' || chained || moveMode) return
                                        window.clearTimeout(longPressTimerRef.current)
                                        longPressTimerRef.current = window.setTimeout(() => {
                                          longPressFiredRef.current = true
                                          hapticLight()
                                          setSelections([])
                                          setMoveMode({ block: b, fromRoom: room, pendingTarget: null })
                                        }, 450)
                                      }}
                                      onPointerMove={() => window.clearTimeout(longPressTimerRef.current)}
                                      onPointerUp={() => window.clearTimeout(longPressTimerRef.current)}
                                      onPointerCancel={() => window.clearTimeout(longPressTimerRef.current)}
                                      onClick={(e) => {
                                        e.stopPropagation()
                                        if (longPressFiredRef.current) return
                                        if (moveMode) { toast('请点选目标空白格，或点右上角退出调房'); return }
                                        if (selections.length) { toast('正在选房开单，请点空白格继续选或点下方清空'); return }
                                        if (chained) {
                                          setChainSheet({ roomNo: room.number, parts: b.chain! })
                                        } else {
                                          setDetailResId(b.id)
                                        }
                                      }}
                                    >
                                      <div className="m-block-txt">
                                        <span className="g">{b.guest_name}</span>
                                        <span className="s">
                                          {sub}
                                          {inlineBadge && (hasOwe
                                            ? <span className="badge-inline m-owe">欠</span>
                                            : <span className="badge-inline m-over">超</span>)}
                                        </span>
                                      </div>
                                      {hourlyLive && (
                                        <span className="m-hour">
                                          {overtime ? <AlarmClock /> : <Clock />}
                                        </span>
                                      )}
                                      {!inlineBadge && hasOwe && <span className="badge-mini m-owe">欠</span>}
                                      {!inlineBadge && !hasOwe && hasOver && <span className="badge-mini m-over">超</span>}
                                      {chained && <span className="chain-pill">×{b.chain!.length}</span>}
                                    </div>
                                  )
                                })}

                                {/* 当日退房角标 */}
                                {layout.deps.map(({ col, list }) => {
                                  const hasBlock = layout.lanes.some(({ b, span }) => b.col_start <= col && col < b.col_start + span)
                                  return (
                                    <button
                                      key={`dep-${col}`}
                                      type="button"
                                      className={`m-dep${hasBlock ? ' yield' : ''}`}
                                      style={{ left: `calc(${col + 1} * var(--m-cell-w) - ${hasBlock ? 21 : 24}px)` }}
                                      aria-label={`${md(bd.day_list[col]?.date ?? '')} 已退 ${list.length} 笔`}
                                      onClick={(e) => {
                                        e.stopPropagation()
                                        if (list.length === 1) { setDetailResId(list[0].id); return }
                                        setDepSheet({ roomNo: room.number, day: md(bd.day_list[col]?.date ?? ''), list })
                                      }}
                                    >
                                      <LogOut />
                                    </button>
                                  )
                                })}
                              </>
                            )}
                          </div>
                        </div>
                      )
                    })}
                  </div>
                )
              })}
            </div>
          </div>

          {/* 浮现式「回今天」药丸 */}
          {todayFab && (
            <button
              type="button"
              className={`m-today-fab${selections.length > 0 || moveMode?.pendingTarget ? ' lifted' : ''}`}
              onClick={() => scrollToToday(true)}
            >
              {todayFab}
            </button>
          )}

          {/* 底部悬浮开单托盘 */}
          {selections.length > 0 && dockSummary && !moveMode && (
            <div className="m-floating-dock">
              <div className="m-dock-info">
                <div className="m-dock-title">已选 {selections.length} 间 · 预计 {fmtShort(dockSummary.total)}</div>
                <div className="m-dock-sub">{dockSummary.text} · 可继续点邻日连晚或跨房加间</div>
              </div>
              <button type="button" className="m-dock-clear" onClick={() => setSelections([])}>清空</button>
              <button type="button" className="m-dock-go" onClick={openBookFromSelections}>去预订 ({selections.length})</button>
            </div>
          )}

          {/* 调房二次确认浮条 */}
          {moveMode?.pendingTarget && (
            <div className="m-floating-dock">
              <div className="m-dock-info">
                <div className="m-dock-title">
                  {moveMode.fromRoom.number} → {moveMode.pendingTarget.room.number}（{moveMode.block.guest_name}）
                </div>
                <div className="m-dock-sub">
                  {md(bd.day_list[moveMode.pendingTarget.col].date)} – {md(addDaysIso(bd.day_list[moveMode.pendingTarget.col].date, stayNights(moveMode.block)))} · {moveMode.block.stay_type === 'hourly' ? `钟点 ${moveMode.block.hours ?? 0} 小时` : `${stayNights(moveMode.block)} 晚`}
                </div>
              </div>
              <button
                type="button"
                className="m-dock-clear"
                onClick={() => setMoveMode({ ...moveMode, pendingTarget: null })}
              >
                重选
              </button>
              <button
                type="button"
                className="m-dock-go"
                disabled={moveMut.isPending}
                onClick={() => {
                  const pt = moveMode.pendingTarget!
                  if (moveMode.block.stay_type === 'hourly') {
                    // 钟点房仅换房：不提交 check_in / check_out，避免触发后端改期拦截
                    moveMut.mutate({
                      id: moveMode.block.id,
                      body: { room_id: pt.room.id },
                      label: `${moveMode.block.guest_name} → ${pt.room.number}（钟点 ${moveMode.block.hours ?? 0} 小时）`,
                    })
                    return
                  }
                  const n = stayNights(moveMode.block)
                  const newIn = bd.day_list[pt.col].date
                  const newOut = addDaysIso(newIn, n)
                  moveMut.mutate({
                    id: moveMode.block.id,
                    body: { room_id: pt.room.id, check_in: newIn, check_out: newOut },
                    label: `${moveMode.block.guest_name} → ${pt.room.number}（${md(newIn)}）`,
                  })
                }}
              >
                确认调整
              </button>
            </div>
          )}
        </div>
      ) : (
        /* ==================== 单日楼层房卡视图 ==================== */
        <div className="m-single-wrap">
          <div className="m-status-pills">
            {([
              ['all', `全部 ${allRooms.length}`, ''],
              ['vacant_clean', `空净 ${allRooms.filter(r => r.status === 'vacant_clean').length}`, 'var(--success)'],
              ['vacant_dirty', `空脏 ${allRooms.filter(r => r.status === 'vacant_dirty').length}`, 'var(--dirty)'],
              ['occupied', `在住 ${allRooms.filter(r => r.status === 'occupied').length}`, 'var(--accent)'],
            ] as const).map(([k, lbl, dot]) => (
              <button
                key={k}
                type="button"
                className={`m-sp${singleFilter === k ? ' active' : ''}`}
                onClick={() => setSingleFilter(k)}
              >
                {dot && <i style={{ background: dot }} />}
                {lbl}
              </button>
            ))}
          </div>

          {Array.from(new Set(allRooms.map(r => r.floor))).sort((a, b) => a - b).map(fl => {
            const list = allRooms.filter(r => r.floor === fl && (singleFilter === 'all' || r.status === singleFilter))
            if (!list.length) return null
            const occ = list.filter(r => r.status === 'occupied').length
            const cln = list.filter(r => r.status === 'vacant_clean').length
            return (
              <div key={fl} className="m-floor-sec">
                <div className="m-floor-hd">
                  <b>{fl}F</b>
                  <span>{occ} 住 · {cln} 净</span>
                </div>
                <div className="m-room-cards">
                  {list.map(rm => {
                    const cur = rm.blocks.find(b => b.status === 'checked_in')
                    const isOt = !!cur && cur.stay_type === 'hourly' && (cur.overtime_minutes ?? 0) > 0
                    const owe = !!cur && cur.balance_due > 0
                    const cls = isOt ? 'maint' : rm.status === 'occupied' ? 'occupied' : rm.status === 'vacant_dirty' ? 'dirty' : rm.status === 'maintenance' ? 'maint' : 'clean'
                    const meta = cur
                      ? `${cur.guest_name} · ${cur.stay_type === 'hourly' ? `${cur.hours ?? 0}h` : `${md(cur.check_out)}离`}`
                      : rm.status === 'vacant_dirty' ? '待清洁' : rm.status === 'maintenance' ? '维修' : '可售'
                    return (
                      <button
                        key={rm.id}
                        type="button"
                        className={`m-rcard ${cls}`}
                        onClick={() => {
                          if (cur) setDetailResId(cur.id)
                          else setQuickRoom(rm)
                        }}
                      >
                        <div className="top">
                          <span className="no">{rm.number}</span>
                          {isOt ? <span className="owe-dot">超时</span>
                            : owe ? <span className="owe-dot">欠</span>
                            : <span className="tp">{shortRoomType(rm.room_type_name)}</span>}
                        </div>
                        <span className="meta">{meta}</span>
                      </button>
                    )
                  })}
                </div>
              </div>
            )
          })}
        </div>
      )}

      {/* ==================== 房间快捷操作卡 BottomSheet ==================== */}
      <BottomSheet
        open={quickRoom !== null}
        onClose={() => setQuickRoom(null)}
        title={quickRoom ? `${quickRoom.number} · ${quickRoom.room_type_name}` : ''}
        sub={quickRoom ? `${quickRoom.floor}F · 基准价 ${fmtShort(quickRoom.base_price)}/晚` : ''}
        headExtra={quickRoom ? (
          <Badge color={quickRoom.status === 'vacant_clean' ? 'green' : quickRoom.status === 'vacant_dirty' ? 'red' : quickRoom.status === 'occupied' ? 'blue' : 'red'}>
            {ROOM_STATUS_LABEL[quickRoom.status] ?? quickRoom.status}
          </Badge>
        ) : undefined}
      >
        {quickRoom && (
          <div className="m-rq-grid">
            {quickRoom.status === 'vacant_dirty' && (
              <button
                type="button"
                className="m-rq-btn clean"
                onClick={() => {
                  statusMut.mutate({ room_id: quickRoom.id, status: 'vacant_clean', label: `${quickRoom.number} 已设为净房` })
                  setQuickRoom(null)
                }}
              >
                ✓ 一键设为净房
              </button>
            )}
            {quickRoom.status === 'vacant_clean' && (
              <button
                type="button"
                className="m-rq-btn dirty"
                onClick={() => {
                  statusMut.mutate({ room_id: quickRoom.id, status: 'vacant_dirty', label: `${quickRoom.number} 已设为脏房` })
                  setQuickRoom(null)
                }}
              >
                设为脏房
              </button>
            )}
            {quickRoom.status === 'maintenance' && (
              <button
                type="button"
                className="m-rq-btn clean"
                onClick={() => {
                  statusMut.mutate({ room_id: quickRoom.id, status: 'vacant_clean', label: `${quickRoom.number} 维修完成，转为空净` })
                  setQuickRoom(null)
                }}
              >
                完成维修转净
              </button>
            )}
            {quickRoom.status === 'occupied' && (
              <button
                type="button"
                className="m-rq-btn"
                onClick={() => {
                  const occ = quickRoom.blocks.find(b => b.status === 'checked_in')
                  setQuickRoom(null)
                  if (occ) setDetailResId(occ.id)
                  else toast('当前无在住订单')
                }}
              >
                查看在住订单
              </button>
            )}
            {quickRoom.status !== 'maintenance' && (
              <button
                type="button"
                className="m-rq-btn primary"
                onClick={() => {
                  const r = quickRoom
                  setQuickRoom(null)
                  setBookLines([{
                    room: boardRoomToRoom(r),
                    checkIn: todayIso(),
                    nights: 1,
                    totalText: String(round2(r.base_price)),
                    unitRef: null,
                  }])
                  setBookOpen(true)
                }}
              >
                ＋ 从此房开单
              </button>
            )}
          </div>
        )}
      </BottomSheet>

      {/* ==================== 订单详情 BottomSheet ==================== */}
      <BottomSheet
        open={detailResId !== null}
        onClose={() => setDetailResId(null)}
        head={
          <div className="m-sheet-hd">
            <div className="m-od-tabs" role="tablist">
              <button type="button" className={orderTab === 'detail' ? 'active' : ''} onClick={() => setOrderTab('detail')}>订单详情</button>
              <button type="button" className={orderTab === 'logs' ? 'active' : ''} onClick={() => setOrderTab('logs')}>操作日志</button>
            </div>
            <button type="button" className="m-sheet-x" aria-label="关闭" onClick={() => setDetailResId(null)}>
              <X size={16} strokeWidth={2.2} />
            </button>
          </div>
        }
        foot={detailR ? (
          <>
            <button type="button" className="m-btn ghost" aria-label="更多操作" onClick={() => setMoreActionsOpen(true)}>
              <MoreHorizontal size={17} />
            </button>
            {(detailR.status === 'pending' || detailR.status === 'confirmed') && detailR.check_in <= todayIso() && (
              <button
                type="button"
                className="m-act-item"
                onClick={() => {
                  setMoreActionsOpen(false)
                  const paid = detailFolio?.total_paid ?? detailR.paid_total ?? 0
                  setConfirmState({
                    title: '标记未到店',
                    sub: `${detailR.guest_name} · ${detailR.code}`,
                    msg: `确定将该预订标记为「未到店」吗？${paid > 0 ? `（已收款 ${fmtMoney(paid)} 将保留）` : ''}`,
                    dangerNote: '标记后将释放所占房号且不计入经营报表；已收款项原样保留。',
                    confirmText: '确认未到店',
                    onConfirm: () => resActionMut.mutate({ path: `${detailR.id}/no-show`, label: '已标记未到店，房间已释放' }),
                  })
                }}
              >
                <span>标记未到店</span>
                <span className="hint">释放房间，已收款保留</span>
              </button>
            )}
            {(detailR.status === 'pending' || detailR.status === 'confirmed') && (
              <>
                {detailR.status === 'pending' ? (
                  <button
                    type="button"
                    className="m-btn ghost grow"
                    onClick={() => resActionMut.mutate({ path: `${detailR.id}/confirm`, label: '预订已确认', keepOpen: true })}
                  >
                    确认预订
                  </button>
                ) : (
                  <button
                    type="button"
                    className="m-btn ghost grow"
                    onClick={() => { setAdjustRes(detailR); setDetailResId(null) }}
                  >
                    编辑预订
                  </button>
                )}
                {detailR.check_in <= todayIso() ? (
                  <button
                    type="button"
                    className="m-btn primary grow"
                    onClick={() => { setCheckinRes(detailR); setDetailResId(null) }}
                  >
                    办理入住
                  </button>
                ) : (
                  <button type="button" className="m-btn ghost grow" disabled>未来抵店</button>
                )}
              </>
            )}
            {detailR.status === 'checked_in' && (
              <>
                <button
                  type="button"
                  className="m-btn ghost grow"
                  onClick={() => { setExtendRes(detailR); setDetailResId(null) }}
                >
                  延住
                </button>
                <button
                  type="button"
                  className="m-btn primary grow"
                  onClick={() => {
                    api.post(`/api/reservations/${detailR.id}/check-out`, { force: false, payments: [] })
                      .then(() => { toast('退房完成，房态转空脏'); setDetailResId(null); invalidate() })
                      .catch((e: any) => {
                        if (e.status === 409) {
                          const bal = e.data?.detail?.balance_due ?? 0
                          const refund = e.data?.detail?.refund_due ?? 0
                          setConfirmState({
                            title: refund > 0 ? '多收待退强制退房' : '未结清强制退房',
                            sub: `${detailR.guest_name} · ${detailR.code}`,
                            msg: refund > 0
                              ? `存在多收应退款 ${fmtMoney(refund)}，确定强制退房吗？`
                              : `存在未结清账款 ${fmtMoney(bal)}，确定强制退房吗？`,
                            dangerNote: refund > 0
                              ? '建议先「编辑登记与实收」冲减多收款后再退房；强制退房后该笔将计入待退款统计，房态转空脏。'
                              : '强制退房后未结清金额转挂账，可稍后补收；退房后房态转空脏。',
                            confirmText: '强制退房',
                            onConfirm: () => {
                              api.post(`/api/reservations/${detailR.id}/check-out`, { force: true })
                                .then(() => { toast('已强制退房，房态转空脏'); setDetailResId(null); invalidate() })
                                .catch((err: any) => toast(err.message ?? '操作失败'))
                            },
                          })
                        } else {
                          toast(e.message ?? '退房失败')
                        }
                      })
                  }}
                >
                  办理退房
                </button>
              </>
            )}
            {detailR.status === 'checked_out' && (
              <>
                <button
                  type="button"
                  className="m-btn ghost grow"
                  onClick={() => { setEditPaidRes(detailR); setDetailResId(null) }}
                >
                  更正实收
                </button>
                {detailR.room_id && detailR.room_status === 'vacant_dirty' && (
                  <button
                    type="button"
                    className="m-btn primary grow"
                    onClick={() => {
                      statusMut.mutate({ room_id: detailR.room_id!, status: 'vacant_clean', label: `${detailR.room_number} 已转为净房` })
                      setDetailResId(null)
                    }}
                  >
                    转为净房
                  </button>
                )}
              </>
            )}
          </>
        ) : undefined}
      >
        {detailR && orderTab === 'detail' && detailFolio ? (
          <>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
              <span style={{ fontSize: 18, fontWeight: 700 }}>{detailR.guest_name}</span>
              <span style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
                {detailR.channel_name && (
                  <span className="badge badge-gray">
                    {detailR.channel_color && <span className="dot" style={{ background: detailR.channel_color }} />}
                    {detailR.channel_name}
                  </span>
                )}
                <Badge color={RES_STATUS_BADGE[detailR.status]?.color ?? 'gray'}>
                  {RES_STATUS_BADGE[detailR.status]?.label ?? detailR.status}
                </Badge>
              </span>
            </div>

            <div className="m-od-money3">
              <div>
                <span className="lab">订单金额</span>
                <span className="val accent">{fmtMoney(detailFolio.total_charge)}</span>
              </div>
              <div>
                <span className="lab">已付金额</span>
                <span className="val ok">{fmtMoney(detailFolio.total_paid)}</span>
              </div>
              <div>
                <span className="lab">{detailFolio.total_paid > detailFolio.total_charge ? '多收待退' : '还需付款'}</span>
                <span className={`val${detailFolio.balance_due > 0 ? ' danger' : ''}`}>
                  {fmtMoney(detailFolio.total_paid > detailFolio.total_charge
                    ? round2(detailFolio.total_paid - detailFolio.total_charge)
                    : Math.max(0, detailFolio.balance_due))}
                </span>
              </div>
            </div>

            <div className="m-od-room-box">
              <div className="m-od-room-top">
                <span>{detailR.room_type_name} - {detailR.room_number ?? '未分配'}</span>
                <span>{fmtMoney(detailFolio.items.filter(x => x.category === 'room_charge').reduce((s, x) => s + x.amount, 0))}</span>
              </div>
              <div className="m-od-room-sub">
                {md(detailR.check_in)} – {md(detailR.check_out)} · {detailR.stay_type === 'hourly' ? `钟点 ${detailR.hours} 小时` : `共 ${detailR.nights} 晚`}
                {detailR.guest_phone ? ` · ${maskPhone(detailR.guest_phone)}` : ''}
                {detailR.status === 'checked_out' && detailR.actual_check_out && detailR.actual_check_out < detailR.check_out && (
                  <div>实住至 {md(detailR.actual_check_out)}（提前退房，尾段已放出续售）</div>
                )}
              </div>
            </div>

            {detailFolio.items.some(x => x.category !== 'room_charge') && (
              <div className="m-od-fold">
                <div className="m-od-fold-hd">
                  <span>其他消费 · {fmtMoney(detailFolio.items.filter(x => x.category !== 'room_charge').reduce((s, x) => s + x.amount, 0))}</span>
                </div>
                {detailFolio.items.filter(x => x.category !== 'room_charge').map(item => (
                  <div key={item.id} className="m-od-pay-row">
                    <div className="m">
                      <b>{item.description}</b>
                      <small>{mdt(item.created_at)}</small>
                    </div>
                    <span className="amt">{fmtMoney(item.amount)}</span>
                  </div>
                ))}
              </div>
            )}

            <div className="m-od-fold">
              <div className="m-od-fold-hd" onClick={() => setPayFoldOpen(v => !v)}>
                <span>{payFoldOpen ? '▾' : '▸'} 收款记录 · {fmtMoney(detailFolio.total_paid)}</span>
                <button
                  type="button"
                  className="m-btn ghost"
                  style={{ height: 26, fontSize: 11.5, padding: '0 10px' }}
                  onClick={(e) => { e.stopPropagation(); setPayAddOpen(true) }}
                >
                  ＋ 收款
                </button>
              </div>
              {payFoldOpen && (
                detailFolio.payments.length === 0 ? (
                  <div style={{ padding: '10px 13px', fontSize: 12.5, color: 'var(--text-tertiary)' }}>
                    {(detailR.status === 'pending' || detailR.status === 'confirmed') ? '尚未收款（房费到店结清）' : '尚无收款记录'}
                  </div>
                ) : (
                  detailFolio.payments.map(p => (
                    <div key={p.id} className="m-od-pay-row">
                      <div className="m">
                        <b>{payMethodLabel(pms.data, p.method)}</b>
                        <small>{mdt(p.created_at)}{p.remark ? ` · ${p.remark}` : ''}</small>
                      </div>
                      <span className="amt">{fmtMoney(p.amount)}</span>
                      {detailR.status !== 'checked_out' && (
                        <button
                          type="button"
                          className="del"
                          onClick={() => setConfirmState({
                            title: '删除收款',
                            sub: `${detailR.guest_name} · ${detailR.code}`,
                            msg: `确定删除这笔 ${payMethodLabel(pms.data, p.method)} ${fmtMoney(p.amount)} 吗？`,
                            dangerNote: `删除后账单余额将增加 ${fmtMoney(p.amount)}，且不生成退款凭证。`,
                            confirmText: '删除',
                            onConfirm: () => delPayMut.mutate({ rid: detailR.id, pid: p.id }),
                          })}
                        >
                          删除
                        </button>
                      )}
                    </div>
                  ))
                )
              )}
            </div>

            <div className="m-od-kv"><span>订单号</span><b>{detailR.code}</b></div>
            {detailR.notes && <div className="m-od-kv"><span>备注</span><span>{detailR.notes}</span></div>}
            {detailR.status === 'checked_out' && (
              <div className="m-od-kv"><span>房间当前态</span><span>{ROOM_STATUS_LABEL[detailR.room_status ?? ''] ?? '—'}</span></div>
            )}
            <div className="m-od-kv"><span>操作人</span><span>{detailR.operator_name ?? '—'}</span></div>
          </>
        ) : detailR && orderTab === 'logs' ? (
          logsQuery.isLoading ? <Spinner /> : (
            (logsQuery.data ?? []).length === 0 ? (
              <div style={{ padding: 20, textAlign: 'center', color: 'var(--text-tertiary)' }}>暂无操作记录</div>
            ) : (
              (logsQuery.data ?? []).map(o => (
                <div key={o.id} className="m-od-kv">
                  <span style={{ fontSize: 11.5 }}>{o.time}</span>
                  <span style={{ flex: 1 }}>
                    <Badge color={OP_ACTION_COLOR[o.action] ?? 'gray'}>{OP_ACTION_LABEL[o.action] ?? o.action}</Badge>{' '}
                    {o.summary}
                  </span>
                </div>
              ))
            )
          )
        ) : (
          <Spinner />
        )}
      </BottomSheet>

      {/* ==================== 订单详情「··· 更多」Action Sheet ==================== */}
      <BottomSheet
        open={moreActionsOpen && detailR !== null}
        onClose={() => setMoreActionsOpen(false)}
        title="更多操作"
        layer2
        bodyStyle={{ paddingTop: 4 }}
      >
        {detailR && (
          <>
            {detailR.status !== 'checked_out' && detailR.room_id && (
              <button
                type="button"
                className="m-act-item"
                onClick={() => {
                  const rm = roomMap.get(detailR.room_id!)
                  const blk = rm?.blocks.find(b => b.id === detailR.id)
                  setMoreActionsOpen(false)
                  setDetailResId(null)
                  if (rm && blk) {
                    setSelections([])
                    setView('cal')
                    setMoveMode({ block: blk, fromRoom: rm, pendingTarget: null })
                  } else {
                    toast('该订单不在当前日期窗口内，请先跳转至其入住日期')
                  }
                }}
              >
                <span>换房 / 改期</span>
                <span className="hint">进入网格点选目标空位</span>
              </button>
            )}
            {detailR.status === 'checked_in' && (
              <button
                type="button"
                className="m-act-item"
                onClick={() => { setMoreActionsOpen(false); setEditInRes(detailR); setDetailResId(null) }}
              >
                <span>编辑登记与实收</span>
                <span className="hint">改姓名/天数/房费/已收</span>
              </button>
            )}
            {(detailR.status === 'pending' || detailR.status === 'confirmed') && detailR.check_in <= todayIso() && (
              <button
                type="button"
                className="m-act-item"
                onClick={() => {
                  setMoreActionsOpen(false)
                  const paid = detailFolio?.total_paid ?? detailR.paid_total ?? 0
                  setConfirmState({
                    title: '标记未到店',
                    sub: `${detailR.guest_name} · ${detailR.code}`,
                    msg: `确定将该预订标记为「未到店」吗？${paid > 0 ? `（已收款 ${fmtMoney(paid)} 将保留）` : ''}`,
                    dangerNote: '标记后将释放所占房号且不计入经营报表；已收款项原样保留。',
                    confirmText: '确认未到店',
                    onConfirm: () => resActionMut.mutate({ path: `${detailR.id}/no-show`, label: '已标记未到店，房间已释放' }),
                  })
                }}
              >
                <span>标记未到店</span>
                <span className="hint">释放房间，已收款保留</span>
              </button>
            )}
            {(detailR.status === 'pending' || detailR.status === 'confirmed') && (
              <button
                type="button"
                className="m-act-item"
                onClick={() => { setMoreActionsOpen(false); setAdjustRes(detailR); setDetailResId(null) }}
              >
                <span>编辑预订信息</span>
                <span className="hint">改客人/日期/总价/备注</span>
              </button>
            )}
            {(detailR.status === 'pending' || detailR.status === 'confirmed') && detailR.check_in <= todayIso() && (
              <button
                type="button"
                className="m-act-item"
                onClick={() => {
                  setMoreActionsOpen(false)
                  const paid = detailFolio?.total_paid ?? detailR.paid_total ?? 0
                  setConfirmState({
                    title: '标记未到店',
                    sub: `${detailR.guest_name} · ${detailR.code}`,
                    msg: `确定将该预订标记为「未到店」吗？${paid > 0 ? `（已收款 ${fmtMoney(paid)} 将保留）` : ''}`,
                    dangerNote: '标记后将释放所占房号且不计入经营报表；已收款项原样保留。',
                    confirmText: '确认未到店',
                    onConfirm: () => resActionMut.mutate({ path: `${detailR.id}/no-show`, label: '已标记未到店，房间已释放' }),
                  })
                }}
              >
                <span>标记未到店</span>
                <span className="hint">释放房间，已收款保留</span>
              </button>
            )}
            {(detailR.status === 'pending' || detailR.status === 'confirmed') && (
              <button
                type="button"
                className="m-act-item danger"
                onClick={() => {
                  setMoreActionsOpen(false)
                  const paid = detailFolio?.total_paid ?? detailR.paid_total ?? 0
                  setConfirmState({
                    title: '取消预订',
                    sub: `${detailR.guest_name} · ${detailR.code}`,
                    msg: `确定取消该预订吗？${paid > 0 ? `（当前已收款 ${fmtMoney(paid)}）` : ''}`,
                    dangerNote: '取消会清除该预订已收取的款项（不生成退款凭证），且不可恢复。',
                    confirmText: '确认取消',
                    onConfirm: () => resActionMut.mutate({ path: `${detailR.id}/cancel`, label: '预订已取消' }),
                  })
                }}
              >
                <span>取消预订</span>
                <span className="hint">释放房间并清除已收款</span>
              </button>
            )}
            {detailR.status === 'checked_in' && (
              <button
                type="button"
                className="m-act-item danger"
                onClick={() => {
                  setMoreActionsOpen(false)
                  const paid = detailFolio?.total_paid ?? 0
                  setConfirmState({
                    title: '撤销入住',
                    sub: `${detailR.guest_name} · ${detailR.code}`,
                    msg: '确定撤销入住并退回「已确认」状态吗？',
                    dangerNote: `房态将退回空脏；${paid > 0 ? `已收款 ${fmtMoney(paid)} 将原样保留。` : '原锁定房号保留。'}`,
                    confirmText: '确认撤销入住',
                    onConfirm: () => resActionMut.mutate({ path: `${detailR.id}/undo-check-in`, label: `已撤销 ${detailR.guest_name} 的入住，房态转空脏` }),
                  })
                }}
              >
                <span>撤销入住</span>
                <span className="hint">退回已确认，收款保留</span>
              </button>
            )}
            {detailR.status === 'checked_out' && (
              <button
                type="button"
                className="m-act-item danger"
                onClick={() => {
                  setMoreActionsOpen(false)
                  setConfirmState({
                    title: '撤销退房',
                    sub: `${detailR.guest_name} · ${detailR.code}`,
                    msg: '确定撤销退房并恢复「在住」状态吗？',
                    dangerNote: '房态将恢复为在住，已收款项原样保留，不生成退款。',
                    confirmText: '确认撤销退房',
                    onConfirm: () => resActionMut.mutate({ path: `${detailR.id}/undo-check-out`, label: `已撤销 ${detailR.guest_name} 的退房，状态回到在住` }),
                  })
                }}
              >
                <span>撤销退房</span>
                <span className="hint">恢复在住状态</span>
              </button>
            )}
          </>
        )}
      </BottomSheet>

      {/* ==================== 预订表单 BottomSheet ==================== */}
      <MobileBookSheet
        open={bookOpen}
        lines={bookLines}
        channels={channelList}
        busy={bookMut.isPending}
        onClose={() => setBookOpen(false)}
        onChangeLines={setBookLines}
        onSubmit={(p) => bookMut.mutate(p)}
      />

      {/* ==================== 当日退房聚合列表 BottomSheet ==================== */}
      <BottomSheet
        open={depSheet !== null}
        onClose={() => setDepSheet(null)}
        title={depSheet ? `${depSheet.roomNo} · ${depSheet.day} 已退房` : ''}
        sub={depSheet ? `共 ${depSheet.list.length} 笔，点任意一笔查看详情` : ''}
        bodyStyle={{ padding: '4px 0 12px' }}
      >
        {depSheet?.list.map(d => (
          <div
            key={d.id}
            className="list-row"
            style={{ cursor: 'pointer', padding: '11px 16px' }}
            onClick={() => { setDepSheet(null); setDetailResId(d.id) }}
          >
            <span className="avatar sm">{d.guest_name.charAt(0)}</span>
            <div className="list-main">
              <div className="list-title">{d.guest_name} <Badge color="gray">已离店</Badge></div>
              <div className="list-sub">{d.stay_type === 'hourly' ? `钟点 ${d.hours ?? 0} 小时` : '当日往返'} · {d.channel_name || '直客'}</div>
            </div>
            <b style={{ fontVariantNumeric: 'tabular-nums' }}>{fmtMoney(d.items_total)}</b>
          </div>
        ))}
      </BottomSheet>

      {/* ==================== 连住合并明细 BottomSheet ==================== */}
      <BottomSheet
        open={chainSheet !== null}
        onClose={() => setChainSheet(null)}
        title={chainSheet ? `${chainSheet.roomNo} · ${chainSheet.parts[0]?.guest_name} 连住 ${chainSheet.parts.length} 笔` : ''}
        sub={chainSheet ? `合计 ${fmtMoney(chainSheet.parts.reduce((s, x) => s + x.items_total, 0))}` : ''}
        bodyStyle={{ padding: '4px 0 12px' }}
        foot={chainSheet && chainSheet.parts.every(d => d.status !== 'checked_out') ? (
          <>
            <button type="button" className="m-btn ghost" onClick={() => setChainSheet(null)}>关闭</button>
            <button
              type="button"
              className="m-btn primary grow"
              disabled={chainMergeMut.isPending}
              onClick={() => {
                const target = chainSheet
                setConfirmState({
                  title: '合并为一笔',
                  sub: `${target.roomNo} · 共 ${target.parts.length} 笔`,
                  msg: `确定把这 ${target.parts.length} 笔单晚合并为一笔多晚订单吗？`,
                  dangerNote: '保留最早那笔订单，其余订单的房费、收款与操作日志将迁移后删除，不可恢复。',
                  confirmText: '确认合并',
                  onConfirm: () => chainMergeMut.mutate(target.parts.map(p => p.id)),
                })
              }}
            >
              合并为一笔多晚订单
            </button>
          </>
        ) : undefined}
      >
        {chainSheet?.parts.map((d, idx) => (
          <div
            key={d.id}
            className="list-row"
            style={{ cursor: 'pointer', padding: '11px 16px' }}
            onClick={() => { setChainSheet(null); setDetailResId(d.id) }}
          >
            <span className="avatar sm">{idx + 1}</span>
            <div className="list-main">
              <div className="list-title">{md(d.check_in)} – {md(d.check_out)} · {stayNights(d)} 晚</div>
              <div className="list-sub">{d.code}{d.balance_due > 0 ? ` · 欠 ${fmtShort(d.balance_due)}` : ' · 已结清'}</div>
            </div>
            <b style={{ fontVariantNumeric: 'tabular-nums' }}>{fmtMoney(d.items_total)}</b>
          </div>
        ))}
      </BottomSheet>

      {/* ==================== 跳转日期 / 门店切换 / 图例 BottomSheets ==================== */}
      <BottomSheet open={dateSheet} onClose={() => setDateSheet(false)} title="快速跳转日期">
        <div className="m-rq-grid">
          <button type="button" className="m-rq-btn" onClick={() => { setSelections([]); setMoveMode(null); setStart(addDaysIso(start, -7)); setDateSheet(false) }}>‹ 上周</button>
          <button type="button" className="m-rq-btn primary" onClick={() => { setSelections([]); setMoveMode(null); setDateSheet(false); scrollToToday(true) }}>回到今天</button>
          <button type="button" className="m-rq-btn" onClick={() => { setSelections([]); setMoveMode(null); setStart(addDaysIso(start, 3)); setDateSheet(false) }}>3 天后</button>
          <button type="button" className="m-rq-btn" onClick={() => { setSelections([]); setMoveMode(null); setStart(addDaysIso(start, 7)); setDateSheet(false) }}>下周 ›</button>
        </div>
        <div className="m-f-group" style={{ marginTop: 14 }}>
          <label className="m-f-label">或指定起始日期</label>
          <input
            className="input"
            type="date"
            value={start}
            onChange={(e) => {
              if (!e.target.value) return
              setSelections([])
              setMoveMode(null)
              setStart(e.target.value)
              setDateSheet(false)
              requestAnimationFrame(() => gridWrapRef.current?.scrollTo({ left: 0, behavior: 'smooth' }))
            }}
          />
        </div>
      </BottomSheet>

      <BottomSheet open={hotelSheet} onClose={() => setHotelSheet(false)} title="切换门店" bodyStyle={{ paddingTop: 4 }}>
        {(hotels.data ?? []).map(h => (
          <button
            key={h.id}
            type="button"
            className="m-act-item"
            onClick={() => {
              setActiveHotel(h.id, h.name)
              setHotelSheet(false)
              window.location.reload()
            }}
          >
            <span>{h.name}</span>
            {h.id === activeHotelId && <Badge color="blue">当前</Badge>}
          </button>
        ))}
      </BottomSheet>

      <BottomSheet open={legendSheet} onClose={() => setLegendSheet(false)} title="房态盘图例与手势">
        <div className="m-legend-grid">
          <div className="m-legend-it"><i className="m-lg-swatch" style={{ background: 'var(--accent-tint)', borderColor: 'var(--accent-line)' }} />在住订单</div>
          <div className="m-legend-it"><i className="m-lg-swatch" style={{ background: 'var(--warning-tint)', borderColor: 'var(--warning-line)' }} />未来抵店 / 脏房</div>
          <div className="m-legend-it"><i className="m-lg-swatch" style={{ background: 'var(--past-bg)', borderColor: 'var(--past-border)' }} />已离店（压左1/3）</div>
          <div className="m-legend-it"><i className="m-lg-swatch" style={{ background: 'var(--danger-tint)', borderColor: 'var(--danger-line)' }} />钟点房已超时</div>
          <div className="m-legend-it"><Badge color="red">欠</Badge> 未结清欠款</div>
          <div className="m-legend-it"><Badge color="purple">超</Badge> 实付超应收</div>
        </div>
        <div style={{ marginTop: 12, fontSize: 12.5, color: 'var(--text-secondary)', lineHeight: 1.75 }}>
          <div>• <b>点空白格</b>：连点同房合并多晚，跨房点选一客多房</div>
          <div>• <b>点左侧房号</b>：一键设净 / 设脏，或从此房开单</div>
          <div>• <b>长按订单块</b>：直接进入调房选择态，零误触换房改期</div>
          {channelList.length > 0 && (
            <div>
              • <b>方块左缘竖条</b>：
              {channelList.map(c => (
                <span key={c.id} style={{ marginRight: 8 }}>
                  <span style={{ color: c.color, fontWeight: 700 }}>▮</span>{c.name}
                </span>
              ))}
            </div>
          )}
        </div>
      </BottomSheet>

      {/* ==================== 统一二次确认 BottomSheet ==================== */}
      <BottomSheet
        open={confirmState !== null}
        onClose={() => setConfirmState(null)}
        title={confirmState?.title}
        sub={confirmState?.sub}
        layer2
        foot={confirmState ? (
          <>
            <button type="button" className="m-btn ghost grow" onClick={() => setConfirmState(null)}>取消</button>
            <button
              type="button"
              className="m-btn danger-ghost grow"
              onClick={() => { const fn = confirmState.onConfirm; setConfirmState(null); fn() }}
            >
              {confirmState.confirmText}
            </button>
          </>
        ) : undefined}
      >
        {confirmState && (
          <>
            <p style={{ fontSize: 14, lineHeight: 1.5 }}>{confirmState.msg}</p>
            <div className="danger-note" style={{ marginTop: 10 }}>{confirmState.dangerNote}</div>
          </>
        )}
      </BottomSheet>

      {/* ==================== 复用的共享业务弹窗 ==================== */}
      {payAddOpen && detailR && (
        <AddPaymentDialog
          res={detailR}
          busy={addPayMut.isPending}
          onClose={() => setPayAddOpen(false)}
          onSubmit={(p) => addPayMut.mutate({ id: detailR.id, method: p.method, amount: p.amount, remark: p.remark })}
        />
      )}
      {checkinRes && (
        <CheckInDialog
          res={checkinRes}
          busy={checkinMut.isPending}
          onClose={() => { setCheckinRes(null); setDetailResId(checkinRes.id) }}
          onConfirm={(body, label) => checkinMut.mutate({ body, label })}
        />
      )}
      {extendRes && (
        <ExtendDialog
          res={extendRes}
          busy={extendMut.isPending}
          onClose={() => { setExtendRes(null); setDetailResId(extendRes.id) }}
          onConfirm={(body) => extendMut.mutate({ id: extendRes.id, body })}
        />
      )}
      {adjustRes && (
        <EditBookingDialog
          res={adjustRes}
          channels={channelList}
          busy={adjustMut.isPending}
          onClose={() => { setAdjustRes(null); setDetailResId(adjustRes.id) }}
          onConfirm={(body) => adjustMut.mutate({ id: adjustRes.id, body })}
        />
      )}
      {editInRes && (
        <MobileEditInHouseSheet
          res={editInRes}
          channels={channelList}
          busy={editInMut.isPending}
          onClose={() => { setEditInRes(null); setDetailResId(editInRes.id) }}
          onConfirm={(reg, paid) => editInMut.mutate({ id: editInRes.id, reg, paid })}
        />
      )}
      {editPaidRes && (
        <MobileEditPaidSheet
          res={editPaidRes}
          busy={editPaidMut.isPending}
          onClose={() => { setEditPaidRes(null); setDetailResId(editPaidRes.id) }}
          onConfirm={(body) => editPaidMut.mutate({ id: editPaidRes.id, body })}
        />
      )}
    </div>
  )
}

/* ==================== 移动端预订表单 BottomSheet ==================== */
function MobileBookSheet({ open, lines, channels, busy, onClose, onChangeLines, onSubmit }: {
  open: boolean
  lines: BookingLine[]
  channels: Channel[]
  busy: boolean
  onClose: () => void
  onChangeLines: (lines: BookingLine[]) => void
  onSubmit: (p: {
    guest_name: string; guest_phone: string; channel_id: number | null; notes: string
    lines: { room_id: number; check_in: string; check_out: string; rate: number; total_amount: number; nights: number; stay_type: 'normal' | 'hourly'; hours: number }[]
    deposit?: { amount: number; method: string; remark: string }
  }) => void
}) {
  const [name, setName] = useState('')
  const [phone, setPhone] = useState('')
  const [channelId, setChannelId] = useState<number | null>(null)
  const [stayType, setStayType] = useState<'normal' | 'hourly'>('normal')
  const [hours, setHours] = useState(3)
  const [depositText, setDepositText] = useState('')
  const [depositMethod, setDepositMethod] = useState('')
  const [depositRemark, setDepositRemark] = useState('代收押金')
  const payMethods = usePayMethods()

  useEffect(() => {
    if (open) {
      setName('')
      setPhone('')
      setChannelId(channels[0]?.id ?? null)
      setStayType('normal')
      setHours(3)
      setDepositText('')
      setDepositRemark('代收押金')
    }
    // 仅在打开抽屉时重置表单，避免 channels 异步加载或后台刷新清空用户已填写内容
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open])

  useEffect(() => {
    if (!open || !channels.length) return
    setChannelId(prev => (prev !== null && channels.some(c => c.id === prev) ? prev : channels[0].id))
  }, [open, channels])

  useEffect(() => {
    if (!open) return
    const codes = (payMethods.data ?? []).map(m => m.code)
    setDepositMethod(prev => (codes.length && !codes.includes(prev) ? codes[0] : prev))
  }, [open, payMethods.data])

  const single = lines.length === 1
  const tiers = single ? (lines[0].room.hourly_tiers ?? []) : []
  const hourlyAvail = single && tiers.length > 0

  useEffect(() => {
    if (!hourlyAvail && stayType === 'hourly' && lines.length > 0) {
      setStayType('normal')
      onChangeLines(lines.map((l, i) => (i === 0 ? { ...l, totalText: String(round2(l.nights * l.room.base_price)), unitRef: null } : l)))
    }
  }, [hourlyAvail, stayType, lines, onChangeLines])

  if (!open || !lines.length) return null

  const firstRoom = lines[0].room
  const isHourly = single && stayType === 'hourly'
  const lineUnits = (l: BookingLine) => (isHourly ? Math.max(1, hours) : Math.max(1, l.nights))
  const grandTotal = round2(lines.reduce((s, l) => s + Math.max(0, round2(Number(l.totalText) || 0)), 0))
  const deposit = round2(Number(depositText) || 0)
  const invalid = !name.trim() || lines.some(l => l.nights <= 0 || round2(Number(l.totalText) || 0) <= 0)

  const stepNights = (idx: number, delta: number) => {
    onChangeLines(lines.map((l, i) => {
      if (i !== idx) return l
      const n = Math.max(1, Math.min(30, l.nights + delta))
      const curTotal = Math.max(0, round2(Number(l.totalText) || 0))
      const unit = l.unitRef ?? ((l.nights > 0 ? round2(curTotal / l.nights) : 0) || l.room.base_price)
      return { ...l, nights: n, totalText: String(round2(n * unit)) }
    }))
  }

  const changeTotal = (idx: number, raw: string) => {
    const digits = moneyInputText(raw)
    onChangeLines(lines.map((l, i) => {
      if (i !== idx) return l
      const t = Math.max(0, round2(Number(digits) || 0))
      return { ...l, totalText: digits, unitRef: round2(t / lineUnits(l)) }
    }))
  }

  const submit = () => {
    onSubmit({
      guest_name: name.trim(),
      guest_phone: phone.trim(),
      channel_id: channelId,
      notes: '',
      lines: lines.map(l => {
        const t = Math.max(0, round2(Number(l.totalText) || 0))
        const n = Math.max(1, l.nights)
        const rate = round2(t / lineUnits(l))
        if (isHourly) {
          return { room_id: l.room.id, check_in: l.checkIn, check_out: addDaysIso(l.checkIn, 1), rate, total_amount: t, nights: 1, stay_type: 'hourly' as const, hours }
        }
        return { room_id: l.room.id, check_in: l.checkIn, check_out: addDaysIso(l.checkIn, n), rate, total_amount: t, nights: n, stay_type: 'normal' as const, hours: 0 }
      }),
      ...(deposit > 0 ? { deposit: { amount: deposit, method: depositMethod, remark: depositRemark.trim() } } : {}),
    })
  }

  return (
    <BottomSheet
      open={open}
      onClose={onClose}
      title={`新建预订 · ${lines.length} 间`}
      sub={`合计 ${fmtMoney(grandTotal)}${deposit > 0 ? ` · 预收 ${fmtMoney(deposit)}` : ''}`}
      foot={
        <>
          <button type="button" className="m-btn ghost" onClick={onClose}>取消</button>
          <button type="button" className="m-btn primary grow" disabled={busy || invalid} onClick={submit}>
            {busy ? '提交中…' : `提交预订 · ${fmtShort(grandTotal)}`}
          </button>
        </>
      }
    >
      {hourlyAvail && (
        <div className="m-f-group">
          <div className="m-seg" style={{ width: '100%' }}>
            <button
              type="button"
              style={{ flex: 1 }}
              className={!isHourly ? 'active' : ''}
              onClick={() => {
                setStayType('normal')
                onChangeLines([{ ...lines[0], totalText: String(round2(lines[0].nights * firstRoom.base_price)), unitRef: null }])
              }}
            >
              普通整晚
            </button>
            <button
              type="button"
              style={{ flex: 1 }}
              className={isHourly ? 'active' : ''}
              onClick={() => {
                setStayType('hourly')
                const tier = tiers.find(t => t.hours === hours) ?? tiers[0]
                if (tier) setHours(tier.hours)
                onChangeLines([{ ...lines[0], totalText: String(tier ? tier.price : 0), unitRef: null }])
              }}
            >
              钟点房
            </button>
          </div>
        </div>
      )}

      {lines.map((l, idx) => (
        <div key={`${l.room.id}-${l.checkIn}-${idx}`} className="m-bk-line">
          <div className="m-bk-line-top">
            <b>{l.room.room_number} · {l.room.room_type_name}</b>
            <span style={{ fontSize: 12, color: 'var(--text-tertiary)' }}>
              {md(l.checkIn)}{isHourly ? ' · 钟点' : ` – ${md(addDaysIso(l.checkIn, l.nights))}`}
            </span>
          </div>
          <div className="m-bk-line-ctrl">
            {isHourly ? (
              <div className="m-chip-scroll">
                {tiers.map(t => (
                  <button
                    key={t.hours}
                    type="button"
                    className={`m-chip accent${hours === t.hours ? ' active' : ''}`}
                    onClick={() => {
                      setHours(t.hours)
                      onChangeLines([{ ...lines[0], totalText: String(t.price), unitRef: null }])
                    }}
                  >
                    {t.hours}h ¥{t.price}
                  </button>
                ))}
              </div>
            ) : (
              <div className="m-stepper">
                <button type="button" onClick={() => stepNights(idx, -1)}>−</button>
                <span>{l.nights} 晚</span>
                <button type="button" onClick={() => stepNights(idx, 1)}>+</button>
              </div>
            )}
            <div style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
              <span style={{ fontSize: 12, color: 'var(--text-tertiary)' }}>¥</span>
              <input
                className="m-bk-price"
                inputMode="decimal"
                value={l.totalText}
                onChange={e => changeTotal(idx, e.target.value)}
              />
            </div>
          </div>
        </div>
      ))}

      <div className="m-f-row2" style={{ marginTop: 10 }}>
        <div className="m-f-group">
          <label className="m-f-label">客人姓名 *</label>
          <GuestNameInput value={name} onChange={setName} onPick={g => { setName(g.name); setPhone(g.phone || '') }} />
        </div>
        <div className="m-f-group">
          <label className="m-f-label">手机号（选填）</label>
          <input className="input" value={phone} onChange={e => setPhone(e.target.value)} placeholder="选填" />
        </div>
      </div>

      {channels.length > 0 && (
        <div className="m-f-group">
          <label className="m-f-label">预订来源</label>
          <div className="m-f-pills">
            {channels.map(c => (
              <button
                key={c.id}
                type="button"
                className={`m-f-pill${channelId === c.id ? ' active' : ''}`}
                onClick={() => setChannelId(c.id)}
              >
                <span className="dot" style={{ background: c.color }} />
                {c.name}
              </button>
            ))}
          </div>
        </div>
      )}

      <div className="m-f-group">
        <label className="m-f-label">预收押金/定金（选填，0 = 到店结清）</label>
        <input
          className="input"
          inputMode="decimal"
          placeholder="例如：200"
          value={depositText}
          onChange={e => setDepositText(moneyInputText(e.target.value))}
        />
      </div>

      {deposit > 0 && (
        <>
          <div className="m-f-group">
            <label className="m-f-label">收款方式</label>
            <div className="m-f-pills">
              {(payMethods.data ?? []).map(m => (
                <button
                  key={m.code}
                  type="button"
                  className={`m-f-pill${depositMethod === m.code ? ' active' : ''}`}
                  onClick={() => setDepositMethod(m.code)}
                >
                  {m.name}
                </button>
              ))}
            </div>
          </div>
          <div className="m-f-group">
            <label className="m-f-label">款项备注</label>
            <input
              className="input"
              maxLength={120}
              value={depositRemark}
              onChange={e => setDepositRemark(e.target.value)}
              placeholder="如：代收押金"
            />
          </div>
        </>
      )}
    </BottomSheet>
  )
}

/* ==================== 在住编辑（登记+实收）BottomSheet ==================== */
function MobileEditInHouseSheet({ res, channels, busy, onClose, onConfirm }: {
  res: Reservation
  channels: Channel[]
  busy: boolean
  onClose: () => void
  onConfirm: (reg: RegistrationBody, paid: PaidTotalBody) => void
}) {
  const folioQuery = useQuery({
    queryKey: ['folio', res.id],
    queryFn: () => api.get<Folio>(`/api/reservations/${res.id}/folio`),
  })
  const folio = folioQuery.data
  const [name, setName] = useState(res.guest_name)
  const [phone, setPhone] = useState(res.guest_phone)
  const [nightsText, setNightsText] = useState(String(res.nights))
  const hourly = res.stay_type === 'hourly'
  const baseTotal = res.room_charge_total ?? round2(res.rate * (hourly ? res.hours : res.nights))
  const [totalText, setTotalText] = useState(String(round2(baseTotal)))
  const [totalTouched, setTotalTouched] = useState(false)
  const [nightsTouched, setNightsTouched] = useState(false)
  const [channelId, setChannelId] = useState<number | null>(res.channel_id)
  const [notes, setNotes] = useState(res.notes)
  const [paidText, setPaidText] = useState<string | null>(null)
  const pms = usePayMethods()
  const [method, setMethod] = useState('')

  useEffect(() => {
    const codes = (pms.data ?? []).map(m => m.code)
    if (codes.length && !codes.includes(method)) setMethod(codes[0])
  }, [pms.data, method])

  const nights = Math.max(1, Math.round(Number(nightsText) || 1))
  const units = hourly ? res.hours : nights
  const total = Math.max(0, round2(Number(totalText) || 0))
  const unitPrice = units > 0 ? round2(total / units) : 0
  const curPaid = folio?.total_paid ?? 0
  const paidValue = paidText ?? (folio ? String(curPaid) : '')
  const paidEmpty = paidValue.trim() === ''
  const paidAmount = paidEmpty ? curPaid : Math.max(0, round2(Number(paidValue) || 0))
  const willReducePaid = !paidEmpty && paidAmount < curPaid
  const [confirmReduce, setConfirmReduce] = useState(false)

  useEffect(() => { setConfirmReduce(false) }, [paidValue])

  const doSave = () => {
    if (willReducePaid && !confirmReduce) {
      setConfirmReduce(true)
      return
    }
    onConfirm({
      guest_name: name,
      guest_phone: phone,
      ...(hourly ? {} : { nights }),
      ...(totalTouched || nightsTouched ? { rate: unitPrice, total_amount: total } : {}),
      channel_id: channelId,
      notes,
    }, { amount: paidAmount, method })
  }

  return (
    <BottomSheet
      open
      onClose={onClose}
      title="编辑登记与实收"
      sub={`${res.room_number ?? '未分配'} · ${res.guest_name}`}
      foot={
        <>
          <button type="button" className="m-btn ghost" onClick={onClose}>取消</button>
          <button
            type="button"
            className={`m-btn ${confirmReduce ? 'danger-ghost' : 'primary'} grow`}
            disabled={busy || !name.trim() || !folio || paidEmpty}
            onClick={doSave}
          >
            {confirmReduce ? `确认冲减 ${fmtMoney(round2(curPaid - paidAmount))}` : '保存修改'}
          </button>
        </>
      }
    >
      <div className="m-f-row2">
        <div className="m-f-group">
          <label className="m-f-label">客人姓名 *</label>
          <input className="input" value={name} onChange={e => setName(e.target.value)} />
        </div>
        <div className="m-f-group">
          <label className="m-f-label">手机号</label>
          <input className="input" value={phone} onChange={e => setPhone(e.target.value)} />
        </div>
      </div>
      <div className="m-f-row2">
        {!hourly && (
          <div className="m-f-group">
            <label className="m-f-label">入住晚数</label>
            <input
              className="input"
              inputMode="numeric"
              value={nightsText}
              onChange={e => {
                const digits = e.target.value.replace(/[^\d]/g, '')
                setNightsText(digits)
                setNightsTouched(true)
                const n = Math.max(1, Math.round(Number(digits) || 1))
                const prevUnit = round2(total / (units || 1)) || res.rate
                setTotalText(String(round2(n * prevUnit)))
              }}
            />
          </div>
        )}
        <div className="m-f-group">
          <label className="m-f-label">房价总额 (元)</label>
          <input
            className="input"
            inputMode="decimal"
            value={totalText}
            onChange={e => { setTotalText(moneyInputText(e.target.value)); setTotalTouched(true) }}
          />
        </div>
      </div>
      <div className="m-f-group">
        <label className="m-f-label">预订来源</label>
        <div className="m-f-pills">
          {channels.map(c => (
            <button
              key={c.id}
              type="button"
              className={`m-f-pill${channelId === c.id ? ' active' : ''}`}
              onClick={() => setChannelId(c.id)}
            >
              <span className="dot" style={{ background: c.color }} />
              {c.name}
            </button>
          ))}
        </div>
      </div>
      <div className="m-f-group">
        <label className="m-f-label">备注</label>
        <input className="input" value={notes} onChange={e => setNotes(e.target.value)} />
      </div>
      <div className="m-f-group" style={{ paddingTop: 10, borderTop: '1px solid var(--hairline-soft)' }}>
        <label className="m-f-label">已收总额 (元 · 当前 {folio ? fmtMoney(curPaid) : '…'})</label>
        <input className="input" inputMode="decimal" value={paidValue} onChange={e => setPaidText(moneyInputText(e.target.value))} />
        {paidEmpty && <p className="hint warn" style={{ marginTop: 6 }}>请输入已收总额（如确需清零请明确输入 0）</p>}
        {confirmReduce && (
          <div className="danger-note" style={{ marginTop: 8 }}>
            将把已收总额从 <b>{fmtMoney(curPaid)}</b> 降至 <b>{fmtMoney(paidAmount)}</b>（冲减 <b>{fmtMoney(round2(curPaid - paidAmount))}</b>，无退款凭证）。请再次点击下方按钮确认。
          </div>
        )}
      </div>
      <div className="m-f-group">
        <label className="m-f-label">补收方式</label>
        <div className="m-f-pills">
          {(pms.data ?? []).map(m => (
            <button key={m.code} type="button" className={`m-f-pill${method === m.code ? ' active' : ''}`} onClick={() => setMethod(m.code)}>
              {m.name}
            </button>
          ))}
        </div>
      </div>
    </BottomSheet>
  )
}

/* ==================== 更正实收（已退房）BottomSheet ==================== */
function MobileEditPaidSheet({ res, busy, onClose, onConfirm }: {
  res: Reservation
  busy: boolean
  onClose: () => void
  onConfirm: (body: PaidTotalBody) => void
}) {
  const folioQuery = useQuery({
    queryKey: ['folio', res.id],
    queryFn: () => api.get<Folio>(`/api/reservations/${res.id}/folio`),
  })
  const folio = folioQuery.data
  const cur = folio?.total_paid ?? 0
  const [amountText, setAmountText] = useState<string | null>(null)
  const pms = usePayMethods()
  const [method, setMethod] = useState('')
  useEffect(() => {
    const codes = (pms.data ?? []).map(m => m.code)
    if (codes.length && !codes.includes(method)) setMethod(codes[0])
  }, [pms.data, method])
  const value = amountText ?? (folio ? String(cur) : '')
  const isEmpty = value.trim() === ''
  const amount = isEmpty ? cur : Math.max(0, round2(Number(value) || 0))
  const willReduce = !isEmpty && amount < cur
  const [confirmReduce, setConfirmReduce] = useState(false)

  useEffect(() => { setConfirmReduce(false) }, [value])

  return (
    <BottomSheet
      open
      onClose={onClose}
      title="更正实收"
      sub={`${res.room_number ?? '未分配'} · ${res.guest_name}`}
      foot={
        <>
          <button type="button" className="m-btn ghost" onClick={onClose}>取消</button>
          <button
            type="button"
            className={`m-btn ${confirmReduce ? 'danger-ghost' : 'primary'} grow`}
            disabled={busy || !folio || isEmpty}
            onClick={() => {
              if (willReduce && !confirmReduce) {
                setConfirmReduce(true)
                return
              }
              onConfirm({ amount, method })
            }}
          >
            {confirmReduce ? `确认冲减 ${fmtMoney(round2(cur - amount))}` : '保存修改'}
          </button>
        </>
      }
    >
      <div className="m-od-kv"><span>应收总额</span><b>{folio ? fmtMoney(folio.total_charge) : '…'}</b></div>
      <div className="m-od-kv" style={{ marginBottom: 12 }}><span>当前已收</span><b>{folio ? fmtMoney(cur) : '…'}</b></div>
      <div className="m-f-group">
        <label className="m-f-label">目标已收总额 (元)</label>
        <input className="input" inputMode="decimal" value={value} onChange={e => setAmountText(moneyInputText(e.target.value))} />
        {isEmpty && <p className="hint warn" style={{ marginTop: 6 }}>请输入目标金额（如确需清零请明确输入 0）</p>}
        {confirmReduce && (
          <div className="danger-note" style={{ marginTop: 8 }}>
            将把已收总额从 <b>{fmtMoney(cur)}</b> 降至 <b>{fmtMoney(amount)}</b>（冲减 <b>{fmtMoney(round2(cur - amount))}</b>，无退款凭证）。请再次点击下方按钮确认。
          </div>
        )}
      </div>
      <div className="m-f-group">
        <label className="m-f-label">补收方式</label>
        <div className="m-f-pills">
          {(pms.data ?? []).map(m => (
            <button key={m.code} type="button" className={`m-f-pill${method === m.code ? ' active' : ''}`} onClick={() => setMethod(m.code)}>
              {m.name}
            </button>
          ))}
        </div>
      </div>
      <p className="hint warn">减少已收会冲减收款记录（从最新一笔起），不生成退款凭证。</p>
    </BottomSheet>
  )
}
