import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { useLocation, useNavigate } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { AlarmClock, Calendar, ChevronLeft, ChevronRight, Clock, FileText, Search, UserRound, X } from 'lucide-react'
import {
  api, addDaysIso, fmtMoney, maskPhone, md, mdt, moneyInputText, payMethodLabel, round2, todayIso,
  ROOM_STATUS_LABEL, OP_ACTION_LABEL, OP_ACTION_COLOR,
  usePayMethods,
  type Board, type BoardRoom, type CalBlock, type Channel, type Folio, type Guest, type OpLog,
  type PaidTotalBody, type RegistrationBody, type Reservation, type Room,
} from '../api'
import { useAuth } from '../auth'
import { DateRangeInput, DateRangePopover, diffDaysIso, formatIso, useDateRangePicker } from '../datePicker'
import { Badge, ConfirmDialog, Dialog, Drawer, Field, Segmented, Spinner, useToast, RES_STATUS_BADGE } from '../ui'
import { AddPaymentDialog, CheckInDialog, EditBookingDialog, ExtendDialog } from '../dialogs'
import { GuestNameInput } from '../GuestNameInput'
import MobileRooms from '../mobile/MobileRooms'
import { useIsMobileApp } from '../mobile/platform'
import { boardRoomToRoom as toRoom, layoutRoomBlocks, stayNights } from '../roomBoardUtils'

/** 补零短日期 MM/DD（左上角日期区间用，如 12/20 - 01/18） */
function md2(iso: string): string {
  return iso ? iso.slice(5).replace('-', '/') : ''
}

/** 退房角标明细卡的状态包（anchor 用于跟随定位） */
interface DepInfo { roomNo: string; day: string; deps: CalBlock[]; anchor: HTMLElement }

/** 连住合并长条的明细卡状态包（同客多笔首尾相接，逐笔打开订单详情抽屉） */
interface ChainInfo { roomNo: string; parts: CalBlock[]; anchor: HTMLElement }

/** 连住合并确认弹层：把浮卡里的多笔并成一笔普通多晚订单（后端保留最早那笔） */
interface ChainMergeTarget { roomNo: string; parts: CalBlock[] }

/** 房态卡片悬浮概要浮卡（只读展示，pointer-events: none，不干扰点击与拖动） */
interface BlockHoverInfo {
  block: CalBlock
  roomNo: string
  roomTypeName: string
  anchor: HTMLElement
  pointerX: number
}

/** 日历左侧房型/房号列与日期列的设计基准宽度；宽屏下列宽被 CSS 1fr 拉伸，仅作兜底（见 calGeom） */
const CELL = 88
const TYPE_W = 96
const NUM_W = 78
const DEFAULT_DAYS = 14
const MAX_DAYS = 60

/** 房态 → 网格卡片样式类（与设计系统 components.css 的 .room-* 命名一致） */
const ROOM_CARD_CLS: Record<string, string> = {
  vacant_clean: 'room-clean',
  vacant_dirty: 'room-dirty',
  occupied: 'room-occupied',
  maintenance: 'room-maint',
}

interface DragState {
  block: CalBlock
  ghost: HTMLDivElement
  offsetX: number
}

/** 日历空白格按住横向拖选的多日范围（同一行 = 同一房间） */
interface CalSelection {
  roomId: number
  from: number
  to: number
}

/** 多房预订中的一行：一间房 × 一段住期（总额口径，单价折算提交） */
interface BookingLine {
  room: Room
  checkIn: string
  nights: number
  /** 行整单总额文本；默认 nights × base_price，可手改 */
  totalText: string
  /** 手改总额时折算出的单价（改天数时按它重算总额），null = 未手改 */
  unitRef: number | null
}

export default function Rooms() {
  const isMobile = useIsMobileApp()
  if (isMobile) return <MobileRooms />
  return <DesktopRooms />
}

function DesktopRooms() {
  const toast = useToast()
  const qc = useQueryClient()
  const { user } = useAuth()
  const canSearch = user?.role !== 'housekeeper'
  const calRef = useRef<HTMLDivElement>(null)
  /** 板体横向滚动容器（.cal-scroll）：滚到位时把位移同步给表头层（表头在它外面） */
  const calScrollRef = useRef<HTMLDivElement>(null)
  /** 日期表头层（.cal-head-wrap）与其内 .cal：横滚同步 + sticky 吸附态 */
  const calHeadRef = useRef<HTMLDivElement>(null)
  const headCalRef = useRef<HTMLDivElement>(null)
  /** 表头左上角日期区间格：横滚时反向补偿，钉在左缘（对应板体 sticky 的房号列） */
  const headCornerRef = useRef<HTMLDivElement>(null)
  const dragRef = useRef<DragState | null>(null)
  /** 刚完成拖动的门闩：松手后浏览器补发的 click 需要吞掉，避免误开弹层 */
  const justDraggedRef = useRef(false)

  const [view, setView] = useState<'cal' | 'grid'>('cal')
  const [start, setStart] = useState(addDaysIso(todayIso(), -2))
  const [days, setDays] = useState(DEFAULT_DAYS)
  const [rangeOpen, setRangeOpen] = useState(false)
  const [guestDetailId, setGuestDetailId] = useState<number | null>(null)
  const [detailRes, setDetailRes] = useState<Reservation | null>(null)
  // 右下角到时提醒卡深链：其他页面点提醒行 → navigate('/rooms', { state: { openResId } })，
  // 挂载后开对应订单详情抽屉并清掉 state（刷新/前进后退不再重开）
  const location = useLocation()
  const navigate = useNavigate()
  useEffect(() => {
    const openId = (location.state as { openResId?: number } | null)?.openResId
    if (openId) {
      setDetailRes({ id: openId } as Reservation)
      navigate(location.pathname, { replace: true, state: null })
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [location.state])
  const [vacantRoom, setVacantRoom] = useState<Room | null>(null)
  /** 多房预订：null = 关闭；lines 可累积多间（点空白格/拖选追加） */
  const [booking, setBooking] = useState<{ lines: BookingLine[] } | null>(null)
  /** 部分失败后递增以清空 BookDrawer 内的押金输入，防止重提时重复扣押金 */
  const [depositResetTick, setDepositResetTick] = useState(0)
  const [checkinRes, setCheckinRes] = useState<Reservation | null>(null)
  /** 延住目标预订（详情抽屉内「延住」菜单项打开） */
  const [extendRes, setExtendRes] = useState<Reservation | null>(null)
  /** 编辑登记信息 / 撤销入住 / 撤销退房 / 更正实收 / 调整预订 目标预订（详情抽屉内打开） */
  const [editRes, setEditRes] = useState<Reservation | null>(null)
  const [undoRes, setUndoRes] = useState<Reservation | null>(null)
  const [undoOutRes, setUndoOutRes] = useState<Reservation | null>(null)
  const [paidRes, setPaidRes] = useState<Reservation | null>(null)
  // 退房角标明细卡：anchor 定位 + 钉住（点角标后移开鼠标不消失）；行点击直接开订单详情抽屉
  const [dep, setDep] = useState<DepInfo | null>(null)
  const [depPinned, setDepPinned] = useState(false)
  const depRef = useRef<HTMLDivElement | null>(null)
  const depHideTimer = useRef(0)
  const depPinnedRef = useRef(false)
  depPinnedRef.current = depPinned
  // 连住合并长条明细卡（同一客人多笔首尾相接）：点长条钉住展开，点行逐笔开订单详情抽屉
  const [chain, setChain] = useState<ChainInfo | null>(null)
  const chainRef = useRef<HTMLDivElement | null>(null)
  /** 房态卡片悬浮概要卡：鼠标悬停方块时显示客户/住期/间夜/应收实收概要 */
  const [hoverCard, setHoverCard] = useState<BlockHoverInfo | null>(null)
  const hoverCardRef = useRef<HTMLDivElement | null>(null)
  const hoverTimerRef = useRef(0)
  const hoverOpenRef = useRef(false)
  hoverOpenRef.current = hoverCard !== null
  /** 连住合并确认（浮卡「合并为一笔」→ ConfirmDialog → POST /merge-chain） */
  const [chainMerge, setChainMerge] = useState<ChainMergeTarget | null>(null)
  const [adjustRes, setAdjustRes] = useState<Reservation | null>(null)
  /** 订单详情抽屉：双 tab（详情/操作日志）+ 折叠账目 + 收款小弹层 */
  const [orderTab, setOrderTab] = useState<'detail' | 'logs'>('detail')
  const [payFoldOpen, setPayFoldOpen] = useState(true)
  const [otherFoldOpen, setOtherFoldOpen] = useState(false)
  const [payAdd, setPayAdd] = useState(false)
  /** 应用内确认弹层（替代 window.confirm）：删除收款 / 取消预订 / 未到店 / 强制退房 */
  const [delPay, setDelPay] = useState<{ rid: number; pay: Folio['payments'][number] } | null>(null)
  const [cancelRes, setCancelRes] = useState<Reservation | null>(null)
  const [noShowRes, setNoShowRes] = useState<Reservation | null>(null)
  const [forceOut, setForceOut] = useState<{ id: number; bal: number; refund?: number } | null>(null)
  /** 拖动中的房号 → 高亮目标行 */
  const [dragOverRoom, setDragOverRoom] = useState<number | null>(null)
  /** 日历拖选中的多日范围（松手后用于开单） */
  const [calSel, setCalSel] = useState<CalSelection | null>(null)

  const board = useQuery({
    queryKey: ['board', start, days],
    queryFn: () => api.get<Board>(`/api/rooms/board?start=${start}&days=${days}`),
    staleTime: 10_000,
  })

  /* 日期表头钉在页面上：表头层（.cal-head-wrap）在横向滚动容器**之外**，
     所以 sticky 相对页面生效——页面照常纵向滚动，滚到表头贴住顶栏下沿才停住。
     （表头留在 .cal-scroll 里不行：容器带 overflow-x 后自身即滚动容器，内部 sticky 只相对它解析。）
     两件同步工作：
     ① 板体横滚 → 表头层整体平移同一位移（两层同宽同 grid，逐列天然对齐）；
        左上角日期区间格反向补偿，钉在左缘（对应板体 sticky left 的房号列）；
     ② 页面纵滚 → 表头贴住顶栏下沿时给 .is-stuck（去上圆角、加轻阴影），离开即撤。
     依赖 board.data：首帧还在 Spinner 分支、两层都未挂载（ref 为 null），
     只依赖 view 会让 effect 永不重跑 → 同步逻辑一直没绑上（38e30d3 踩过同类坑）。 */
  useEffect(() => {
    if (view !== 'cal' || !board.data) return
    const sc = calScrollRef.current
    const wrap = calHeadRef.current
    const headCal = headCalRef.current
    const corner = headCornerRef.current
    if (!sc || !wrap || !headCal) return

    const syncX = () => {
      const x = sc.scrollLeft
      // 先对齐宽度：Windows/Linux 的经典滚动条占 15px，板体内容盒比表头层窄 → 同为 1fr 解析出的列宽不同。
      // 只在实测差 >1px 时才反写（macOS overlay 滚动条下等宽，不写 → 保留 CSS 原值，避免取整抖动）。
      // 用 offsetWidth：布局尺寸，不受上面的 transform 影响。
      const bodyCal = sc.firstElementChild as HTMLElement | null
      if (bodyCal) {
        const bw = bodyCal.offsetWidth
        const hw = headCal.offsetWidth
        const want = Math.abs(bw - hw) > 1 ? `${bw}px` : ''
        if (headCal.style.width !== want) headCal.style.width = want
      }
      headCal.style.transform = x ? `translate3d(${-x}px, 0, 0)` : ''
      if (corner) corner.style.transform = x ? `translate3d(${x}px, 0, 0)` : ''
    }
    const syncStuck = () => {
      // 吸附线 = 顶栏高度（<768px 顶栏 display:none，实测而非写死 56）
      const topbar = document.querySelector('.topbar') as HTMLElement | null
      const top = topbar && getComputedStyle(topbar).display !== 'none' ? topbar.offsetHeight : 0
      wrap.classList.toggle('is-stuck', wrap.getBoundingClientRect().top <= top + 0.5)
    }
    syncX()
    syncStuck()
    sc.addEventListener('scroll', syncX, { passive: true })
    window.addEventListener('scroll', syncStuck, { passive: true })
    window.addEventListener('resize', syncX)
    window.addEventListener('resize', syncStuck)
    return () => {
      sc.removeEventListener('scroll', syncX)
      window.removeEventListener('scroll', syncStuck)
      window.removeEventListener('resize', syncX)
      window.removeEventListener('resize', syncStuck)
      headCal.style.width = ''
      headCal.style.transform = ''
      if (corner) corner.style.transform = ''
    }
  }, [view, board.data])

  const channels = useQuery({
    queryKey: ['channels'],
    queryFn: () => api.get<Channel[]>('/api/channels'),
  })
  // 订单详情收款表展示名 / 收款弹层下拉共用（react-query 同 key 去重，与 EditDrawer/BookDrawer 共享缓存）
  const pms = usePayMethods()

  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ['board'] })
    qc.invalidateQueries({ queryKey: ['rooms'] })
    qc.invalidateQueries({ queryKey: ['dashboard'] })
    qc.invalidateQueries({ queryKey: ['reservations'] })
    qc.invalidateQueries({ queryKey: ['hourly-overtime'] })
    // 详情、账目与操作日志一并失效：入住/退房/延住/改期后重新点开必须看到最新状态与日志
    qc.invalidateQueries({ queryKey: ['reservation'] })
    qc.invalidateQueries({ queryKey: ['folio'] })
    qc.invalidateQueries({ queryKey: ['reservation-logs'] })
  }

  const resQuery = useQuery({
    queryKey: ['reservation', detailRes?.id],
    enabled: detailRes !== null,
    queryFn: () => api.get<Reservation>(`/api/reservations/${detailRes!.id}`),
    // 每次打开抽屉都取最新状态：命中 15s 全局 staleTime 会让刚办的入住/退房不可见
    staleTime: 0,
  })

  /* ---------- 拖动 ---------- */
  /** 表单类抽屉（入住/延住/编辑登记/撤销/更正实收/调整）打开中：日历点击一律忽略，防误触丢表单 */
  const formDrawerOpen = () => !!(checkinRes || extendRes || editRes || undoRes || undoOutRes || paidRes || adjustRes)

  /* ---------- 房态卡片悬浮概要卡 ---------- */
  const clearHoverCard = useCallback(() => {
    window.clearTimeout(hoverTimerRef.current)
    setHoverCard(null)
  }, [])
  const scheduleHoverCard = useCallback((
    e: React.PointerEvent<HTMLElement>,
    block: CalBlock,
    roomNo: string,
    roomTypeName: string,
  ) => {
    if (e.pointerType !== 'mouse') return
    if (dragRef.current || calSel || dep || chain) return
    const anchor = e.currentTarget
    const pointerX = e.clientX
    window.clearTimeout(hoverTimerRef.current)
    const delay = hoverOpenRef.current ? 60 : 180
    hoverTimerRef.current = window.setTimeout(() => {
      if (dragRef.current || !anchor.isConnected) return
      setHoverCard({ block, roomNo, roomTypeName, anchor, pointerX })
    }, delay)
  }, [calSel, dep, chain])

  useEffect(() => () => window.clearTimeout(hoverTimerRef.current), [])

  useEffect(() => {
    if (!hoverCard) return
    const onScroll = () => clearHoverCard()
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') clearHoverCard() }
    const onDown = () => clearHoverCard()
    window.addEventListener('scroll', onScroll, true)
    document.addEventListener('keydown', onKey)
    window.addEventListener('pointerdown', onDown, true)
    return () => {
      window.removeEventListener('scroll', onScroll, true)
      document.removeEventListener('keydown', onKey)
      window.removeEventListener('pointerdown', onDown, true)
    }
  }, [hoverCard, clearHoverCard])

  useLayoutEffect(() => {
    const el = hoverCardRef.current
    if (!el || !hoverCard) return
    const r = hoverCard.anchor.getBoundingClientRect()
    const cw = el.offsetWidth
    const ch = el.offsetHeight
    const rawLeft = r.width > cw ? hoverCard.pointerX - cw / 2 : r.left
    const left = Math.max(10, Math.min(rawLeft, window.innerWidth - cw - 10))
    let top = r.bottom + 8
    if (top + ch > window.innerHeight - 10) top = Math.max(10, r.top - ch - 8)
    el.style.left = `${left}px`
    el.style.top = `${top}px`
  }, [hoverCard])

  /* ---------- 退房角标明细卡 ---------- */
  const closeDep = useCallback(() => { setDep(null); setDepPinned(false) }, [])
  const hideDepSoon = () => {
    window.clearTimeout(depHideTimer.current)
    depHideTimer.current = window.setTimeout(() => { if (!depPinnedRef.current) closeDep() }, 120)
  }
  const cancelDepHide = () => window.clearTimeout(depHideTimer.current)
  const openDep = (roomNo: string, col: number, list: CalBlock[], anchor: HTMLElement) => {
    cancelDepHide()
    clearHoverCard()
    setChain(null)   // 与连住明细卡互斥：同时最多一张浮卡
    setDep({ roomNo, day: md(board.data?.day_list[col]?.date ?? ''), deps: list, anchor })
  }
  const toggleDep = (roomNo: string, col: number, list: CalBlock[], anchor: HTMLElement) => {
    if (dep && dep.anchor === anchor) {
      if (depPinned) closeDep(); else setDepPinned(true)   // 再点角标：钉住 → 收起
    } else {
      openDep(roomNo, col, list, anchor)
      setDepPinned(true)                                   // 点角标：钉住展开（触屏同此路径）
    }
  }
  // Esc / 点外部 / 页面滚动 → 收起（卡内明细列表滚动除外，否则浏览 10 笔时卡片会凭空消失）
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') closeDep() }
    const onClick = (e: MouseEvent) => {
      const t = e.target as HTMLElement
      if (depRef.current?.contains(t) || t.closest('.cal-dep')) return
      closeDep()
    }
    const onScroll = (e: Event) => {
      if (depRef.current?.contains(e.target as Node)) return
      closeDep()
    }
    document.addEventListener('keydown', onKey)
    document.addEventListener('click', onClick)
    window.addEventListener('scroll', onScroll, true)
    return () => {
      document.removeEventListener('keydown', onKey)
      document.removeEventListener('click', onClick)
      window.removeEventListener('scroll', onScroll, true)
    }
  }, [closeDep])
  // 每次渲染按锚点重定位：贴右缘夹取、底部溢出翻转到锚点上方
  useEffect(() => {
    const el = depRef.current
    if (!el || !dep) return
    const r = dep.anchor.getBoundingClientRect()
    const left = Math.max(8, Math.min(r.left, window.innerWidth - el.offsetWidth - 12))
    let top = r.bottom + 6
    if (top + el.offsetHeight > window.innerHeight - 8) top = Math.max(8, r.top - el.offsetHeight - 6)
    el.style.left = `${left}px`
    el.style.top = `${top}px`
  })

  /* ---------- 连住合并长条：点开逐笔明细（同一客人按晚分别开的单） ---------- */
  const closeChain = useCallback(() => setChain(null), [])
  // Esc / 点外部 / 页面滚动 → 收起（卡内列表滚动不收起，同退房浮卡口径；
  // 连住长条自身的点击由 React 处理——开/再点收起，故只豁免 .cal-block.chain）
  useEffect(() => {
    if (!chain) return
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') closeChain() }
    const onClick = (e: MouseEvent) => {
      const t = e.target as HTMLElement
      if (chainRef.current?.contains(t) || t.closest('.cal-block.chain') || t.closest('.cal-dep')) return
      closeChain()
    }
    const onScroll = (e: Event) => {
      if (chainRef.current?.contains(e.target as Node)) return
      closeChain()
    }
    document.addEventListener('keydown', onKey)
    document.addEventListener('click', onClick)
    window.addEventListener('scroll', onScroll, true)
    return () => {
      document.removeEventListener('keydown', onKey)
      document.removeEventListener('click', onClick)
      window.removeEventListener('scroll', onScroll, true)
    }
  }, [chain, closeChain])
  useEffect(() => {
    const el = chainRef.current
    if (!el || !chain) return
    const r = chain.anchor.getBoundingClientRect()
    const left = Math.max(8, Math.min(r.left, window.innerWidth - el.offsetWidth - 12))
    let top = r.bottom + 6
    if (top + el.offsetHeight > window.innerHeight - 8) top = Math.max(8, r.top - el.offsetHeight - 6)
    el.style.left = `${left}px`
    el.style.top = `${top}px`
  })

  /** 日历实际几何：宽屏下日期列被 1fr 拉伸（房态盘去留白后铺满主区），
      列号换算必须实测 .cal-lab/.cal-h 宽度——写死 88/150 会错列。每次实时取 rect，滚动后不能缓存。
      注意 .cal-h 现在在表头层（.cal-head-wrap）里，不在板体 .cal 内——两层同宽同 grid，
      取表头的格子宽度与板体逐列等宽；left/labW 仍量板体（点击落在板体行上）。 */
  const calGeom = () => {
    const cal = calRef.current
    if (!cal) return null
    const typeCol = cal.querySelector('.cal-type-col') as HTMLElement | null
    const lab = cal.querySelector('.cal-lab') as HTMLElement | null
    const head = headCalRef.current?.querySelector('.cal-h') as HTMLElement | null
    return {
      left: cal.getBoundingClientRect().left,
      labW: (typeCol?.offsetWidth || TYPE_W) + (lab?.offsetWidth || NUM_W),
      cellW: head?.getBoundingClientRect().width || CELL,
    }
  }

  const onBlockPointerDown = (e: React.PointerEvent, block: CalBlock, room: BoardRoom) => {
    if (e.button !== 0) return
    // 已离店灰块（含截断存根）禁止拖动：日历即真实占房视图，改「原订区间」无意义
    if (block.status === 'checked_out') {
      e.stopPropagation()
      return
    }
    // 预订/表单抽屉打开时方块不可拖（点击交给 onClick 提示或切换详情）
    if (booking !== null || formDrawerOpen()) {
      e.stopPropagation()
      return
    }
    e.preventDefault()
    // 方块拖动与行级「拖选多天」互斥：不让事件冒泡到 .cal-room
    e.stopPropagation()
    const startX = e.clientX
    const startY = e.clientY
    let moved = false
    let ghost: HTMLDivElement | null = null
    // grabOffset：指针相对方块原点的偏移，让幽灵块跟着手指走而不是中心吸附
    let grabDX = 0
    let grabDY = 0
    const el = document.querySelector(`.cal-block[data-res-id="${block.id}"]`) as HTMLElement | null
    if (!el) return

    const onMove = (ev: PointerEvent) => {
      if (!ghost) {
        if (Math.abs(ev.clientX - startX) < 5 && Math.abs(ev.clientY - startY) < 5) return
        moved = true
        const rect = el.getBoundingClientRect()
        grabDX = startX - rect.left
        grabDY = startY - rect.top
        el.style.opacity = '.35'
        ghost = el.cloneNode(true) as HTMLDivElement
        ghost.style.cssText += `position:fixed;z-index:99;pointer-events:none;margin:0;width:${el.offsetWidth}px;height:${rect.height}px;box-shadow:var(--shadow-drag);opacity:.92;`
        document.body.appendChild(ghost)
      }
      // 跟随指针：不用 transform（偏移大时 CSS transition 的 transform 会导致明显延迟）
      ghost.style.left = `${ev.clientX - grabDX}px`
      ghost.style.top = `${ev.clientY - grabDY}px`
      dragRef.current = { block, ghost, offsetX: 0 }

      // 指针下的目标行（幽灵块 pointer-events:none，不会挡住 elementFromPoint）
      const tRow = document.elementFromPoint(ev.clientX, ev.clientY)?.closest('.cal-room') as HTMLElement | null
      const hitId = tRow?.dataset.roomId
      setDragOverRoom(hitId ? Number(hitId) : null)
    }
    const onUp = (ev: PointerEvent) => {
      document.removeEventListener('pointermove', onMove)
      document.removeEventListener('pointerup', onUp)
      document.removeEventListener('pointercancel', onCancel)
      ghost?.remove()
      el.style.opacity = ''
      setDragOverRoom(null)
      if (!moved) return
      // 任何拖动都吞掉紧随其后的 click
      justDraggedRef.current = true
      window.setTimeout(() => { justDraggedRef.current = false }, 350)
      if (!dragRef.current) return
      dragRef.current = null
      if (!calRef.current) return

      const g = calGeom()
      if (!g) return
      const curDays = board.data?.day_list.length ?? days
      const rawCol = Math.floor((ev.clientX - g.left - g.labW) / g.cellW)
      // 落点在左侧房型/房号列（rawCol < 0）时沿用原入住列，只换房不把日期改到过去
      const col = rawCol < 0
        ? block.col_start
        : Math.max(0, Math.min(Math.max(0, curDays - block.nights), rawCol))
      const tRow = document.elementFromPoint(ev.clientX, ev.clientY)?.closest('.cal-room') as HTMLElement | null

      // 目标行按 data-room-id 数值匹配（不能用 .cal-lab 的 textContent：脏房标签带「设净」按钮，
      // textContent = 房号+设净，永远匹配不上 → 脏房拖放静默失败的 bug）
      const hitId = tRow?.dataset.roomId
      let targetRoom: BoardRoom | null = null
      if (hitId) {
        for (const g of board.data?.groups ?? []) {
          const hit = g.rooms.find(r => r.id === Number(hitId))
          if (hit) { targetRoom = hit; break }
        }
      }
      if (!targetRoom) { toast('未识别到目标房间'); return }
      if (targetRoom.status === 'maintenance' || targetRoom.notes.includes('维修')) {
        toast('维修中的客房不可调入')
        return
      }
      // 钟点房：改日期才拦（后端同口径），纯换房放行（只传 room_id，不携带日期字段）
      if (block.stay_type === 'hourly' && col !== block.col_start) {
        toast('钟点房预订不可改期，如需调整请延住或重新开单')
        return
      }
      if (targetRoom.id === room.id && col === block.col_start) return

      if (block.stay_type === 'hourly') {
        moveMut.mutate({
          id: block.id,
          body: { room_id: targetRoom.id },
          label: `${block.guest_name}：${room.number} → ${targetRoom.number}（钟点 ${block.hours ?? 0} 小时）`,
        })
        return
      }

      const newIn = (board.data?.day_list[col] ?? {}).date!
      // 必须使用真实住期 stayNights(block)，不能用窗口裁剪后的 block.nights，防止跨边界长住单被截断
      const realNights = stayNights(block)
      const newOut = addDaysIso(newIn, realNights)
      moveMut.mutate({
        id: block.id,
        body: { room_id: targetRoom.id, check_in: newIn, check_out: newOut },
        label: `${block.guest_name}：${room.number} → ${targetRoom.number}，${md(newIn)} 起 ${realNights} 晚`,
      })
    }
    const onCancel = () => {
      document.removeEventListener('pointermove', onMove)
      document.removeEventListener('pointerup', onUp)
      document.removeEventListener('pointercancel', onCancel)
      ghost?.remove()
      el.style.opacity = ''
      setDragOverRoom(null)
      dragRef.current = null
    }
    document.addEventListener('pointermove', onMove)
    document.addEventListener('pointerup', onUp)
    document.addEventListener('pointercancel', onCancel)
  }

  const moveMut = useMutation({
    mutationFn: (p: { id: number; body: { room_id: number; check_in?: string; check_out?: string }; label: string }) =>
      api.patch(`/api/reservations/${p.id}`, p.body),
    onSuccess: (_d, p) => toast(`已调整：${p.label}`),
    onError: (e: any) => toast(e.message ?? '调整失败'),
    onSettled: invalidate,
  })

  /* ---------- 点击空白格 → 直接预订 ---------- */
  const onCalClick = (e: React.MouseEvent, room: BoardRoom) => {
    if (justDraggedRef.current) return
    // 退房角标：点击展开/收起明细卡（角标自身 onClick 已 stopPropagation，此处兜底）
    if ((e.target as HTMLElement).closest('.cal-dep')) return
    if ((e.target as HTMLElement).closest('.cal-block')) {
      // 预订抽屉开着：点方块提示先完成开单；表单抽屉开着：忽略，防误触
      if (booking !== null) toast('正在开单，请先提交或关闭右侧预订抽屉')
      return
    }
    // 房型 / 房号标签区只显示房型 / 房号 / 设净设脏，不触发开单（曾因冒泡被夹到最左列误开单）
    if ((e.target as HTMLElement).closest('.cal-lab') || (e.target as HTMLElement).closest('.cal-type-col')) return
    if (room.status === 'maintenance' || room.notes.includes('维修')) {
      toast(`${room.number} 维修中，暂不可预订`)
      return
    }
    if (!calRef.current) return
    const date = board.data?.day_list[colAt(e.clientX)]?.date
    if (!date) return
    if (formDrawerOpen()) return
    setVacantRoom(null)
    setDetailRes(null)
    addBookingLine(toRoom(room), date, 1)
  }

  /** 指针 X 坐标 → 日历列号（0..curDays-1）。按实测几何换算（见 calGeom），滚动中每次重取。 */
  const colAt = (clientX: number) => {
    const g = calGeom()
    if (!g) return 0
    const curDays = board.data?.day_list.length ?? days
    const col = Math.floor((clientX - g.left - g.labW) / g.cellW)
    return Math.max(0, Math.min(curDays - 1, col))
  }

  /* ---------- 按住空白格横向拖选多天 → 松手按选中天数开单 ---------- */
  const onCalPointerDown = (e: React.PointerEvent, room: BoardRoom) => {
    // 只支持鼠标（触屏/触控板保持单击开单，避免与滚动打架）
    if (e.button !== 0 || e.pointerType !== 'mouse') return
    const target = e.target as HTMLElement
    if (target.closest('.cal-block') || target.closest('.cal-dep') || target.closest('.cal-lab') || target.closest('.cal-type-col') || target.closest('.cal-setclean') || target.closest('.cal-setdirty')) return
    // 表单抽屉打开时不启动拖选（防误触）；预订抽屉打开时允许——拖选 = 追加一行
    if (formDrawerOpen()) return
    if (room.status === 'maintenance' || room.notes.includes('维修')) return

    const startCol = colAt(e.clientX)
    const startX = e.clientX
    const startY = e.clientY
    let active = false

    const onMove = (ev: PointerEvent) => {
      if (!active) {
        if (Math.abs(ev.clientX - startX) < 5 && Math.abs(ev.clientY - startY) < 5) return
        active = true
        setCalSel({ roomId: room.id, from: startCol, to: startCol })
      }
      setCalSel({ roomId: room.id, from: startCol, to: colAt(ev.clientX) })
    }
    const onUp = (ev: PointerEvent) => {
      document.removeEventListener('pointermove', onMove)
      document.removeEventListener('pointerup', onUp)
      document.removeEventListener('pointercancel', onCancel)
      setCalSel(null)
      if (!active) return   // 纯点击：交给 onClick 按 1 晚开单
      // 拖选后浏览器会补发 click，复用拖动门闩吞掉
      justDraggedRef.current = true
      window.setTimeout(() => { justDraggedRef.current = false }, 350)

      const to = colAt(ev.clientX)
      const from = Math.min(startCol, to)
      const nights = Math.abs(to - startCol) + 1
      const date = board.data?.day_list[from]?.date
      if (!date) return
      setVacantRoom(null)
      setDetailRes(null)
      addBookingLine(toRoom(room), date, nights)
    }
    const onCancel = () => {
      document.removeEventListener('pointermove', onMove)
      document.removeEventListener('pointerup', onUp)
      document.removeEventListener('pointercancel', onCancel)
      setCalSel(null)
    }
    document.addEventListener('pointermove', onMove)
    document.addEventListener('pointerup', onUp)
    document.addEventListener('pointercancel', onCancel)
  }

  /* ---------- 多房预订行管理 ---------- */
  /** 追加一行预订（房 + 入住日 + 天数）；已开预订抽屉则累积，同房重叠时段拒绝 */
  const addBookingLine = (lineRoom: Room, checkIn: string, nights: number) => {
    if (booking) {
      // 同一房间且日期区间重叠 → 拒绝（半开区间：checkIn < existOut && existIn < checkOut）
      const newOut = addDaysIso(checkIn, nights)
      const dup = booking.lines.some(l => {
        if (l.room.id !== lineRoom.id) return false
        const lOut = addDaysIso(l.checkIn, l.nights)
        return checkIn < lOut && l.checkIn < newOut
      })
      if (dup) {
        toast(`${lineRoom.room_number} 在 ${md(checkIn)} 起的时段已在本单里，请换房间或调整日期`)
        return
      }
      setBooking({ lines: [...booking.lines, { room: lineRoom, checkIn, nights, totalText: String(round2(nights * lineRoom.base_price)), unitRef: null }] })
    } else {
      setBooking({ lines: [{ room: lineRoom, checkIn, nights, totalText: String(round2(nights * lineRoom.base_price)), unitRef: null }] })
    }
  }

  /* ---------- 已加入订单的日历高亮 ---------- */
  /** 预订抽屉未提交的行 → 该房在当前窗口内的高亮区间（列号+跨度；窗外部分裁剪，完全窗外不渲染） */
  const bookingHighlights = (roomId: number): { idx: number; col: number; span: number }[] => {
    const dayList = board.data?.day_list
    if (!booking || !dayList?.length) return []
    const nDays = dayList.length
    const wEnd = addDaysIso(dayList[0].date, nDays)   // 半开区间：wEnd 当天已在窗外
    return booking.lines.flatMap((l, idx) => {
      if (l.room.id !== roomId) return []
      const out = addDaysIso(l.checkIn, l.nights)
      if (out <= dayList[0].date || l.checkIn >= wEnd) return []
      // 起点：入住日在窗口内取其列号；更早（「前一天」移走窗口）则从第 0 列起
      const col = dayList.findIndex(d => d.date === l.checkIn)
      const startCol = col >= 0 ? col : 0
      // 终点列（不含）：离店日与窗口末取小者
      const endCol = out >= wEnd ? nDays : dayList.findIndex(d => d.date === out)
      const span = endCol - startCol
      return span > 0 ? [{ idx, col: startCol, span }] : []
    })
  }

  /* ---------- 直接预订（多房：逐行 POST，任一行失败即中止，已成功的不回滚） ---------- */
  const bookMut = useMutation({
    mutationFn: async (p: {
      guest_name: string; guest_phone: string; channel_id: number | null; notes: string
      /** 每行独立提交体：房号/日期/单价/整单总价/天数已在 BookDrawer 内折算 */
      lines: { room_id: number; check_in: string; check_out: string; rate: number; total_amount: number; nights: number; stay_type: 'normal' | 'hourly'; hours: number }[]
      /** 预收款（选填）：只随第一行提交（一单收一次） */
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
            // 预收款只随第一行（多间预订一单收一次，不逐间重复入账）
            ...(i === 0 && p.deposit ? {
              deposit_amount: p.deposit.amount, deposit_method: p.deposit.method, deposit_remark: p.deposit.remark,
            } : {}),
          })
          created.push(r)
        } catch (e: any) {
          const roomNo = booking?.lines[i]?.room.room_number ?? `第 ${i + 1} 间`
          throw Object.assign(e ?? new Error('创建失败'), {
            createdCount: created.length,
            friendly: `第 ${i + 1} 间（${roomNo}）失败：${e?.message ?? '创建失败'}；前面 ${created.length} 间已创建成功`,
          })
        }
      }
      return created
    },
    onSuccess: (rs) => {
      // 连住自动并入：本次开单没有新建订单，而是扩了该客人已有的相邻单
      const absorbed = rs.filter(r => r.merged)
      const created = rs.filter(r => !r.merged)
      const parts: string[] = []
      if (created.length) parts.push(`已创建 ${created.length} 间预订：${created.map(r => `${r.room_number}(${md(r.check_in)}–${md(r.check_out)})`).join('、')}`)
      absorbed.forEach(r => parts.push(`已并入连住订单 ${r.code}（${md(r.check_in)}–${md(r.check_out)} · ${r.nights} 晚）`))
      toast(parts.join('；'))
      setBooking(null)
      invalidate()
    },
    onError: (e: any) => {
      toast(e.friendly ?? e.message ?? '创建失败')
      // 部分成功时移除已创建的行、清空押金（第 1 间已入账防重提重复扣押金）并刷新房态盘
      const done = Number(e?.createdCount ?? 0)
      if (done > 0) {
        setBooking(prev => (prev && prev.lines.length > done ? { lines: prev.lines.slice(done) } : null))
        setDepositResetTick(v => v + 1)
        invalidate()
      }
    },
  })

  /* ---------- 房态操作 ---------- */
  const statusMut = useMutation({
    mutationFn: (p: { room_id: number; status: string; label: string }) =>
      api.patch(`/api/rooms/${p.room_id}`, { status: p.status }),
    onSuccess: (_d, p) => { toast(p.label); invalidate() },
    onError: (e: any) => toast(e.message ?? '操作失败'),
  })

  /* ---------- 退房 / 延住 / 取消 ---------- */
  const resMut = useMutation({
    mutationFn: (p: { path: string; body?: any; label: string }) =>
      api.post(`/api/reservations/${p.path}`, p.body ?? {}),
    onSuccess: (_d, p) => {
      toast(p.label)
      setDetailRes(null)
      invalidate()
    },
    onError: (e: any) => toast(e.message ?? '操作失败'),
  })

  /* ---------- 办理入住（预订详情弹层内） ---------- */
  const checkinMut = useMutation({
    mutationFn: (p: { body: { room_id: number; amount_received: number; payment_method: string }; label: string }) =>
      api.post(`/api/reservations/${checkinRes!.id}/check-in`, p.body),
    onSuccess: (_d, p) => {
      toast(p.label)
      setCheckinRes(null)
      setDetailRes(null)
      invalidate()
    },
    onError: (e: any) => toast(e.message ?? '入住失败'),
  })

  /* ---------- 延住（详情弹层 / ExtendDialog） ---------- */
  const extendMut = useMutation({
    mutationFn: (p: { id: number; body: { nights: number; hours: number; rate: number; total_amount?: number } }) =>
      api.post(`/api/reservations/${p.id}/extend`, p.body),
    onSuccess: (_d, p) => {
      toast(p.body.hours > 0 ? `已延住 ${p.body.hours} 小时` : `已延住 ${p.body.nights} 晚，应收已追加到账单`)
      setExtendRes(null)
      setDetailRes(null)
      invalidate()
    },
    onError: (e: any) => toast(e.message ?? '延住失败'),
  })

  /* ---------- 统一编辑（登记信息 + 实收总额，一次提交两个接口） ---------- */
  const editMut = useMutation({
    mutationFn: async (p: { id: number; reg: RegistrationBody; paid: PaidTotalBody }) => {
      await api.patch<Reservation>(`/api/reservations/${p.id}/registration`, p.reg)
      await api.patch<Reservation>(`/api/reservations/${p.id}/paid-total`, p.paid)
    },
    onSuccess: () => {
      toast('登记信息与实收已更新')
      setEditRes(null)
      setDetailRes(null)
    },
    onError: (e: any) => toast(e.message ?? '保存失败'),
    // 即使第二次请求（paid-total）失败，第一次（registration）可能已生效，统一失效刷新防止界面脏数据
    onSettled: invalidate,
  })

  /* ---------- 撤销入住（退回已确认、房态转空脏，收款保留） ---------- */
  const undoMut = useMutation({
    mutationFn: (p: { id: number; label: string }) =>
      api.post<Reservation>(`/api/reservations/${p.id}/undo-check-in`),
    onSuccess: (_d, p) => {
      toast(p.label)
      setUndoRes(null)
      setDetailRes(null)
      invalidate()
    },
    onError: (e: any) => toast(e.message ?? '撤销失败'),
  })

  /* ---------- 撤销退房（退回在住、房态恢复，收款保留） ---------- */
  const undoOutMut = useMutation({
    mutationFn: (p: { id: number; label: string }) =>
      api.post<Reservation>(`/api/reservations/${p.id}/undo-check-out`),
    onSuccess: (_d, p) => {
      toast(p.label)
      setUndoOutRes(null)
      setDetailRes(null)
      invalidate()
    },
    onError: (e: any) => toast(e.message ?? '撤销退房失败'),
  })

  /* ---------- 更正实收（仅已退房：在住的实收已并入「编辑」抽屉） ---------- */
  const paidMut = useMutation({
    mutationFn: (p: { id: number; body: PaidTotalBody }) =>
      api.patch<Reservation>(`/api/reservations/${p.id}/paid-total`, p.body),
    onSuccess: () => {
      toast('实收总额已更正')
      setPaidRes(null)
      qc.invalidateQueries({ queryKey: ['folio'] })
      invalidate()
    },
    onError: (e: any) => toast(e.message ?? '更正失败'),
  })

  /* ---------- 收款 / 删除收款（订单详情折叠区；详情保持打开，金额三栏实时刷新） ---------- */
  const addPayMut = useMutation({
    mutationFn: (p: { id: number; method: string; amount: number; remark: string }) =>
      api.post(`/api/reservations/${p.id}/payments`, { method: p.method, amount: p.amount, remark: p.remark }),
    onSuccess: () => {
      toast('收款成功，已计入订单账目')
      setPayAdd(false)
      invalidate()
      qc.invalidateQueries({ queryKey: ['reservation-logs'] }) // 日志 tab 立即可见新留痕
    },
    onError: (e: any) => toast(e.message ?? '收款失败'),
  })
  const delPayMut = useMutation({
    mutationFn: (p: { rid: number; pid: number }) =>
      api.delete(`/api/reservations/${p.rid}/payments/${p.pid}`),
    onSuccess: () => {
      toast('已删除该笔收款，余额已重算')
      setDelPay(null)
      invalidate()
      qc.invalidateQueries({ queryKey: ['reservation-logs'] })
    },
    onError: (e: any) => toast(e.message ?? '删除失败'),
  })

  /* ---------- 编辑预订（待确认 / 已确认：客人、日期天数、总价、来源备注） ---------- */
  const adjustMut = useMutation({
    mutationFn: (p: { id: number; body: { guest_name?: string; guest_phone?: string; check_in?: string; check_out?: string; rate?: number; channel_id?: number | null; notes?: string } }) =>
      api.patch<Reservation>(`/api/reservations/${p.id}`, p.body),
    onSuccess: () => {
      toast('预订已更新')
      setAdjustRes(null)
      qc.invalidateQueries({ queryKey: ['reservation'] })
      qc.invalidateQueries({ queryKey: ['reservations'] })
      invalidate()
    },
    onError: (e: any) => toast(e.message ?? '保存失败'),
  })

  /* ---------- 连住合并（浮卡「合并为一笔」：多笔单晚 → 一笔普通多晚订单） ---------- */
  const chainMergeMut = useMutation({
    mutationFn: (ids: number[]) => api.post<Reservation>('/api/reservations/merge-chain', { ids }),
    onSuccess: (keep) => {
      toast(`已合并为一笔：${keep.code} · ${md(keep.check_in)}–${md(keep.check_out)} · 共 ${keep.nights} 晚`)
      setChainMerge(null)
      setChain(null)
      invalidate()
      // 合并后就是普通订单：直接开它的详情抽屉（与点多晚方块的行为一致）
      setDetailRes({ id: keep.id } as Reservation)
    },
    onError: (e: any) => toast(e.message ?? '合并失败'),
  })

  // 撤销弹层要展示真实已收金额：取账目接口的 total_paid（不能用房价推算）
  const undoFolio = useQuery({
    queryKey: ['folio', undoRes?.id],
    enabled: undoRes !== null,
    queryFn: () => api.get<Folio>(`/api/reservations/${undoRes!.id}/folio`),
  })

  // 详情弹层展示「已收 / 撤销退房弹层 / 更正实收」都依赖账目
  const detailFolio = useQuery({
    queryKey: ['folio', detailRes?.id],
    enabled: detailRes !== null,
    queryFn: () => api.get<Folio>(`/api/reservations/${detailRes!.id}/folio`),
  })
  const undoOutFolio = useQuery({
    queryKey: ['folio', undoOutRes?.id],
    enabled: undoOutRes !== null,
    queryFn: () => api.get<Folio>(`/api/reservations/${undoOutRes!.id}/folio`),
  })
  const paidFolio = useQuery({
    queryKey: ['folio', paidRes?.id],
    enabled: paidRes !== null,
    queryFn: () => api.get<Folio>(`/api/reservations/${paidRes!.id}/folio`),
  })

  /* ---------- 预订操作日志（订单详情第二个 tab，懒加载；staleTime 0 确保操作后立即可见） ---------- */
  const logsQuery = useQuery({
    queryKey: ['reservation-logs', detailRes?.id],
    enabled: detailRes !== null && orderTab === 'logs',
    queryFn: () => api.get<OpLog[]>(`/api/reservations/${detailRes!.id}/logs`),
    staleTime: 0,
  })

  // 打开详情抽屉时重置 tab 与折叠区（每次都从「订单详情」页进入）
  useEffect(() => {
    if (detailRes !== null) {
      setOrderTab('detail')
      setPayFoldOpen(true)
      setOtherFoldOpen(false)
    }
  }, [detailRes])

  /* ---------- 订单详情派生数据（金额三栏 / 房卡 / 折叠账目） ---------- */
  const detailR = resQuery.data ?? null
  const detailFolioData = detailFolio.data ?? null
  const orderRoomCharge = detailFolioData
    ? detailFolioData.items.filter(x => x.category === 'room_charge').reduce((s, x) => s + x.amount, 0)
    : 0
  const orderOtherItems = detailFolioData
    ? detailFolioData.items.filter(x => x.category !== 'room_charge')
    : []
  const orderOtherTotal = orderOtherItems.reduce((s, x) => s + x.amount, 0)
  /* 分段计价（连住合并 / 合并后再延住）：房费合计 ≠ 单价 × 晚数 → 房卡副行提示，
     单价只对其中一段成立，不能拿它乘整段晚数去讲价 */
  const orderRateBased = detailR
    ? round2(detailR.rate * (detailR.stay_type === 'hourly' ? detailR.hours : detailR.nights))
    : 0
  const orderSegmented = detailFolioData !== null && Math.abs(orderRoomCharge - orderRateBased) > 0.005

  /* ---------- 按房缓存布局（拖选/拖动高亮更新时不再整盘重算 layoutRoomBlocks） ---------- */
  const layoutByRoom = useMemo(() => {
    const map = new Map<number, ReturnType<typeof layoutRoomBlocks>>()
    for (const g of board.data?.groups ?? []) {
      for (const rm of g.rooms) {
        map.set(rm.id, layoutRoomBlocks(rm.blocks))
      }
    }
    return map
  }, [board.data])

  /* ---------- 渲染 ---------- */
  if (board.isLoading) return <Spinner />
  if (board.isError || !board.data) {
    return (
      <div className="card card-pad" style={{ textAlign: 'center', padding: '48px 24px' }}>
        <p className="hint warn" style={{ marginBottom: 14 }}>
          房态盘加载失败：{(board.error as any)?.message ?? '请检查网络后重试'}
        </p>
        <button type="button" className="btn btn-primary btn-sm" onClick={() => void board.refetch()}>
          重新加载
        </button>
      </div>
    )
  }
  const bd = board.data
  const channelList = channels.data ?? []

  return (
    <>
      <div className="filter-bar">
        <Segmented
          value={view}
          options={[{ key: 'cal', label: '日历' }, { key: 'grid', label: '单日网格' }]}
          onChange={setView}
        />
        <div className="cal-src-legend">
          {channelList.map(c => <span key={c.id}><i style={{ background: c.color }} />{c.name}</span>)}
        </div>
        {canSearch && (
          <RoomsSearchBox
            onSelectOrder={(r) => {
              if (booking !== null) { toast('正在开单，请先提交或关闭右侧预订抽屉'); return }
              if (formDrawerOpen()) return
              setGuestDetailId(null)
              setVacantRoom(null)
              setDetailRes({ id: r.id } as Reservation)
            }}
            onSelectGuest={(g) => {
              if (booking !== null) { toast('正在开单，请先提交或关闭右侧预订抽屉'); return }
              if (formDrawerOpen()) return
              setDetailRes(null)
              setVacantRoom(null)
              setGuestDetailId(g.id)
            }}
          />
        )}
      </div>

      {view === 'cal' ? (
        <div>
      {/* 日历板拆成两层：
          ① .cal-head-wrap = 日期表头，**在横向滚动容器外面**，所以 sticky 相对页面生效——
             页面照常纵向滚动（一行不少），滚到表头贴住顶栏下沿才停住；
          ② .cal-scroll = 板体，只横向滚动（不再自带纵向滚动、不再内联高度）。
          两层同宽同 grid-template-columns，1fr 逐列解析一致；横滚位移由 JS 同步给表头。 */}
      <div className="cal-board" style={{ ['--cal-days' as any]: bd.day_list.length }}>
      <div className="cal-head-wrap" ref={calHeadRef}>
        <div className="cal" ref={headCalRef}>
          <div className="cal-row cal-head">
            <div className="cal-corner" ref={headCornerRef}>
              <div className="cal-corner-top">
                <button
                  type="button"
                  className="cal-corner-date"
                  onClick={() => setRangeOpen(true)}
                  title="点击选择日期或自定义时间范围"
                >
                  <span>{bd.start}</span>
                  <Calendar size={13} aria-hidden="true" />
                </button>
                <button
                  type="button"
                  className="cal-today-btn"
                  onClick={() => {
                    setStart(addDaysIso(todayIso(), days >= 4 ? -2 : 0))
                    calScrollRef.current?.scrollTo({ left: 0 })
                  }}
                  title="回到今天"
                >今</button>
              </div>
              <div className="cal-corner-nav">
                <button
                  type="button"
                  className="cal-nav-arrow"
                  aria-label="上一周期"
                  title={`往前翻 ${days} 天`}
                  onClick={() => setStart(addDaysIso(start, -days))}
                >
                  <ChevronLeft size={13} />
                </button>
                <button
                  type="button"
                  className="cal-corner-range"
                  onClick={() => setRangeOpen(true)}
                  title={`共 ${bd.days} 天 · 点击自定义时间范围`}
                >
                  {bd.day_list.length === 1
                    ? md2(bd.start)
                    : `${md2(bd.start)} - ${md2(bd.day_list[bd.day_list.length - 1].date)}`}
                </button>
                <button
                  type="button"
                  className="cal-nav-arrow"
                  aria-label="下一周期"
                  title={`往后翻 ${days} 天`}
                  onClick={() => setStart(addDaysIso(start, days))}
                >
                  <ChevronRight size={13} />
                </button>
              </div>
            </div>
            {bd.day_list.map(d => (
              <div key={d.date} className={`cal-h${d.is_today ? ' today' : ''}${['五', '六'].includes(d.weekday) ? ' wknd' : ''}`}>
                <span className="dt">{d.is_today ? '今天' : md(d.date)}</span>
                <span className="wk">{d.weekday}</span>
              </div>
            ))}
          </div>
        </div>
      </div>
      <div className="cal-scroll" ref={calScrollRef}>
        <div className="cal" ref={calRef}>
          <div className="cal-row cal-remain">
            <div className="cal-remain-left">
              <span className="rl-type">房型</span>
              <span className="rl-num">房号</span>
            </div>
            {bd.remain.map((n, i) => <div key={i} className="rc">剩<b>{n}</b>间</div>)}
          </div>

          {bd.groups.map(g => (
            <div key={g.room_type_id} className="cal-type-group">
              <div
                className="cal-type-col"
                title={`${g.name}${g.rooms[0]?.floor ? ` · ${g.rooms[0].floor}F` : ''} · 共 ${g.rooms.length} 间`}
              >
                <span className="cal-type-name">{g.name}</span>
              </div>
              <div className="cal-type-rows">
              {g.rooms.map(room => {
                const layout = layoutByRoom.get(room.id) ?? { lanes: [], deps: [] }
                // 同列是否已有在住钟点方块：决定退房角标要不要缩成迷你号（86px 窄格放不下整尺寸）
                const liveHourlyAt = (col: number) => layout.lanes.some(({ b, span }) =>
                  b.col_start <= col && col < b.col_start + span
                  && b.stay_type === 'hourly' && b.status !== 'checked_out')
                const canToggle = room.status === 'vacant_dirty' || room.status === 'maintenance' || room.status === 'vacant_clean'
                return (
                <div
                  key={room.id}
                  data-room-id={room.id}
                  className={`cal-row cal-room${dragOverRoom === room.id ? ' drag-over' : ''}`}
                  onPointerDown={(e) => onCalPointerDown(e, room)}
                  onClick={(e) => onCalClick(e, room)}
                >
                  <div className={`cal-lab${room.status === 'vacant_dirty' ? ' dirty' : room.status === 'maintenance' ? ' maint' : ''}${canToggle ? ' has-toggle' : ''}`}>
                    <span className="cal-room-no">{room.number}</span>
                    {room.status === 'vacant_dirty' && (
                      <span className="cal-dirty-ico" aria-hidden="true">
                        <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" strokeWidth={2.1} strokeLinecap="round" strokeLinejoin="round">
                          <path d="m16 22-1-4" />
                          <path d="M19 13.99a1 1 0 0 0 1-1V12a2 2 0 0 0-2-2h-3a1 1 0 0 1-1-1V4a2 2 0 0 0-4 0v5a1 1 0 0 1-1 1H6a2 2 0 0 0-2 2v.99a1 1 0 0 0 1 1" />
                          <path d="M5 14h14l1.973 6.767A1 1 0 0 1 20 22H4a1 1 0 0 1-.973-1.233z" />
                          <path d="m8 22 1-4" />
                        </svg>
                      </span>
                    )}
                    {/* 脏/维修房 → 「设净」；净房 → 「设脏」（悬停显现于房号下方，均不触发行开单） */}
                    {(room.status === 'vacant_dirty' || room.status === 'maintenance') && (
                      <button
                        className="cal-setclean"
                        title={room.status === 'maintenance' ? '完成维修并设为净房' : '已退房 / 待清洁：点击设为净房'}
                        onClick={(e) => {
                          e.stopPropagation()
                          statusMut.mutate({
                            room_id: room.id, status: 'vacant_clean',
                            label: `${room.number} 已设为净房${room.status === 'maintenance' ? '（维修完成）' : ''}`,
                          })
                        }}
                      >设净</button>
                    )}
                    {room.status === 'vacant_clean' && (
                      <button
                        className="cal-setdirty"
                        title="干净房被弄脏时标记为空脏（待清洁）"
                        onClick={(e) => {
                          e.stopPropagation()
                          statusMut.mutate({
                            room_id: room.id, status: 'vacant_dirty',
                            label: `${room.number} 已设为脏房（待清洁）`,
                          })
                        }}
                      >设脏</button>
                    )}
                  </div>
                  {/* 已加入预订抽屉（未提交）的房间+日期区间：实线蓝框高亮，随抽屉内增删行/改天数实时联动 */}
                  {bookingHighlights(room.id).map(({ idx, col, span }) => (
                    <div key={idx} className="cal-added" style={{ gridColumn: `${col + 2} / span ${span}` }} />
                  ))}
                  {room.status === 'maintenance' || room.notes.includes('维修') ? (
                    <div className="cal-maint">维修{room.notes ? ` · ${room.notes}` : ''}</div>
                  ) : (
                    <>
                      {/* 真方块（在住/未来/多晚存根）：同列重叠 ≤2 笔，上下分轨（行高恒定 52px）。
                          连住合并长条（chain）= 同一客人首尾相接的多笔，点开逐笔明细逐笔办操作 */}
                      {layout.lanes.map(({ b, span, lane }) => {
                        const cls = b.status === 'checked_in' ? 'stay'
                          : b.status === 'checked_out' ? 'past' : 'future'
                        const hourly = b.stay_type === 'hourly'
                        // 钟点房用右上角钟表图标表达（不再写「· 钟点」文字）；退房后图标撤掉，
                        // 该格回到既有「提前退房」角标（当日退的钟点房本来就走 layout.deps，不画方块）
                        const hourlyLive = hourly && b.status !== 'checked_out'
                        // 已到时（购买小时数用完）：整块变红 + 钟表换闹钟轻脉冲；
                        // 延住（hours 累加）会自动后移到时，超时态随之解除
                        const overtime = hourlyLive && (b.overtime_minutes ?? 0) > 0
                        // 欠/超徽章（与下面的渲染条件同口径）：钟点方块要按它给姓名让出额外宽度
                        const hasBadge = (b.status === 'checked_in' || b.status === 'checked_out') && b.balance_due > 0
                          || b.paid_total > b.items_total
                        // 本列还有已退房角标 → 第二行右侧给它让位（角标同时缩成迷你号）
                        const colHasDep = layout.deps.some(d => d.col >= b.col_start && d.col < b.col_start + span)
                        const chained = !!b.chain?.length
                        // lane 已在 layoutRoomBlocks 里映射好：0=整行无类，1/2=上下轨 lane-1/lane-2
                        const laneCls = lane > 0 ? ` lane-${lane}` : ''
                        return (
                          <div
                            key={b.id}
                            className={`cal-block ${cls}${hourlyLive ? ' hourly' : ''}${overtime ? ' overtime' : ''}${hourlyLive && hasBadge ? ' has-badge' : ''}${hourlyLive && colHasDep ? ' has-dep' : ''}${b.truncated && b.stub_cut ? ' truncated' : ''}${laneCls}${chained ? ' chain' : ''}`}
                            data-res-id={b.id}
                            style={{ gridColumn: `${b.col_start + 2} / span ${span}`, ['--src' as any]: b.channel_color }}
                            onPointerEnter={(e) => scheduleHoverCard(e, b, room.number, room.room_type_name)}
                            onPointerLeave={clearHoverCard}
                            onPointerDown={(e) => {
                              clearHoverCard()
                              // 合并长条不对应单笔订单：禁止拖动（要改期请点开明细逐笔调整）
                              if (chained) { e.stopPropagation(); return }
                              onBlockPointerDown(e, b, room)
                            }}
                            onClick={(e) => {
                              clearHoverCard()
                              if (justDraggedRef.current) return
                              // 预订抽屉开着：点方块提示先完成开单并阻止冒泡（防止父行 onCalClick 重复弹提示）；表单抽屉开着：忽略
                              if (booking !== null) {
                                e.stopPropagation()
                                toast('正在开单，请先提交或关闭右侧预订抽屉')
                                return
                              }
                              if (formDrawerOpen()) {
                                e.stopPropagation()
                                return
                              }
                              if (chained) {
                                e.stopPropagation()
                                // 再点同一条 = 收起；点另一条 = 切换。
                                // 锚点元素必须在事件里同步取出——state updater 延迟到渲染期执行，
                                // 那时 e.currentTarget 已置 null，会把锚点变成 null 导致浮卡立即自行关闭
                                const anchor = e.currentTarget as HTMLElement
                                closeDep()   // 与退房明细卡互斥
                                setChain(prev => prev && prev.anchor === anchor
                                  ? null
                                  : { roomNo: room.number, parts: b.chain!, anchor })
                                return
                              }
                              setDetailRes({ id: b.id } as Reservation)
                            }}
                          >
                            <span className="g">{b.guest_name}{hourly && !hourlyLive ? ' · 钟点' : ''}</span>
                            <span className="s">
                              {hourlyLive
                                // 本列还有退房角标占着右下角：86px 格里放不下「渠道 · 时长」+ 角标，
                                // 退化成旧格式「N 小时」（渠道颜色仍由左侧竖条表达）
                                ? (colHasDep
                                    ? `${b.hours ?? 0} 小时`
                                    : `${b.channel_name}${b.channel_name ? ' · ' : ''}${b.hours ?? 0} 小时`)
                                : hourly ? `${b.hours ?? 0} 小时` : b.channel_name}
                            </span>
                            {/* 钟点房：右上角钟表图标（代替「· 钟点」文字）；退房后不显示，
                                改由该格既有的「退房」角标表达提前退房。
                                已到时换闹钟并轻脉冲（CSS .overtime .cal-hour），tooltip 带超时分钟数 */}
                            {hourlyLive && (
                              <span
                                className="cal-hour"
                                title={overtime
                                  ? `钟点房已到时 · 购买 ${b.hours ?? 0} 小时，已超时 ${b.overtime_minutes} 分钟`
                                  : `钟点房 · ${b.hours ?? 0} 小时`}
                                aria-label={overtime ? `钟点房已到时，超时 ${b.overtime_minutes} 分钟` : `钟点房 ${b.hours ?? 0} 小时`}
                              >
                                {overtime ? <AlarmClock size={13} strokeWidth={2.2} /> : <Clock size={13} strokeWidth={2.2} />}
                              </span>
                            )}
                            {(b.status === 'checked_in' || b.status === 'checked_out') && b.balance_due > 0 && <span className="owe">欠</span>}
                            {/* 超付（实付>应收，不限状态）——「欠」的互斥对位：超付时后端已把 balance_due 钳 0，欠徽章不会同显 */}
                            {b.paid_total > b.items_total && (
                              <span className="over" title={`实付 ${fmtMoney(b.paid_total)} · 超收 ${fmtMoney(round2(b.paid_total - b.items_total))}`}>超</span>
                            )}
                          </div>
                        )
                      })}
                      {/* 当日入住当日退（钟点房/当日往返，不限笔数）：聚合为格角「退房」角标，悬停/点按看明细并可编辑 */}
                      {layout.deps.map(({ col, list }) => {
                        // 同列有真方块（欠/超徽章在方块右上一带）→ 角标让位到右下角，避免盖住欠/超
                        const hasBlock = layout.lanes.some(({ b, span }) => b.col_start <= col && col < b.col_start + span)
                        // 同列那块还是在住钟点房 → 右上角有钟表、右下角有第二行文字，整尺寸角标会压住文字，
                        // 缩成 18px 迷你号（方块上的 .has-dep 已为其让出第二行右侧）
                        const mini = liveHourlyAt(col)
                        return (
                          <button
                            key={`dep-${col}`} type="button" className={`cal-dep${hasBlock ? ' yield' : ''}${mini ? ' dep-mini' : ''}`}
                            style={{ gridColumn: `${col + 2} / span 1` }}
                            aria-label={`${md(bd.day_list[col]?.date ?? '')} 已退 ${list.length} 笔，悬停或点击查看`}
                            onMouseEnter={(e) => openDep(room.number, col, list, e.currentTarget)}
                            onMouseLeave={hideDepSoon}
                            onClick={(e) => {
                              e.stopPropagation()
                              // 预订抽屉开着：先完成开单；表单抽屉开着：忽略（与方块点击守卫同口径）
                              if (booking !== null) { toast('正在开单，请先提交或关闭右侧预订抽屉'); return }
                              if (formDrawerOpen()) return
                              // 单笔聚合：跳过浮卡直接开订单详情（多笔才需要浮卡列表消歧）
                              if (list.length === 1) { closeDep(); setDetailRes({ id: list[0].id } as Reservation); return }
                              toggleDep(room.number, col, list, e.currentTarget)
                            }}
                          >
                            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2.2} strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                              <path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4" />
                              <path d="m16 17 5-5-5-5" />
                              <path d="M21 12H9" />
                            </svg>
                          </button>
                        )
                      })}
                    </>
                  )}
                  {calSel && calSel.roomId === room.id && (
                    <div
                      className="cal-select"
                      style={{
                        gridColumn: `${Math.min(calSel.from, calSel.to) + 2} / span ${Math.abs(calSel.to - calSel.from) + 1}`,
                      }}
                    >{Math.abs(calSel.to - calSel.from) + 1} 晚</div>
                  )}
                </div>
                )
              })}
              </div>
            </div>
          ))}
        </div>
      </div>
      </div>
          <p className="hint mt-16 cal-legend">
            图例：<Badge color="blue">在住</Badge> <Badge color="orange">未来抵店</Badge> · <Badge color="red">欠</Badge> 未结清 · <Badge color="purple">超</Badge> 多收待退 · 灰块 = 已离店（离店日格子只压左 1/3，空白即可售）· 右上角<b style={{ color: 'var(--text-primary)' }}>钟表</b> = 钟点房（第二行「渠道 · 时长」）· <b style={{ color: 'var(--danger-deep)' }}>红块 + 闹钟</b> = 钟点房已到时 · 格角<b style={{ color: 'var(--text-primary)' }}>退房图标</b> = 当日退房（点按看明细）· 方块左缘竖条颜色 = 预订来源
          </p>
        </div>
      ) : (
        /* ---------- 单日网格 ---------- */
        <div>
          <div className="filter-bar">
            <div className="legend">
              <span><i className="lg-clean" />空净 · 可售</span>
              <span><i className="lg-dirty" />空脏 · 待清洁</span>
              <span><i className="lg-occupied" />在住</span>
            </div>
          </div>
          <div className="board">
            {bd.groups.map(g => {
              const byFloor = new Map<number, BoardRoom[]>()
              g.rooms.forEach(r => {
                if (!byFloor.has(r.floor)) byFloor.set(r.floor, [])
                byFloor.get(r.floor)!.push(r)
              })
              return [...byFloor.entries()].map(([floor, list]) => {
                const occ = list.filter(r => r.status === 'occupied').length
                const clean = list.filter(r => r.status === 'vacant_clean').length
                return (
                  <div key={`${g.room_type_id}-${floor}`} className="floor-row">
                    <div className="floor-label">
                      <div className="f">{floor}F</div>
                      <div className="c">{occ} 住 · {clean} 净</div>
                    </div>
                    <div className="rooms">
                      {list.map(r => {
                        const occBlk = r.status === 'occupied' ? r.blocks.find(b => b.status === 'checked_in') : undefined
                        return (
                        <button
                          key={r.id}
                          className={`room ${ROOM_CARD_CLS[r.status] ?? ''}`}
                          onPointerEnter={occBlk ? (e) => scheduleHoverCard(e, occBlk, r.number, r.room_type_name) : undefined}
                          onPointerLeave={occBlk ? clearHoverCard : undefined}
                          onClick={() => {
                            clearHoverCard()
                            if (r.status === 'occupied' && r.current_code) {
                              // 用 blocks 找到在住预订 → 详情
                              if (occBlk) setDetailRes({ id: occBlk.id } as Reservation)
                              else toast('该房间当前无在住预订')
                            } else {
                              setVacantRoom(toRoom(r))
                            }
                          }}
                        >
                          <span className="room-no">{r.number}</span>
                          <span className="room-meta">
                            {r.status === 'occupied'
                              ? `${r.current_guest ?? ''} · ${r.current_check_out ? md(r.current_check_out) : ''} 离`
                              : r.status === 'maintenance' ? `维修${r.notes ? ' · ' + r.notes : ''}`
                              : ROOM_STATUS_LABEL[r.status]}
                          </span>
                        </button>
                        )
                      })}
                    </div>
                  </div>
                )
              }).flat()
            })}
          </div>
        </div>
      )}

      {/* ---------- 直接预订抽屉（多房累积） ---------- */}
      <BookDrawer
        open={booking !== null}
        lines={booking?.lines ?? []}
        channels={channelList}
        busy={bookMut.isPending}
        depositResetTick={depositResetTick}
        onClose={() => setBooking(null)}
        onChangeLines={(lines) => setBooking(lines.length ? { lines } : null)}
        onSubmit={(p) => bookMut.mutate(p)}
      />

      {/* ---------- 空房操作抽屉 ---------- */}
      <Drawer
        open={vacantRoom !== null}
        passthrough
        onClose={() => setVacantRoom(null)}
        title={vacantRoom ? `${vacantRoom.room_number} · ${vacantRoom.room_type_name}` : ''}
        sub={vacantRoom ? `${vacantRoom.floor}楼 · ${ROOM_STATUS_LABEL[vacantRoom.status]}` : ''}
        foot={
          <>
            {vacantRoom?.status === 'maintenance' ? (
              <button
                className="btn btn-primary"
                onClick={() => { statusMut.mutate({ room_id: vacantRoom.id, status: 'vacant_clean', label: `${vacantRoom.room_number} 维修完成，转为空净` }); setVacantRoom(null) }}
              >完成维修</button>
            ) : (
              <>
                {vacantRoom?.status === 'vacant_clean' && (
                  <button
                    className="btn btn-ghost"
                    onClick={() => { statusMut.mutate({ room_id: vacantRoom!.id, status: 'vacant_dirty', label: `${vacantRoom!.room_number} 已设为空脏（待清洁）` }); setVacantRoom(null) }}
                  >设为空脏</button>
                )}
                {vacantRoom?.status === 'vacant_dirty' && (
                  <button
                    className="btn btn-ghost"
                    onClick={() => { statusMut.mutate({ room_id: vacantRoom!.id, status: 'vacant_clean', label: `${vacantRoom!.room_number} 已设为净房` }); setVacantRoom(null) }}
                  >设为净房</button>
                )}
                <button
                  className="btn btn-primary"
                  onClick={() => {
                    const r = vacantRoom!
                    setVacantRoom(null)
                    addBookingLine(r, todayIso(), 1)
                  }}
                >预订此房</button>
              </>
            )}
          </>
        }
      >
        {vacantRoom && (
          <>
            <div className="info-row"><span>房型</span><span>{vacantRoom.room_type_name}</span></div>
            <div className="info-row"><span>基准价</span><span>{fmtMoney(vacantRoom.base_price)} / 晚</span></div>
            <div className="info-row">
              <span>说明</span>
              <span>{vacantRoom.status === 'maintenance' ? '维修完成后点「完成维修」即可恢复可售' : vacantRoom.status === 'vacant_dirty' ? '该房可先预订，也可直接入住（记脏房入住）；整理后点「设为净房」' : '空净房可直接预订或办理入住'}</span>
            </div>
          </>
        )}
      </Drawer>

      {/* ---------- 订单详情抽屉（双 tab：订单详情 / 操作日志；版式对齐 design/prototype/rooms.html） ---------- */}
      <Drawer
          open={detailRes !== null}
          passthrough
          lg
          onClose={() => setDetailRes(null)}
          footClass="order-foot"
          head={
            <div className="dialog-head order-head">
              <div className="order-tabs" role="tablist">
                <button className={orderTab === 'detail' ? 'active' : ''} onClick={() => setOrderTab('detail')}>订单详情</button>
                <button className={orderTab === 'logs' ? 'active' : ''} onClick={() => setOrderTab('logs')}>操作日志</button>
              </div>
              <button className="icon-btn" aria-label="关闭" onClick={() => setDetailRes(null)}><X size={15} /></button>
            </div>
          }
          bodyClass="order-body"
          foot={
            detailR ? (
              <>
                {/* 左：撤销 / 危险操作；右：主操作 */}
                <div className="grp">
                  {(detailR.status === 'pending' || detailR.status === 'confirmed') && (
                    <button className="btn btn-danger-ghost" onClick={() => setCancelRes(detailR)}>取消预订</button>
                  )}
                  {(detailR.status === 'pending' || detailR.status === 'confirmed') && detailR.check_in <= todayIso() && (
                    <button className="btn btn-ghost" onClick={() => setNoShowRes(detailR)}>未到店</button>
                  )}
                  {detailR.status === 'checked_in' && (
                    <button className="btn btn-danger-ghost" onClick={() => { setUndoRes(detailR); setDetailRes(null) }}>撤销入住</button>
                  )}
                  {detailR.status === 'checked_out' && (
                    <button className="btn btn-danger-ghost" onClick={() => { setUndoOutRes(detailR); setDetailRes(null) }}>撤销退房</button>
                  )}
                </div>
                <div className="grp">
                  {detailR.status === 'pending' && (
                    <button className="btn btn-ghost" onClick={() => resMut.mutate({ path: `${detailR.id}/confirm`, label: '预订已确认' })}>确认预订</button>
                  )}
                  {(detailR.status === 'pending' || detailR.status === 'confirmed') && (
                    <button className="btn btn-ghost" onClick={() => { setAdjustRes(detailR); setDetailRes(null) }}>编辑</button>
                  )}
                  {(detailR.status === 'pending' || detailR.status === 'confirmed') && detailR.check_in <= todayIso() && (
                    <button className="btn btn-primary" onClick={() => setCheckinRes(detailR)}>办理入住</button>
                  )}
                  {detailR.status === 'checked_in' && (
                    <>
                      {/* 统一「编辑」抽屉：登记信息与实收同页编辑、一次保存 */}
                      <button className="btn btn-ghost" onClick={() => { setEditRes(detailR); setDetailRes(null) }}>编辑</button>
                      <button className="btn btn-ghost" onClick={() => setExtendRes(detailR)}>延住</button>
                      <button
                        className="btn btn-primary"
                        onClick={() => {
                          api.post<Reservation>(`/api/reservations/${detailR.id}/check-out`, { force: false, payments: [] })
                            .then((res) => {
                              const ref = res?.refund_due ?? 0
                              toast(ref > 0
                                ? `退房完成（多收 ${fmtMoney(ref)}，请核对后在「更正实收」处理）`
                                : '退房完成，房态转空脏')
                              setDetailRes(null)
                              invalidate()
                            })
                            .catch((e: any) => {
                              if (e.status === 409) {
                                // 未结清 → 应用内确认弹层（ConfirmDialog）再强制退房
                                setForceOut({ id: detailR.id, bal: e.data?.detail?.balance_due ?? 0 })
                              } else toast(e.message)
                            })
                        }}
                      >办理退房</button>
                    </>
                  )}
                  {detailR.status === 'checked_out' && (
                    <>
                      {detailR.room_id && detailR.room_status === 'vacant_dirty' && (
                        <button
                          className="btn btn-primary"
                          onClick={() => {
                            statusMut.mutate({
                              room_id: detailR.room_id!, status: 'vacant_clean',
                              label: `${detailR.room_number} 已转为净房`,
                            })
                            setDetailRes(null)
                          }}
                        >转为净房</button>
                      )}
                      <button className="btn btn-ghost" onClick={() => { setPaidRes(detailR); setDetailRes(null) }}>更正实收</button>
                    </>
                  )}
                </div>
              </>
            ) : null
          }
        >
        {detailR && orderTab === 'detail' && detailFolioData && (
          <>
            <div className="order-top">
              <span className="order-guest">
                {detailR.guest_name} {detailR.vip_level && <Badge color="purple">{detailR.vip_level}</Badge>}
              </span>
              <span className="order-badges">
                {detailR.channel_name && (
                  <span className="badge badge-gray">
                    {detailR.channel_color && <span className="dot" style={{ background: detailR.channel_color }} />}
                    {detailR.channel_name}
                  </span>
                )}
                <Badge color={RES_STATUS_BADGE[detailR.status]?.color ?? 'gray'}>{RES_STATUS_BADGE[detailR.status]?.label ?? detailR.status}</Badge>
              </span>
            </div>
            {/* 金额三栏：订单金额 / 已付金额 / 还需付款（口径 = folio 三项合计） */}
            <div className="money3">
              <div><span className="lab">订单金额</span><b className="val accent">{fmtMoney(detailFolioData.total_charge)}</b></div>
              <div><span className="lab">已付金额</span><b className="val accent">{fmtMoney(detailFolioData.total_paid)}</b></div>
              <div>
                <span className="lab">{detailFolioData.total_paid > detailFolioData.total_charge ? '多收待退' : '还需付款'}</span>
                <b className="val danger">
                  {fmtMoney(detailFolioData.total_paid > detailFolioData.total_charge
                    ? round2(detailFolioData.total_paid - detailFolioData.total_charge)
                    : Math.max(0, detailFolioData.balance_due))}
                </b>
                {(detailR.status === 'pending' || detailR.status === 'confirmed') && detailFolioData.balance_due > 0 && (
                  <span className="sub">到店结清</span>
                )}
              </div>
            </div>
            <div className="order-sec">
              <b>房间信息 <span style={{ fontVariantNumeric: 'tabular-nums' }}>{fmtMoney(orderRoomCharge)}</span></b>
              <span className="side">共 1 间房 · 消耗 {detailR.stay_type === 'hourly' ? `${detailR.hours} 小时` : `${detailR.nights} 间夜`}</span>
            </div>
            <div className="room-card">
              <div className="rc-top">
                <span className="rc-name">{detailR.room_type_name}-{detailR.room_number ?? '未分配'}</span>
                <span className="rc-price">{orderRoomCharge > 0 ? fmtMoney(orderRoomCharge) : `${fmtMoney(detailR.rate)}${detailR.stay_type === 'hourly' ? '/小时' : '/晚'}`}</span>
                <Badge color={RES_STATUS_BADGE[detailR.status]?.color ?? 'gray'}>{RES_STATUS_BADGE[detailR.status]?.label ?? detailR.status}</Badge>
              </div>
              <div className="rc-sub">
                {md(detailR.check_in)} – {md(detailR.check_out)} · {detailR.stay_type === 'hourly' ? `钟点 ${detailR.hours} 小时` : `共 ${detailR.nights} 晚`}
                {orderSegmented
                  // 分段计价（连住合并 / 合并后再延住）：单价只对一段成立，只报房费合计
                  ? ` · 分段计价，房费合计 ${fmtMoney(orderRoomCharge)}`
                  : <>{' · '}{fmtMoney(detailR.rate)}{detailR.stay_type === 'hourly' ? ' / 小时' : ' / 晚'}</>}
                {' · '}{detailR.guest_name}{detailR.guest_phone ? ` · ${maskPhone(detailR.guest_phone)}` : ''}
                {/* 提前退房：实住口径与日历灰块截断一致（actual < check_out 才算提前） */}
                {detailR.status === 'checked_out' && detailR.actual_check_out && detailR.actual_check_out < detailR.check_out &&
                  ` · 实住至 ${md(detailR.actual_check_out)}（提前退房，尾段已放出续售）`}
              </div>
            </div>

            {/* 收款金额折叠区（默认展开）：明细 + 行内删除 + ＋收款（全状态可用：预订阶段提前收款，在住/已退补收） */}
            <div className={`fold${payFoldOpen ? ' open' : ''}`}>
              <div className="fold-head" onClick={() => setPayFoldOpen(v => !v)}>
                <span className="arr">▸</span>
                <b>收款金额：<span style={{ fontVariantNumeric: 'tabular-nums' }}>{fmtMoney(detailFolioData.total_paid)}</span></b>
                <span className="side">
                  <button className="link-btn" onClick={(e) => { e.stopPropagation(); setPayAdd(true) }}>＋ 收款</button>
                </span>
              </div>
              {payFoldOpen && (
                <div className="fold-body">
                  {detailFolioData.payments.length === 0 ? (
                    <div className="muted" style={{ padding: '4px 2px 10px', fontSize: 13 }}>
                      {(detailR.status === 'pending' || detailR.status === 'confirmed') ? '尚未收款（房费到店结清）' : '尚无收款记录'}
                    </div>
                  ) : (
                    <table className="table pay-table">
                      <thead><tr><th>项目</th><th>支付方式</th><th className="num">金额</th><th>日期</th><th>操作</th></tr></thead>
                      <tbody>
                        {detailFolioData.payments.map(p => (
                <tr key={p.id}>
                  <td>订单收款{p.remark && <div className="pay-remark">{p.remark}</div>}</td>
                  <td>{payMethodLabel(pms.data, p.method)}</td>
                  <td className="num">{fmtMoney(p.amount)}</td>
                  <td>{mdt(p.created_at)}</td>
                  <td>
                    {detailR.status === 'checked_out'
                      ? <span className="muted" title="已退房订单不可直接删除收款，请使用底栏「更正实收」">—</span>
                      : <button className="link-del" onClick={() => setDelPay({ rid: detailR.id, pay: p })}>删除</button>}
                  </td>
                </tr>
                        ))}
                      </tbody>
                    </table>
                  )}
                </div>
              )}
            </div>

            {/* 其他消费折叠区（仅有消费时出现；加收费用走账务/编辑入口） */}
            {orderOtherItems.length > 0 && (
              <div className={`fold${otherFoldOpen ? ' open' : ''}`}>
                <div className="fold-head" onClick={() => setOtherFoldOpen(v => !v)}>
                  <span className="arr">▸</span>
                  <b>其他消费：<span style={{ fontVariantNumeric: 'tabular-nums' }}>{fmtMoney(orderOtherTotal)}</span></b>
                </div>
                {otherFoldOpen && (
                  <div className="fold-body">
                    {orderOtherItems.map(x => (
                      <div key={x.id} className="consume-row">
                        <span className="d">{x.description}</span>
                        <b>{fmtMoney(x.amount)}</b>
                        <span className="t">{mdt(x.created_at)}</span>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )}

            <div className="order-meta">
              <div className="kv"><span>订单号</span><b>{detailR.code}</b></div>
              {detailR.notes && <div className="kv"><span>备注</span><span>{detailR.notes}</span></div>}
              {(detailR.status === 'pending' || detailR.status === 'confirmed') && detailR.check_in > todayIso() && (
                <div className="kv"><span>到店提示</span><span className="warn">未来抵店 · 当前仅可预订，{md(detailR.check_in)} 当天方可办理入住</span></div>
              )}
              {detailR.status === 'checked_out' && (
                <div className="kv"><span>房态</span><span>{ROOM_STATUS_LABEL[detailR.room_status ?? ''] ?? '—'}</span></div>
              )}
              <div className="kv"><span>操作人</span><span>{detailR.operator_name ?? '—'}</span></div>
            </div>
          </>
        )}
        {detailR && orderTab === 'detail' && !detailFolioData && (
          <div className="muted" style={{ padding: '24px 0' }}>账目加载中…</div>
        )}
        {detailR && orderTab === 'logs' && (
          <div className="oplog-list">
            {logsQuery.isLoading && <div className="muted" style={{ padding: '8px 0' }}>加载中…</div>}
            {logsQuery.data?.length === 0 && <div className="muted" style={{ padding: '8px 0' }}>暂无操作记录</div>}
            {(logsQuery.data ?? []).map(o => (
              <div key={o.id} className="oplog-row">
                <span className="t">{o.time}</span>
                <Badge color={OP_ACTION_COLOR[o.action] ?? 'gray'}>{OP_ACTION_LABEL[o.action] ?? o.action}</Badge>
                <span className="s">{o.summary}</span>
                <span className="op">{o.operator}</span>
              </div>
            ))}
          </div>
        )}
      </Drawer>

      {/* ---------- 收款小弹层（订单详情折叠区「＋收款」；确认后详情保持打开并刷新三栏） ---------- */}
      {payAdd && detailR && (
        <AddPaymentDialog
          res={detailR}
          onClose={() => setPayAdd(false)}
          onSubmit={(p) => addPayMut.mutate({ id: detailR.id, method: p.method, amount: p.amount, remark: p.remark })}
          busy={addPayMut.isPending}
        />
      )}

      {/* ---------- 删除收款确认（应用内弹层替代 window.confirm；确认后详情保持打开） ---------- */}
      {delPay && detailR && (
        <ConfirmDialog open onClose={() => setDelPay(null)} busy={delPayMut.isPending}
          title="删除收款" sub={`${detailR.guest_name} · ${detailR.code}`} confirmText="删除"
          onConfirm={() => delPayMut.mutate({ rid: delPay.rid, pid: delPay.pay.id })}>
          <p className="confirm-msg">确定删除这笔收款吗？</p>
          <div className="info-row"><span>款项</span><span>{payMethodLabel(pms.data, delPay.pay.method)} {fmtMoney(delPay.pay.amount)}</span></div>
          <div className="info-row"><span>收款时间</span><span>{mdt(delPay.pay.created_at)}</span></div>
          {delPay.pay.remark && <div className="info-row"><span>备注</span><span>{delPay.pay.remark}</span></div>}
          <div className="danger-note">
            删除后账单余额将增加 <b>{fmtMoney(delPay.pay.amount)}</b>，且不生成退款凭证。
          </div>
        </ConfirmDialog>
      )}

      {/* ---------- 取消预订确认（待确认/已确认：取消会清除已收款） ---------- */}
      {cancelRes && (
        <ConfirmDialog open onClose={() => setCancelRes(null)} busy={resMut.isPending}
          title="取消预订" sub={`${cancelRes.guest_name} · ${cancelRes.code}`} confirmText="确认取消"
          onConfirm={() => { setCancelRes(null); resMut.mutate({ path: `${cancelRes.id}/cancel`, label: '预订已取消' }) }}>
          <p className="confirm-msg">确定取消该预订吗？</p>
          {(cancelRes.paid_total ?? 0) > 0 && (
            <div className="info-row"><span>已收款</span><span>{fmtMoney(cancelRes.paid_total ?? 0)}</span></div>
          )}
          <div className="danger-note">取消会清除该预订已收取的款项（不生成退款凭证），且不可恢复。</div>
        </ConfirmDialog>
      )}

      {/* ---------- 标记未到店确认 ---------- */}
      {noShowRes && (
        <ConfirmDialog open onClose={() => setNoShowRes(null)} busy={resMut.isPending}
          title="标记未到店" sub={`${noShowRes.guest_name} · ${noShowRes.code}`} confirmText="确认未到店"
          onConfirm={() => { setNoShowRes(null); resMut.mutate({ path: `${noShowRes.id}/no-show`, label: '已标记未到店，房间已释放' }) }}>
          <p className="confirm-msg">确定将该预订标记为「未到店」吗？</p>
          {(noShowRes.paid_total ?? 0) > 0 && (
            <div className="info-row"><span>已收定金</span><span>{fmtMoney(noShowRes.paid_total ?? 0)}</span></div>
          )}
          <div className="danger-note">
            标记后将释放所占房号并清除原房费账目；{(noShowRes.paid_total ?? 0) > 0
              ? `已收定金 ${fmtMoney(noShowRes.paid_total ?? 0)} 将转为「未到店违约金」计入今日其他收入（不虚增间夜与入住率）；`
              : ''}如误操作可在预订列表「撤销未到店」。
          </div>
        </ConfirmDialog>
      )}

      {/* ---------- 强制退房确认（退房 409 未结清或多收应退时；走原 force 请求） ---------- */}
      {forceOut && (
        <ConfirmDialog open onClose={() => setForceOut(null)}
          title="强制退房" confirmText="强制退房"
          onConfirm={() => {
            const targetId = forceOut.id
            const isRefund = (forceOut.refund ?? 0) > 0
            setForceOut(null)
            api.post(`/api/reservations/${targetId}/check-out`, { force: true })
              .then(() => {
                toast(isRefund ? '已强制退房（存在多收待退款，请及时处理）' : '已强制退房（未结清转挂账）')
                setDetailRes(null)
                invalidate()
              })
              .catch((e: any) => toast(e?.message ?? '强制退房失败'))
          }}>
          {(forceOut.refund ?? 0) > 0 ? (
            <>
              <p className="confirm-msg">存在多收应退款 {fmtMoney(forceOut.refund ?? 0)}，确定强制退房吗？</p>
              <div className="danger-note">建议先点击「编辑 / 更正实收」冲减多收款后再退房；若直接强制退房，该笔将计入待退款统计，房态转空脏。</div>
            </>
          ) : (
            <>
              <p className="confirm-msg">存在未结清账款 {fmtMoney(forceOut.bal)}，确定强制退房吗？</p>
              <div className="danger-note">强制退房后未结清金额转挂账（订单保持欠款状态），可稍后补收；退房后房态转空脏。</div>
            </>
          )}
        </ConfirmDialog>
      )}

      {/* ---------- 连住合并确认（浮卡「合并为一笔」：保留最早那笔，其余并入后删除） ---------- */}
      {chainMerge && (
        <ConfirmDialog open onClose={() => setChainMerge(null)} busy={chainMergeMut.isPending}
          title="合并为一笔" sub={`${chainMerge.roomNo} · ${chainMerge.parts[0].guest_name} · 共 ${chainMerge.parts.length} 笔`}
          confirmText="确认合并"
          onConfirm={() => chainMergeMut.mutate(chainMerge.parts.map(p => p.id))}>
          <p className="confirm-msg">确定把这 {chainMerge.parts.length} 笔单晚并成一笔订单吗？</p>
          <div className="info-row">
            <span>住期</span>
            <span>{md(chainMerge.parts[0].check_in)} – {md(chainMerge.parts[chainMerge.parts.length - 1].check_out)} · 共 {chainMerge.parts.reduce((s, p) => s + stayNights(p), 0)} 晚</span>
          </div>
          <div className="info-row">
            <span>保留订单</span>
            <span>{chainMerge.parts[0].code}（最早那笔）</span>
          </div>
          <div className="info-row">
            <span>房费合计</span>
            <span>{fmtMoney(chainMerge.parts.reduce((s, p) => s + p.items_total, 0))}（各段原价相加）</span>
          </div>
          <div className="danger-note">
            其余 {chainMerge.parts.length - 1} 笔的房费、收款与操作日志将迁到保留单后删除，不可恢复；
            合并后与普通多晚订单完全一致（点开即订单详情）。
          </div>
        </ConfirmDialog>
      )}

      {/* ---------- 入住向导（预订详情内办理入住） ---------- */}
      {checkinRes && (
        <CheckInDialog
          res={checkinRes} busy={checkinMut.isPending} drawer
          onClose={() => setCheckinRes(null)}
          onConfirm={(body, label) => checkinMut.mutate({ body, label })}
        />
      )}

      {/* ---------- 延住抽屉（预订详情内） ---------- */}
      {extendRes && (
        <ExtendDialog
          res={extendRes} busy={extendMut.isPending} drawer
          onClose={() => setExtendRes(null)}
          onConfirm={(body) => extendMut.mutate({ id: extendRes.id, body })}
        />
      )}

      {/* ---------- 统一编辑抽屉（在住：登记 + 实收同页） ---------- */}
      {editRes && (
        <EditDrawer
          res={editRes} channels={channelList}
          busy={editMut.isPending}
          onClose={() => { setEditRes(null); setDetailRes(editRes) }}
          onConfirm={(reg, paid) => editMut.mutate({ id: editRes.id, reg, paid })}
        />
      )}

      {/* ---------- 撤销入住（在住） ---------- */}
      {undoRes && (
        <UndoCheckInDialog
          res={undoRes} paid={undoFolio.data?.total_paid} busy={undoMut.isPending}
          onClose={() => { setUndoRes(null); setDetailRes(undoRes) }}
          onConfirm={() => undoMut.mutate({
            id: undoRes.id,
            label: `已撤销 ${undoRes.guest_name} 的入住，房态转空脏`,
          })}
        />
      )}

      {/* ---------- 撤销退房（已退房 → 回到在住） ---------- */}
      {undoOutRes && (
        <UndoCheckOutDialog
          res={undoOutRes} paid={undoOutFolio.data?.total_paid} busy={undoOutMut.isPending}
          onClose={() => { setUndoOutRes(null); setDetailRes(undoOutRes) }}
          onConfirm={() => undoOutMut.mutate({
            id: undoOutRes.id,
            label: `已撤销 ${undoOutRes.guest_name} 的退房，状态回到在住`,
          })}
        />
      )}

      {/* ---------- 更正实收（仅已退房；在住的实收已并入「编辑」抽屉） ---------- */}
      {paidRes && (
        <EditPaidDialog
          res={paidRes} folio={paidFolio.data} busy={paidMut.isPending}
          onClose={() => { setPaidRes(null); setDetailRes(paidRes) }}
          onConfirm={(body) => paidMut.mutate({ id: paidRes.id, body })}
        />
      )}

      {/* ---------- 房态卡片悬浮概要卡（Portal 挂 body，不裁剪、不干扰点击与拖动） ---------- */}
      {hoverCard && createPortal(
        <BlockHoverSummary info={hoverCard} cardRef={hoverCardRef} />,
        document.body,
      )}

      {/* ---------- 退房角标明细卡（同日多笔已退聚合；点角标钉住，点行直接开订单详情抽屉） ---------- */}
      {dep && createPortal(
        <div className="dep-pop" ref={depRef} role="dialog" aria-label={`${dep.roomNo} ${dep.day} 退房明细`}
          onMouseEnter={cancelDepHide} onMouseLeave={hideDepSoon}>
          <div className="t">{dep.roomNo} · {dep.day} 已退 {dep.deps.length} 笔</div>
          <div className="agg-list">
            {dep.deps.map(d => (
              <div key={d.id} className="agg-item">
                <button type="button" className="agg-row"
                  onClick={() => { closeDep(); setDetailRes({ id: d.id } as Reservation) }}>
                  <span className="g">{d.guest_name}</span>
                  <span className="m">{d.stay_type === 'hourly' ? `钟点 ${d.hours ?? 0} 小时 · ${d.channel_name}` : `当日往返 · ${d.channel_name}`}</span>
                  <span className="badge badge-gray">已离店</span>
                  <b>{fmtMoney(d.items_total)}</b>
                  <span className="agg-caret"><ChevronRight size={14} strokeWidth={2.2} /></span>
                </button>
              </div>
            ))}
          </div>
        </div>,
        document.body,
      )}

      {/* ---------- 连住合并长条明细卡（同一客人多笔首尾相接：逐笔列明，点行开该笔订单详情） ---------- */}
      {chain && createPortal(
        <div className="dep-pop chain-pop" ref={chainRef} role="dialog"
          aria-label={`${chain.roomNo} 连住 ${chain.parts.length} 笔明细`}>
          <div className="t">
            {chain.roomNo} · 连住 {chain.parts.length} 笔（{md(chain.parts[0].check_in)}–{md(chain.parts[chain.parts.length - 1].check_out)}）
          </div>
          <div className="agg-list">
            {chain.parts.map((d, i) => {
              const showDue = (d.status === 'checked_in' || d.status === 'checked_out') && d.balance_due > 0
              const overAmt = round2(d.paid_total - d.items_total)
              const showOver = !showDue && overAmt > 0
              const showSettled = (d.status === 'checked_in' || d.status === 'checked_out') && !showDue && !showOver
              return (
              <div key={d.id} className="agg-item">
                <button type="button" className="agg-row"
                  onClick={() => { closeChain(); setDetailRes({ id: d.id } as Reservation) }}>
                  <span className="g">{i + 1}</span>
                  <span className="m">{md(d.check_in)}–{md(d.check_out)} · {stayNights(d)} 晚</span>
                  <span className={`badge ${RES_STATUS_BADGE[d.status]?.color ? `badge-${RES_STATUS_BADGE[d.status].color}` : 'badge-gray'}`}>
                    {RES_STATUS_BADGE[d.status]?.label ?? d.status}
                  </span>
                  {showDue && <span className="badge badge-red">欠 {fmtMoney(d.balance_due)}</span>}
                  {showOver && <span className="badge badge-purple">超 {fmtMoney(overAmt)}</span>}
                  {showSettled && <span className="badge badge-green">已结清</span>}
                  <b>{fmtMoney(d.items_total)}</b>
                  <span className="agg-caret"><ChevronRight size={14} strokeWidth={2.2} /></span>
                </button>
              </div>
              )
            })}
          </div>
          <div className="chain-foot">
            <span className="m">
              共 {fmtMoney(chain.parts.reduce((s, d) => s + d.items_total, 0))} · 点任意一笔单独调整
            </span>
            {chain.parts.every(d => d.status === 'pending' || d.status === 'confirmed' || d.status === 'checked_in') ? (
              <button
                type="button" className="btn-merge"
                title="把这些逐笔开的单并成一笔普通多晚订单（保留最早那笔，其余并入后删除）"
                onClick={() => {
                  // 先收浮卡再开确认弹层：浮卡 z-index 90 高于 overlay 50，留着会盖住弹层正文
                  setChainMerge({ roomNo: chain.roomNo, parts: chain.parts })
                  setChain(null)
                }}
              >合并为一笔</button>
            ) : (
              <span className="muted">已退房订单不可合并</span>
            )}
          </div>
        </div>,
        document.body,
      )}

      {/* ---------- 编辑预订（待确认 / 已确认；预订列表页与房态盘共用 EditBookingDialog） ---------- */}
      {adjustRes && (
        <EditBookingDialog
          res={adjustRes} channels={channelList} busy={adjustMut.isPending}
          onClose={() => { setAdjustRes(null); setDetailRes(adjustRes) }}
          onConfirm={(body) => adjustMut.mutate({ id: adjustRes.id, body })}
        />
      )}

      {/* ---------- 自定义时间范围（点击左上角日期区间打开） ---------- */}
      {rangeOpen && (
        <RoomRangeDialog
          start={start}
          days={days}
          onClose={() => setRangeOpen(false)}
          onApply={(newStart, newDays) => {
            setStart(newStart)
            setDays(newDays)
            setRangeOpen(false)
            calScrollRef.current?.scrollTo({ left: 0 })
          }}
        />
      )}

      {/* ---------- 搜索点击客户 → 客户信息抽屉（支持从历史入住直达订单详情） ---------- */}
      <GuestQuickDrawer
        guestId={guestDetailId}
        onClose={() => setGuestDetailId(null)}
        onOpenOrder={(resId) => {
          setGuestDetailId(null)
          setDetailRes({ id: resId } as Reservation)
        }}
      />
    </>
  )
}

/* ---------- 房态盘右上角实时搜索框（分组展示：订单姓名/手机号 + 客户信息） ---------- */
function RoomsSearchBox({ onSelectOrder, onSelectGuest }: {
  onSelectOrder: (r: Reservation) => void
  onSelectGuest: (g: Guest) => void
}) {
  const [q, setQ] = useState('')
  const [debouncedQ, setDebouncedQ] = useState('')
  const [open, setOpen] = useState(false)
  const wrapRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    const trimmed = q.trim()
    if (!trimmed) {
      setDebouncedQ('')
      return
    }
    const timer = window.setTimeout(() => setDebouncedQ(trimmed), 200)
    return () => window.clearTimeout(timer)
  }, [q])

  useEffect(() => {
    if (!open) return
    const onDown = (e: MouseEvent) => {
      if (wrapRef.current?.contains(e.target as Node)) return
      setOpen(false)
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpen(false)
    }
    document.addEventListener('mousedown', onDown)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDown)
      document.removeEventListener('keydown', onKey)
    }
  }, [open])

  const resQuery = useQuery({
    queryKey: ['rooms-search-res', debouncedQ],
    enabled: debouncedQ.length > 0,
    queryFn: () => api.get<Reservation[]>(`/api/reservations?q=${encodeURIComponent(debouncedQ)}`),
    staleTime: 10_000,
  })
  const guestQuery = useQuery({
    queryKey: ['rooms-search-guests', debouncedQ],
    enabled: debouncedQ.length > 0,
    queryFn: () => api.get<Guest[]>(`/api/guests?q=${encodeURIComponent(debouncedQ)}`),
    staleTime: 10_000,
  })

  const orders = (resQuery.data ?? []).slice(0, 8)
  const guests = (guestQuery.data ?? []).slice(0, 8)
  const searching = q.trim() !== debouncedQ || resQuery.isLoading || guestQuery.isLoading
  const showPop = open && q.trim().length > 0

  return (
    <div className="rooms-search" ref={wrapRef}>
      <Search size={15} className="rooms-search-ico" aria-hidden="true" />
      <input
        className="input rooms-search-input"
        type="text"
        value={q}
        placeholder="搜索姓名、手机号、房号或单号"
        aria-label="搜索订单或客户"
        onFocus={() => { if (q.trim()) setOpen(true) }}
        onChange={e => {
          setQ(e.target.value)
          setOpen(e.target.value.trim().length > 0)
        }}
      />
      {q && (
        <button
          type="button"
          className="rooms-search-clear"
          aria-label="清空搜索"
          onClick={() => { setQ(''); setDebouncedQ(''); setOpen(false) }}
        >
          <X size={13} />
        </button>
      )}

      {showPop && (
        <div className="rooms-search-pop" role="listbox" aria-label="搜索结果">
          <div className="rooms-search-tip">
            {searching
              ? '正在搜索…'
              : (orders.length === 0 && guests.length === 0)
                ? `未找到「${debouncedQ}」相关的订单或客户`
                : '点击订单查看详情 · 点击客户查看档案'}
          </div>

          {!searching && orders.length > 0 && (
            <div className="rooms-search-sec">
              <div className="rooms-search-sec-t">订单姓名/手机号</div>
              {orders.map(r => {
                const st = RES_STATUS_BADGE[r.status]
                return (
                  <button
                    key={r.id}
                    type="button"
                    className="rooms-search-item"
                    onClick={() => { setOpen(false); onSelectOrder(r) }}
                  >
                    <FileText size={15} className="rs-ico" aria-hidden="true" />
                    <span className="rs-main">
                      <span className="rs-title">{r.guest_name}{r.guest_phone ? `-${r.guest_phone}` : ''}</span>
                      <span className="rs-sub">
                        {r.room_number ? `${r.room_number}房` : '未排房'} · {md(r.check_in)}–{md(r.check_out)} · {r.code}
                      </span>
                    </span>
                    <span className="rs-tags">
                      {r.channel_name && (
                        <span
                          className="rs-ch-tag"
                          style={{ ['--ch' as any]: r.channel_color || 'var(--text-secondary)' }}
                        >{r.channel_name}</span>
                      )}
                      <span className={`rs-st-tag ${st ? `badge-${st.color}` : 'badge-gray'}`}>
                        {st?.label ?? r.status}
                      </span>
                    </span>
                  </button>
                )
              })}
            </div>
          )}

          {!searching && guests.length > 0 && (
            <div className="rooms-search-sec">
              <div className="rooms-search-sec-t">客户信息</div>
              {guests.map(g => (
                <button
                  key={g.id}
                  type="button"
                  className="rooms-search-item"
                  onClick={() => { setOpen(false); onSelectGuest(g) }}
                >
                  <UserRound size={15} className="rs-ico" aria-hidden="true" />
                  <span className="rs-main">
                    <span className="rs-title">{g.name}{g.phone ? `-${g.phone}` : ''}</span>
                  </span>
                  {g.stay_count > 0 && <span className="rs-meta">入住 {g.stay_count} 次</span>}
                </button>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  )
}

/* ---------- 搜索命中客户后的快捷档案抽屉 ---------- */
function GuestQuickDrawer({ guestId, onClose, onOpenOrder }: {
  guestId: number | null
  onClose: () => void
  onOpenOrder: (resId: number) => void
}) {
  const guestQ = useQuery({
    queryKey: ['guest', guestId],
    enabled: guestId !== null,
    queryFn: () => api.get<Guest>(`/api/guests/${guestId!}`),
  })
  const g = guestQ.data
  return (
    <Drawer
      open={guestId !== null}
      onClose={onClose}
      title="客户信息"
      sub={g ? `${g.name}${g.phone ? ` · ${g.phone}` : ''}` : ''}
      foot={<button className="btn btn-primary" onClick={onClose}>关闭</button>}
    >
      {guestQ.isLoading || !g ? <Spinner /> : (
        <>
          <div style={{ display: 'flex', alignItems: 'center', gap: 14 }}>
            <span className="avatar" style={{ width: 48, height: 48, fontSize: 18 }}>{g.name.charAt(0)}</span>
            <div>
              <div style={{ fontSize: 18, fontWeight: 600 }}>{g.name}</div>
              <div className="hint" style={{ marginTop: 2 }}>手机 {g.phone || '未登记'}</div>
            </div>
          </div>
          <div className="grid-3 mt-16">
            <div className="card stat" style={{ padding: '12px 14px' }}>
              <div className="stat-label">历史入住</div>
              <div className="stat-value" style={{ fontSize: 20 }}>{g.stay_count}</div>
            </div>
            <div className="card stat" style={{ padding: '12px 14px' }}>
              <div className="stat-label">累计消费</div>
              <div className="stat-value" style={{ fontSize: 20 }}>{fmtMoney(g.total_spend)}</div>
            </div>
            <div className="card stat" style={{ padding: '12px 14px' }}>
              <div className="stat-label">最近入住</div>
              <div className="stat-value" style={{ fontSize: 20 }}>{g.last_stay ? md(g.last_stay) : '—'}</div>
            </div>
          </div>
          <div className="section-sub mt-24" style={{ marginBottom: 6 }}>身份信息</div>
          <div className="list" style={{ border: '1px solid var(--hairline-soft)', borderRadius: 14, overflow: 'hidden' }}>
            <div className="list-row" style={{ padding: '11px 16px' }}>
              <span className="list-main"><span className="list-title" style={{ fontWeight: 500, fontSize: 14 }}>手机号</span></span>
              <span style={{ fontSize: 14, color: 'var(--text-secondary)' }}>{g.phone || '未登记'}</span>
            </div>
            <div className="list-row" style={{ padding: '11px 16px' }}>
              <span className="list-main"><span className="list-title" style={{ fontWeight: 500, fontSize: 14 }}>证件号</span></span>
              <span style={{ fontSize: 14, color: 'var(--text-secondary)' }}>{g.id_number || '未登记'}</span>
            </div>
          </div>
          {g.notes && (
            <>
              <div className="section-sub mt-24" style={{ marginBottom: 6 }}>备注</div>
              <p className="hint" style={{ whiteSpace: 'pre-wrap' }}>{g.notes}</p>
            </>
          )}
          <div className="section-sub mt-24" style={{ marginBottom: 6 }}>入住记录</div>
          <div className="list" style={{ border: '1px solid var(--hairline-soft)', borderRadius: 14, overflow: 'hidden' }}>
            {(g.history ?? []).map(h => (
              <button
                key={h.reservation_id}
                type="button"
                className="list-row guest-hist-btn"
                onClick={() => onOpenOrder(h.reservation_id)}
              >
                <span className="list-main">
                  <span className="list-title" style={{ fontWeight: 500, fontSize: 14 }}>
                    {h.room_number} · {md(h.check_in)} – {md(h.check_out)}
                  </span>
                  <span className="list-sub">{RES_STATUS_BADGE[h.status]?.label ?? h.status}</span>
                </span>
                <span style={{ fontSize: 13.5, color: 'var(--text-secondary)', fontVariantNumeric: 'tabular-nums' }}>{fmtMoney(h.amount)}</span>
                <ChevronRight size={14} style={{ color: 'var(--text-tertiary)' }} />
              </button>
            ))}
            {(g.history?.length ?? 0) === 0 && <div className="empty">暂无入住记录</div>}
          </div>
        </>
      )}
    </Drawer>
  )
}

/* ---------- 房态盘自定义时间范围对话框 ---------- */
function RoomRangeDialog({ start, days, onClose, onApply }: {
  start: string
  days: number
  onClose: () => void
  onApply: (newStart: string, newDays: number) => void
}) {
  const today = todayIso()
  const [draftStart, setDraftStart] = useState(start)
  const [draftEnd, setDraftEnd] = useState(() => addDaysIso(start, Math.max(0, days - 1)))

  const picker = useDateRangePicker({
    start: draftStart,
    end: draftEnd,
    onStartChange: (v) => setDraftStart(v),
    onEndChange: (v) => setDraftEnd(v),
    allowSameDay: true,
    startLabel: '开始日期',
    endLabel: '结束日期',
  })

  const spanDays = draftStart && draftEnd ? diffDaysIso(draftStart, draftEnd) + 1 : 0
  const invalidOrder = spanDays < 1
  const tooLong = spanDays > MAX_DAYS
  const defaultStart = addDaysIso(today, -2)
  const isDefault = start === defaultStart && days === DEFAULT_DAYS

  const [ty, tm] = today.split('-').map(Number)
  const monthStart = formatIso(ty, tm, 1)
  const monthDays = new Date(ty, tm, 0).getDate()

  const presets = [
    { key: '7', label: '近 7 天', s: addDaysIso(today, -1), d: 7 },
    { key: '14', label: '默认 14 天', s: defaultStart, d: DEFAULT_DAYS },
    { key: '30', label: '近 30 天', s: addDaysIso(today, -2), d: 30 },
    { key: 'month', label: `本月（${monthDays} 天）`, s: monthStart, d: monthDays },
  ]

  const applyPreset = (s: string, d: number) => {
    picker.close()
    onApply(s, d)
  }

  return (
    <Dialog
      open
      onClose={onClose}
      title="自定义时间范围"
      sub={`选择房态盘展示的起止日期（单次最多 ${MAX_DAYS} 天）`}
      foot={
        <>
          {!isDefault && (
            <button
              type="button"
              className="btn btn-quiet"
              style={{ marginRight: 'auto' }}
              onClick={() => applyPreset(defaultStart, DEFAULT_DAYS)}
            >恢复默认</button>
          )}
          <button type="button" className="btn btn-ghost" onClick={onClose}>取消</button>
          <button
            type="button"
            className="btn btn-primary"
            disabled={invalidOrder || tooLong}
            onClick={() => { picker.close(); onApply(draftStart, spanDays) }}
          >应用{!invalidOrder && !tooLong ? `（${spanDays} 天）` : ''}</button>
        </>
      }
    >
      <div className="field">
        <div className="label">快捷范围</div>
        <div className="chips">
          {presets.map(p => {
            const active = start === p.s && days === p.d
            return (
              <button
                key={p.key}
                type="button"
                className={`chip${active ? ' active' : ''}`}
                onClick={() => applyPreset(p.s, p.d)}
              >{p.label}</button>
            )
          })}
        </div>
      </div>

      <div className="form-row mt-16">
        <Field label="开始日期">
          <DateRangeInput ctrl={picker} side="start" />
        </Field>
        <Field label="结束日期">
          <DateRangeInput ctrl={picker} side="end" />
        </Field>
      </div>
      <DateRangePopover ctrl={picker} />

      {invalidOrder && (
        <p className="hint warn">结束日期不能早于开始日期</p>
      )}
      {tooLong && (
        <p className="hint warn">当前已选 {spanDays} 天，房态盘单次最多展示 {MAX_DAYS} 天，请缩短范围</p>
      )}
      {!invalidOrder && !tooLong && (
        <p className="hint">将展示 {draftStart} 至 {draftEnd}，共 {spanDays} 天</p>
      )}
    </Dialog>
  )
}

/* ---------- 收款小弹层已移入 dialogs.tsx 共享（AddPaymentDialog）：预订列表与订单详情两处入口 ---------- */

/* ---------- 统一编辑抽屉（在住：登记信息 + 实收总额同页，一次保存） ---------- */
function EditDrawer({ res, channels, busy, onClose, onConfirm }: {
  res: Reservation
  channels: Channel[]
  busy: boolean
  onClose: () => void
  onConfirm: (reg: RegistrationBody, paid: PaidTotalBody) => void
}) {
  /* 实收数据自带查询：详情抽屉已关闭时 detailFolio 不再可用，这里按编辑目标 id 单独取 */
  const folioQuery = useQuery({
    queryKey: ['folio', res.id],
    queryFn: () => api.get<Folio>(`/api/reservations/${res.id}/folio`),
  })
  const folio = folioQuery.data
  /* ---- 登记信息 ---- */
  const [name, setName] = useState(res.guest_name)
  const [phone, setPhone] = useState(res.guest_phone)
  const [nightsText, setNightsText] = useState(String(res.nights))
  /** 房价总额（整单）；单价按天数折算后提交。
      初值取 room_charge_total（Σ 房费账目）——连住合并/分段计价后它 ≠ rate × nights，
      用单价乘晚数会篡改已开价格 */
  const baseTotal = res.room_charge_total ?? round2(res.rate * (res.stay_type === 'hourly' ? res.hours : res.nights))
  const [totalText, setTotalText] = useState(String(round2(baseTotal)))
  /** 用户没动过总额/天数就别提交 rate：无谓改价会触发房费行收拢（分段价被抹平） */
  const [totalTouched, setTotalTouched] = useState(false)
  const [nightsTouched, setNightsTouched] = useState(false)
  const [channelId, setChannelId] = useState<number | null>(res.channel_id)
  const [notes, setNotes] = useState(res.notes)

  const hourly = res.stay_type === 'hourly'
  const nights = Math.max(1, Math.round(Number(nightsText) || 1))
  const units = hourly ? res.hours : nights
  const unitLabel = hourly ? '小时' : '晚'
  const total = Math.max(0, round2(Number(totalText) || 0))
  const unitPrice = units > 0 ? round2(total / units) : 0
  const finalTotal = total

  /** 改天数时按「折合单价」重算总额（用户口径：总额根据天数计算） */
  const onNightsChange = (v: string) => {
    const digits = v.replace(/[^\d]/g, '')
    setNightsText(digits)
    setNightsTouched(true)
    const n = Math.max(1, Math.round(Number(digits) || 1))
    const prevUnits = units || 1
    const prevUnit = round2(total / prevUnits) || res.rate
    setTotalText(String(round2(n * prevUnit)))
  }

  /* ---- 实收信息 ---- */
  const curPaid = folio?.total_paid ?? 0
  const [paidText, setPaidText] = useState<string | null>(null)
  // 补收方式来自设置（各店可配置）；默认值同步进 state，不能只靠 select 渲染兜底
  const pms = usePayMethods()
  const [method, setMethod] = useState('')
  useEffect(() => {
    const codes = pms.data?.map(m => m.code) ?? []
    if (codes.length && !codes.includes(method)) setMethod(codes[0])
  }, [pms.data, method])
  const paidValue = paidText ?? (folio ? String(curPaid) : '')
  const paidEmpty = paidValue.trim() === ''
  const paidAmount = paidEmpty ? curPaid : Math.max(0, round2(Number(paidValue) || 0))
  const paidDiff = round2(paidAmount - curPaid)
  const willReducePaid = !paidEmpty && paidAmount < curPaid
  const [confirmReduce, setConfirmReduce] = useState(false)
  useEffect(() => { setConfirmReduce(false) }, [paidValue])

  return (
    <Drawer
      open passthrough onClose={onClose}
      title="编辑"
      sub={`${res.room_number ?? '未分配'} · ${res.guest_name} · ${res.code} · 登记与实收同页编辑`}
      foot={
        <>
          <button className="btn btn-ghost" onClick={onClose}>取消</button>
          <button
            className={`btn ${confirmReduce ? 'btn-danger-ghost' : 'btn-primary'}`}
            disabled={busy || !name.trim() || !folio || paidEmpty}
            onClick={() => {
              if (willReducePaid && !confirmReduce) {
                setConfirmReduce(true)
                return
              }
              onConfirm({
                guest_name: name, guest_phone: phone,
                ...(hourly ? {} : { nights }),
                // 未改动天数与总额 → 不提交 rate/total_amount（避免无谓改价把分段房费收拢成一条）
                ...(totalTouched || nightsTouched ? { rate: unitPrice, total_amount: total } : {}),
                channel_id: channelId, notes,
              }, { amount: paidAmount, method })
            }}
          >{confirmReduce ? `确认冲减 ${fmtMoney(round2(curPaid - paidAmount))}` : '保存修改'}</button>
        </>
      }
    >
      <div className="section-sub" style={{ margin: '0 0 10px' }}>登记信息</div>
      <div className="form-row">
        <Field label="客人姓名" required>
          <input className="input" value={name} onChange={e => setName(e.target.value)} placeholder="请输入姓名" />
        </Field>
        <Field label="手机号">
          <input className="input" value={phone} onChange={e => setPhone(e.target.value)} placeholder="可留空，到店时补录" />
        </Field>
      </div>
      <div className="form-row">
        {!hourly && (
          <Field label="入住天数">
            <input
              className="input" inputMode="numeric" value={nightsText}
              onChange={e => onNightsChange(e.target.value)}
            />
          </Field>
        )}
        <Field
          label="房价总额（整单，元）"
          hint={`折合 ${fmtMoney(unitPrice)}/${unitLabel}（${units} ${unitLabel}）· 最终应收 ${fmtMoney(finalTotal)}${res.room_charge_total != null && Math.abs(res.room_charge_total - round2(res.rate * units)) > 0.005 ? ' · 本单分段计价，改总额会把各段房费合并为按此额度整段重算' : ''}。`}
        >
          <input
            className="input" inputMode="decimal" value={totalText}
            onChange={e => { setTotalText(moneyInputText(e.target.value)); setTotalTouched(true) }}
          />
        </Field>
      </div>
      <div className="form-row">
        <Field label="预订来源">
          <select className="select" value={channelId ?? ''} onChange={e => setChannelId(e.target.value ? Number(e.target.value) : null)}>
            <option value="">未指定</option>
            {channels.map(c => <option key={c.id} value={c.id}>{c.name}</option>)}
          </select>
        </Field>
        <Field label="备注">
          <input className="input" value={notes} onChange={e => setNotes(e.target.value)} placeholder="如：高楼层、无烟房" />
        </Field>
      </div>

      <div className="section-sub" style={{ margin: '18px 0 10px', paddingTop: 16, borderTop: '1px solid var(--hairline-soft)' }}>实收信息</div>
      <div className="info-row"><span>应收（房费 + 杂费）</span><span>{folio ? fmtMoney(folio.total_charge) : '读取中…'}</span></div>
      <div className="info-row"><span>当前已收</span><span>{folio ? fmtMoney(curPaid) : '读取中…'}</span></div>
      <Field
        label="已收总额（整单，元）"
        hint={folio
          ? (paidEmpty
            ? '请输入已收总额（如确需清零请明确输入 0）。'
            : `较当前 ${paidDiff >= 0 ? '+' : '−'}${fmtMoney(Math.abs(paidDiff))} · 保存后余额 = 应收 − 已收总额。`)
          : '读取中…'}
      >
        <input
          className="input" inputMode="decimal" value={paidValue}
          onChange={e => setPaidText(moneyInputText(e.target.value))}
        />
      </Field>
      {confirmReduce && (
        <div className="danger-note" style={{ marginBottom: 12 }}>
          将把已收总额从 <b>{fmtMoney(curPaid)}</b> 降至 <b>{fmtMoney(paidAmount)}</b>（冲减 <b>{fmtMoney(round2(curPaid - paidAmount))}</b>）。请再次点击下方按钮确认。
        </div>
      )}
      <Field label="补收方式（增加时使用）">
        <select className="select" value={method} onChange={e => setMethod(e.target.value)}>
          {(pms.data ?? []).map(m => <option key={m.code} value={m.code}>{m.name}</option>)}
        </select>
      </Field>
      <p className="hint warn">减少已收会冲减收款记录（从最新一笔起），不生成退款凭证。</p>
    </Drawer>
  )
}

/* ---------- 撤销入住确认（入住反向：退回已确认、房态转空脏，收款保留） ---------- */
function UndoCheckInDialog({ res, paid, busy, onClose, onConfirm }: {
  res: Reservation
  /** 该预订当前已收合计（账目接口 total_paid，未加载时 undefined） */
  paid?: number
  busy: boolean
  onClose: () => void
  onConfirm: () => void
}) {
  const received = paid ?? 0
  return (
    <Drawer
      open passthrough onClose={onClose}
      title="撤销入住"
      sub={`${res.room_number ?? '未分配'} · ${res.guest_name} · ${res.code}`}
      foot={
        <>
          <button className="btn btn-ghost" onClick={onClose}>保留在住</button>
          <button className="btn btn-danger-ghost" disabled={busy || paid === undefined} onClick={onConfirm}>确认撤销入住</button>
        </>
      }
    >
      <div className="info-row"><span>撤销后退回状态</span><span>已确认（预订保留，可重新办理入住）</span></div>
      <div className="info-row"><span>房间房态</span><span>空脏 · 待清洁</span></div>
      <div className="info-row">
        <span>该预订已收款</span>
        <span>
          {paid === undefined ? '读取中…' : received > 0 ? `${fmtMoney(received)} · 保留（仅在取消预订时清除）` : '无收款'}
        </span>
      </div>
      <div className="danger-note">
        <b>撤销将立即生效，且不可自动恢复：</b>
        <ul>
          <li>房态退回「空脏」，需在房态盘点「设净」才能再次售卖；</li>
          <li>
            该预订的收款记录 {received > 0 ? `${fmtMoney(received)} ` : ''}原样保留，账单余额不变；
            需更正金额请用「编辑实收」；
          </li>
          <li>预订恢复为「已确认」，原锁定房号 {res.room_number ?? '—'} 仍保留；</li>
        </ul>
      </div>
    </Drawer>
  )
}

/* ---------- 撤销退房确认（已退房 → 在住，收款保留） ---------- */
function UndoCheckOutDialog({ res, paid, busy, onClose, onConfirm }: {
  res: Reservation
  paid?: number
  busy: boolean
  onClose: () => void
  onConfirm: () => void
}) {
  return (
    <Drawer
      open passthrough onClose={onClose}
      title="撤销退房"
      sub={`${res.room_number ?? '未分配'} · ${res.guest_name} · ${res.code}`}
      foot={
        <>
          <button className="btn btn-ghost" onClick={onClose}>保持离店</button>
          <button className="btn btn-danger-ghost" disabled={busy || paid === undefined} onClick={onConfirm}>确认撤销退房</button>
        </>
      }
    >
      <div className="info-row"><span>撤销后退回状态</span><span>已入住（在住）</span></div>
      <div className="info-row"><span>房间房态</span><span>恢复在住（维修中则保持维修）</span></div>
      <div className="info-row">
        <span>已收款项</span>
        <span>{paid === undefined ? '读取中…' : paid > 0 ? `${fmtMoney(paid)} · 保留（不退款）` : '无收款'}</span>
      </div>
      <div className="danger-note">
        <b>撤销后客人回到在住：</b>
        <ul>
          <li>房态恢复为「在住」，可重新办理退房；</li>
          <li>已收款项原样保留，账单余额按现有账目重算，不生成退款；</li>
          <li>若该房间已安排新客入住，系统按「前客未退」并存，请先核实房间情况；</li>
        </ul>
      </div>
    </Drawer>
  )
}

/* ---------- 更正实收（把整单已收金额调整到目标总额） ---------- */
function EditPaidDialog({ res, folio, busy, onClose, onConfirm }: {
  res: Reservation
  folio?: Folio
  busy: boolean
  onClose: () => void
  onConfirm: (body: PaidTotalBody) => void
}) {
  const cur = folio?.total_paid ?? 0
  const charge = folio?.total_charge ?? 0
  const [amountText, setAmountText] = useState<string | null>(null)
  // 补收方式来自设置（各店可配置）；默认值同步进 state，不能只靠 select 渲染兜底
  const pms = usePayMethods()
  const [method, setMethod] = useState('')
  useEffect(() => {
    const codes = pms.data?.map(m => m.code) ?? []
    if (codes.length && !codes.includes(method)) setMethod(codes[0])
  }, [pms.data, method])
  // 数据异步到达后用当前已收填充一次
  const value = amountText ?? (folio ? String(cur) : '')
  const isEmpty = value.trim() === ''
  const amount = isEmpty ? cur : Math.max(0, round2(Number(value) || 0))
  const diff = round2(amount - cur)
  const willReduce = !isEmpty && amount < cur
  const [confirmReduce, setConfirmReduce] = useState(false)
  useEffect(() => { setConfirmReduce(false) }, [value])

  return (
    <Drawer
      open passthrough onClose={onClose}
      title="更正实收"
      sub={`${res.room_number ?? '未分配'} · ${res.guest_name} · ${res.code}`}
      foot={
        <>
          <button className="btn btn-ghost" onClick={onClose}>取消</button>
          <button
            className={`btn ${confirmReduce ? 'btn-danger-ghost' : 'btn-primary'}`}
            disabled={busy || !folio || isEmpty}
            onClick={() => {
              if (willReduce && !confirmReduce) {
                setConfirmReduce(true)
                return
              }
              onConfirm({ amount, method })
            }}
          >{confirmReduce ? `确认冲减 ${fmtMoney(round2(cur - amount))}` : '保存修改'}</button>
        </>
      }
    >
      <div className="info-row"><span>应收（房费 + 杂费）</span><span>{folio ? fmtMoney(charge) : '读取中…'}</span></div>
      <div className="info-row"><span>当前已收</span><span>{folio ? fmtMoney(cur) : '读取中…'}</span></div>
      <Field
        label="已收总额（整单，元）"
        hint={folio
          ? (isEmpty
            ? '请输入已收总额（如确需清零请明确输入 0）。'
            : `较当前 ${diff >= 0 ? '+' : '−'}${fmtMoney(Math.abs(diff))} · 保存后余额 = 应收 − 已收总额。`)
          : '读取中…'}
      >
        <input
          className="input" inputMode="decimal" value={value}
          onChange={e => setAmountText(moneyInputText(e.target.value))}
        />
      </Field>
      {confirmReduce && (
        <div className="danger-note" style={{ marginBottom: 12 }}>
          将把已收总额从 <b>{fmtMoney(cur)}</b> 降至 <b>{fmtMoney(amount)}</b>（冲减 <b>{fmtMoney(round2(cur - amount))}</b>）。请再次点击下方按钮确认。
        </div>
      )}
      <Field label="补收方式（增加时使用）">
        <select className="select" value={method} onChange={e => setMethod(e.target.value)}>
          {(pms.data ?? []).map(m => <option key={m.code} value={m.code}>{m.name}</option>)}
        </select>
      </Field>
      <p className="hint warn">减少已收会冲减收款记录（从最新一笔起），不生成退款凭证。</p>
    </Drawer>
  )
}

/* ---------- 直接预订抽屉（多房累积：每行一间房，公共客人信息，逐行提交） ---------- */
function BookDrawer({ open, lines, channels, busy, depositResetTick, onClose, onChangeLines, onSubmit }: {
  open: boolean
  lines: BookingLine[]
  channels: Channel[]
  busy: boolean
  /** 多房部分失败时递增，强制清空已随第一间入账的押金字段 */
  depositResetTick: number
  onClose: () => void
  onChangeLines: (lines: BookingLine[]) => void
  onSubmit: (p: {
    guest_name: string; guest_phone: string; channel_id: number | null; notes: string
    lines: { room_id: number; check_in: string; check_out: string; rate: number; total_amount: number; nights: number; stay_type: 'normal' | 'hourly'; hours: number }[]
    /** 预收款（选填）：只随第一行提交（一单收一次）；金额 > 0 才带 */
    deposit?: { amount: number; method: string; remark: string }
  }) => void
}) {
  const [name, setName] = useState('')
  const [phone, setPhone] = useState('')
  const [channelId, setChannelId] = useState<number | null>(null)
  /** 钟点仅在恰好 1 行时可用：多房按整晚处理，避免多房×钟点的组合复杂度 */
  const [stayType, setStayType] = useState<'normal' | 'hourly'>('normal')
  /** 钟点时长默认 3 小时（所选房型无 3 小时档时切钟点回落首档，见「钟点」按钮 onClick） */
  const [hours, setHours] = useState(3)
  /** 预收款（选填）：押金/订金/预付款，金额 > 0 时随创建入账（方式与款项备注随之展开） */
  const [depositText, setDepositText] = useState('')
  const [depositMethod, setDepositMethod] = useState('')
  const [depositRemark, setDepositRemark] = useState('代收押金')
  const payMethods = usePayMethods()

  useEffect(() => {
    if (open) { setName(''); setPhone(''); setChannelId(null); setStayType('normal'); setHours(3); setDepositText(''); setDepositRemark('代收押金') }
  }, [open])

  useEffect(() => {
    if (depositResetTick > 0) {
      setDepositText('')
      setDepositRemark('代收押金')
    }
  }, [depositResetTick])

  // 收款方式默认值同步进 state（来源下拉坑规则：显示即选中的下拉不能只靠渲染兜底）
  useEffect(() => {
    if (!open) return
    const codes = (payMethods.data ?? []).map(m => m.code)
    setDepositMethod(prev => (codes.length && !codes.includes(prev) ? codes[0] : prev))
  }, [open, payMethods.data])

  // 来源没有「未指定」选项：下拉框必显示第一项（设置里的第一个渠道，通常为美团），
  // 状态必须同步选中它，否则会出现「显示美团、提交 null、方块竖条落成灰色默认值」的错位
  useEffect(() => {
    if (!open) return
    setChannelId(prev => (prev === null ? (channels[0]?.id ?? null) : prev))
  }, [open, channels])

  // 钟点可用性必须在 early return 之前算好：下面这个 effect 的依赖数组会在此处求值
  const single = lines.length === 1
  /** 钟点档位（房型级配置，[{hours, price}]，price=该时长整单总价）；空数组 = 不支持钟点 */
  const tiers = single ? (lines[0].room.hourly_tiers ?? []) : []
  const hourlyAvail = single && tiers.length > 0

  // 点「钟点」后又在日历追加第二间房：钟点仅单行可用，自动退回整晚并按基准价恢复该行总额
  // （点钟点时总额已被覆盖为 hours × 钟点价，多行模式下会按错误单价折算整晚费用）
  useEffect(() => {
    if (!hourlyAvail && stayType === 'hourly' && lines.length > 0) {
      setStayType('normal')
      onChangeLines(lines.map((l, i) => (i === 0 ? { ...l, totalText: String(round2(l.nights * l.room.base_price)), unitRef: null } : l)))
    }
  }, [hourlyAvail, stayType])

  if (!open || lines.length === 0) return null

  const firstRoom = lines[0].room
  const isHourly = single && stayType === 'hourly'
  /** 计价单位数：钟点按小时（后端 reservations.rate 是「每小时单价」，账目 = hours × rate），
      整晚按天数。⚠️ 不能一律用 l.nights——钟点房 nights 恒为 1，会把整单总额当成小时单价
      （曾导致：填 4 小时 ¥200 → rate=200 → 后端记 4×200=¥800）。 */
  const lineUnits = (l: BookingLine) => (isHourly ? Math.max(1, hours) : Math.max(1, l.nights))
  const grandTotal = round2(lines.reduce((s, l) => {
    const n = Math.max(0, round2(Number(l.totalText) || 0))
    return s + n
  }, 0))
  const linesInvalid = lines.some(l => l.nights <= 0 || (round2(Number(l.totalText) || 0) <= 0))

  /** 行内改天数：按行当前折合单价（手改过则用 unitRef，否则系统基准价）重算总额 */
  const lineNightsChange = (idx: number, v: string) => {
    const next = lines.map((l, i) => {
      if (i !== idx) return l
      const n = Math.max(1, Math.round(Number(v.replace(/[^\d]/g, '')) || 1))
      const curTotal = Math.max(0, round2(Number(l.totalText) || 0))
      const unit = l.unitRef ?? ((l.nights > 0 ? round2(curTotal / l.nights) : 0) || l.room.base_price)
      return { ...l, nights: n, totalText: String(round2(n * unit)) }
    })
    onChangeLines(next)
  }
  /** 行内手改总额：折算单价记入 unitRef（钟点按小时折算） */
  const lineTotalChange = (idx: number, v: string) => {
    const digits = moneyInputText(v)
    const next = lines.map((l, i) => {
      if (i !== idx) return l
      const t = Math.max(0, round2(Number(digits) || 0))
      const unit = round2(t / lineUnits(l))
      return { ...l, totalText: digits, unitRef: unit }
    })
    onChangeLines(next)
  }
  const removeLine = (idx: number) => onChangeLines(lines.filter((_, i) => i !== idx))

  /** 切时长/切整晚：用户手改过单价则按新单位数 × unitRef 重算；
      未手改过时若精确命中档位直接用档位整单原价（不经先除后乘防丢分） */
  const applyHours = (h: number) => {
    setHours(h)
    const tier = tiers.find(t => t.hours === h)
    const nextTotal = lines[0].unitRef != null
      ? round2(h * lines[0].unitRef)
      : (tier ? round2(tier.price) : round2(h * (firstRoom.hourly_price ?? 0)))
    onChangeLines([{
      ...lines[0],
      totalText: String(nextTotal),
    }])
  }

  const submit = () => {
    const deposit = round2(Number(depositText) || 0)
    onSubmit({
      guest_name: name, guest_phone: phone, channel_id: channelId, notes: '',
      lines: lines.map(l => {
        const t = Math.max(0, round2(Number(l.totalText) || 0))
        const n = Math.max(1, l.nights)
        // 单价 = 整单总额 ÷ 计价单位数；同时透传 total_amount 原值落账避免除不尽丢 1 分
        const rate = round2(t / lineUnits(l))
        if (isHourly) {
          // 钟点：仅第一行（单行模式），check_out 占整日 = check_in + 1 天，后端口径一致
          return { room_id: l.room.id, check_in: l.checkIn, check_out: addDaysIso(l.checkIn, 1), rate, total_amount: t, nights: 1, stay_type: 'hourly' as const, hours }
        }
        return { room_id: l.room.id, check_in: l.checkIn, check_out: addDaysIso(l.checkIn, n), rate, total_amount: t, nights: n, stay_type: 'normal' as const, hours: 0 }
      }),
      // 预收款只随第一行（一单收一次，不逐间重复入账）；金额 > 0 才带
      ...(deposit > 0 ? { deposit: { amount: deposit, method: depositMethod, remark: depositRemark.trim() } } : {}),
    })
  }

  return (
    <Drawer
      open={open} passthrough onClose={onClose}
      title={`直接预订 · ${lines.length} 间`}
      foot={
        <>
          <span className="hint" style={{ marginRight: 'auto' }}>
            共 {lines.length} 间 · 合计 {fmtMoney(grandTotal)}
            {round2(Number(depositText) || 0) > 0 ? ` · 创建后入账 ${fmtMoney(round2(Number(depositText) || 0))}` : ''}
          </span>
          <button className="btn btn-ghost" onClick={onClose}>取消</button>
          <button
            className="btn btn-primary" disabled={busy || !name.trim() || linesInvalid || lines.length === 0}
            onClick={submit}
          >确认预订{lines.length > 1 ? `（${lines.length} 间）` : ''}</button>
        </>
      }
    >
      <div className="form-row">
        <Field label="客人姓名" required>
          <GuestNameInput value={name} onChange={setName} onPick={g => { setName(g.name); setPhone(g.phone || '') }} />
        </Field>
        <Field label="手机号（选填）">
          <input className="input" value={phone} onChange={e => setPhone(e.target.value)} placeholder="可留空，到店时补录" />
        </Field>
      </div>
      {hourlyAvail && (
        <Field label="入住方式">
          <div className="segmented">
            <button className={!isHourly ? 'active' : ''} onClick={() => { setStayType('normal'); onChangeLines([{ ...lines[0], totalText: String(round2(lines[0].nights * firstRoom.base_price)), unitRef: null }]) }}>整晚</button>
            <button className={isHourly ? 'active' : ''} onClick={() => {
              setStayType('hourly')
              const tier = tiers.find(t => t.hours === hours) ?? tiers[0]
              if (tier) setHours(tier.hours)
              onChangeLines([{ ...lines[0], totalText: String(tier ? tier.price : 0), unitRef: null }])
            }}>钟点</button>
          </div>
        </Field>
      )}
      {isHourly && (
        <Field label="入住时长">
          <div className="chips">
            {tiers.map(t => (
              <button
                key={t.hours} className={`chip${hours === t.hours ? ' active' : ''}`}
                onClick={() => applyHours(t.hours)}
              >{t.hours} 小时 <span className="n">{fmtMoney(t.price)}</span></button>
            ))}
          </div>
        </Field>
      )}

      <div className="section-sub" style={{ margin: '6px 0 8px' }}>
        房间（{lines.length} 间）· 在日历上继续点击或拖选可追加
      </div>
      <div className="book-lines">
        {lines.map((l, i) => {
          const t = Math.max(0, round2(Number(l.totalText) || 0))
          const n = Math.max(1, l.nights)
          // 折合单价：钟点按小时（hours）、整晚按天数——与提交时的折算口径一致
          const unit = round2(t / lineUnits(l))
          return (
            <div key={`${l.room.id}-${l.checkIn}-${i}`} className="book-line">
              <div className="bl-room">
                <div className="no">{l.room.room_number} · {l.room.room_type_name || '客房'}</div>
                <div className="meta">
                  {md(l.checkIn)} 入住 · {!isHourly && (
                    <>
                      天数
                      <input
                        className="bl-input" inputMode="numeric" value={String(l.nights)}
                        onChange={e => lineNightsChange(i, e.target.value)}
                        aria-label="入住天数"
                      /> 晚（{md(addDaysIso(l.checkIn, n))} 离店）
                    </>
                  )}
                  {isHourly && `钟点 ${hours} 小时`}
                </div>
              </div>
              <input
                className="bl-input amt" inputMode="decimal" value={l.totalText}
                onChange={e => lineTotalChange(i, e.target.value)}
                aria-label="行整单总额"
                title={isHourly ? '本间钟点房整单总额（元），按小时折合单价入账' : '行整单总额（元）'}
              />
              <span className="bl-amt" style={{ color: 'var(--text-secondary)', fontWeight: 400, fontSize: 12 }}>折合 {fmtMoney(unit)}/{isHourly ? '小时' : '晚'}</span>
              <button className="icon-btn" aria-label="移除该房间" onClick={() => removeLine(i)}><X size={14} /></button>
            </div>
          )
        })}
      </div>
      <Field label="来源">
        <select className="select" value={channelId ?? ''} onChange={e => setChannelId(e.target.value ? Number(e.target.value) : null)}>
          {channels.map(c => <option key={c.id} value={c.id}>{c.name}</option>)}
        </select>
      </Field>
      {/* 预收款（选填）：押金/订金/预付款，创建时一并入账；多间预订只收一次（随第一行） */}
      <Field label={`预收款（选填，元）${lines.length > 1 ? ' · 整单收一次' : ''}`}
             hint="预订阶段可提前收款（押金 / 订金 / 预付全款），创建时一并入账。">
        <input
          className="input" inputMode="decimal" value={depositText}
          placeholder="如：500（押金）· 留空则到店结清"
          onChange={e => setDepositText(moneyInputText(e.target.value))}
        />
      </Field>
      {round2(Number(depositText) || 0) > 0 && (
        <div className="form-row">
          <Field label="收款方式">
            <select className="select" value={depositMethod} onChange={e => setDepositMethod(e.target.value)}>
              {(payMethods.data ?? []).map(m => <option key={m.code} value={m.code}>{m.name}</option>)}
            </select>
          </Field>
          <Field label="款项备注">
            <input className="input" value={depositRemark} maxLength={120} onChange={e => setDepositRemark(e.target.value)} placeholder="如：代收押金、订金、预付全款" />
          </Field>
        </div>
      )}
    </Drawer>
  )
}

/** 房态卡片悬浮概要浮卡：展示客户信息、住期/间夜、应收实收与结账状态、备注与单号 */
function BlockHoverSummary({
  info,
  cardRef,
}: {
  info: BlockHoverInfo
  cardRef: React.RefObject<HTMLDivElement>
}) {
  const { block: b, roomNo, roomTypeName } = info
  const isHourly = b.stay_type === 'hourly'
  const totalNights = stayNights(b)
  const isChain = !!b.chain?.length
  const statusBadge = RES_STATUS_BADGE[b.status] ?? { color: 'gray' as const, label: b.status }
  const overAmt = round2(b.paid_total - b.items_total)
  const isOver = overAmt > 0
  const isOwe = !isOver && b.balance_due > 0
  const isPreArrival = b.status === 'pending' || b.status === 'confirmed'
  const isEarlyOut = b.status === 'checked_out' && !!b.actual_check_out && b.actual_check_out < b.check_out
  const isOvertime = isHourly && b.status === 'checked_in' && (b.overtime_minutes ?? 0) > 0
  const hhmm = (iso?: string) => (iso && iso.length >= 16 ? iso.slice(11, 16) : '')

  return (
    <div
      className="cal-hover-card"
      ref={cardRef}
      role="tooltip"
      style={{ ['--src' as any]: b.channel_color }}
    >
      <div className="chc-head">
        <div className="chc-guest">
          <span className="chc-name">{b.guest_name || '未填姓名'}</span>
          {b.guest_vip && <Badge color="purple">{b.guest_vip}</Badge>}
        </div>
        <Badge color={statusBadge.color}>{statusBadge.label}</Badge>
      </div>

      <div className="chc-meta">
        <span>{roomNo} · {roomTypeName}</span>
        {b.channel_name && (
          <span className="chc-src">
            <i style={{ background: b.channel_color }} />
            {b.channel_name}
          </span>
        )}
        {b.guest_phone && <span className="chc-phone">{maskPhone(b.guest_phone)}</span>}
      </div>

      <div className="chc-stay">
        <div className="chc-dates">
          <div className="chc-date-col">
            <span className="chc-lab">入住日期</span>
            <b className="chc-val">{b.check_in}</b>
          </div>
          <span className="chc-arrow" aria-hidden="true">→</span>
          <div className="chc-date-col">
            <span className="chc-lab">离店日期</span>
            <b className="chc-val">{b.check_out}</b>
          </div>
        </div>
        <div className={`chc-nights${isOvertime ? ' overtime' : ''}`}>
          {isHourly ? `钟点 ${b.hours ?? 0} 小时` : `${totalNights} 间夜`}
        </div>
      </div>

      {isHourly && b.check_in_at && b.due_at && (
        <div className={`chc-subline${isOvertime ? ' danger' : ''}`}>
          <span>时段 {hhmm(b.check_in_at)} – {hhmm(b.due_at)}</span>
          {isOvertime && <b>已超时 {b.overtime_minutes} 分钟</b>}
        </div>
      )}
      {isEarlyOut && (
        <div className="chc-subline">
          <span>实际离店：{b.actual_check_out}（提前退房）</span>
        </div>
      )}

      <div className="chc-money">
        <div className="chc-mcol">
          <span className="chc-lab">应收</span>
          <b className="chc-num">{fmtMoney(b.items_total)}</b>
        </div>
        <div className="chc-mcol">
          <span className="chc-lab">实收</span>
          <b className="chc-num accent">{fmtMoney(b.paid_total)}</b>
        </div>
        <div className="chc-mcol">
          <span className="chc-lab">{isOver ? '多收待退' : isOwe ? (isPreArrival ? '待付金额' : '未结欠款') : '账务状态'}</span>
          <b className={`chc-num ${isOver ? 'purple' : isOwe ? (isPreArrival ? 'warning' : 'danger') : 'success'}`}>
            {isOver ? fmtMoney(overAmt) : isOwe ? fmtMoney(b.balance_due) : '已结清'}
          </b>
        </div>
      </div>

      {b.notes && (
        <div className="chc-notes">
          <span>备注：</span>{b.notes}
        </div>
      )}

      <div className="chc-foot">
        <span>{isChain ? `连住 ${b.chain!.length} 笔订单` : `单号 ${b.code}`}</span>
        <span>{isChain ? '点击查看逐笔明细' : '点击查看详情'}</span>
      </div>
    </div>
  )
}
