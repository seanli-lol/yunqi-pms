/* API 客户端：JWT + 酒店上下文注入 */
import { useQuery } from '@tanstack/react-query'
import { isNativeApp } from './mobile/platform'

export interface LoginUser {
  id: number
  name: string
  username: string
  role: 'platform_admin' | 'admin' | 'receptionist' | 'housekeeper'
  role_label: string
  hotel_id: number | null
  hotel_name: string | null
  /** 员工可访问的酒店 id 集合（主店在前）；platform_admin 为空数组（恒可访问全部） */
  hotel_ids?: number[]
}

const API_BASE_KEY = 'pms_api_base'

function validateApiBase(raw: string): string {
  const clean = raw.trim().replace(/\/+$/, '')
  if (!clean) return ''
  let parsed: URL
  try {
    parsed = new URL(clean)
  } catch {
    throw new Error('服务器地址格式无效，请填写完整 URL（如 https://example.com:8081）')
  }
  if (parsed.username || parsed.password) {
    throw new Error('服务器地址不能包含账号密码')
  }
  const isLocal = parsed.hostname === 'localhost' || parsed.hostname === '127.0.0.1' || parsed.hostname === '10.0.2.2'
  if (parsed.protocol !== 'https:' && !(parsed.protocol === 'http:' && isLocal)) {
    throw new Error('生产服务器地址必须使用 https:// 协议')
  }
  return parsed.origin + (parsed.pathname === '/' ? '' : parsed.pathname.replace(/\/+$/, ''))
}

/** 后端基址：Web 构建固定同源相对 /api（忽略 localStorage 防 XSS 劫持凭据）；Capacitor 原生 App 支持自定义 */
export function getApiBase(): string {
  if (isNativeApp()) {
    try {
      const custom = localStorage.getItem(API_BASE_KEY)?.trim()
      if (custom) return validateApiBase(custom)
    } catch { /* ignore invalid stored url */ }
  }
  const envBase = (import.meta.env.VITE_API_BASE as string | undefined)?.trim()
  return envBase ? envBase.replace(/\/+$/, '') : ''
}

export function setApiBase(url: string) {
  const clean = validateApiBase(url)
  try {
    if (clean) localStorage.setItem(API_BASE_KEY, clean)
    else localStorage.removeItem(API_BASE_KEY)
  } catch { /* ignore */ }
}

export function apiUrl(path: string): string {
  if (/^https?:\/\//i.test(path)) return path
  const base = getApiBase()
  return base ? `${base}${path.startsWith('/') ? path : `/${path}`}` : path
}

let token: string | null = localStorage.getItem('pms_token')
let refreshToken: string | null = localStorage.getItem('pms_refresh')
// 访问令牌到期时间（毫秒时间戳）；0 表示未知（老会话），此时靠 401 兜底续期
let tokenExp = Number(localStorage.getItem('pms_token_exp') || 0)
let hotelResolver: () => number | null = () => null

export function setAuthToken(t: string | null) {
  token = t
  if (t) localStorage.setItem('pms_token', t)
  else localStorage.removeItem('pms_token')
}

export function setRefreshToken(t: string | null) {
  refreshToken = t
  if (t) localStorage.setItem('pms_refresh', t)
  else localStorage.removeItem('pms_refresh')
}

/** 记录访问令牌到期时间（毫秒时间戳）；提前 60s 主动续期 */
export function setTokenExpiry(expMs: number | null) {
  tokenExp = expMs ?? 0
  if (expMs) localStorage.setItem('pms_token_exp', String(expMs))
  else localStorage.removeItem('pms_token_exp')
}

export function getAuthToken() {
  return token
}

export function getRefreshToken() {
  return refreshToken
}

/** 清除本地登录态（token / 刷新令牌 / 用户 / 酒店上下文） */
export function clearAuthStorage() {
  setAuthToken(null)
  setRefreshToken(null)
  setTokenExpiry(null)
  localStorage.removeItem('pms_user')
  localStorage.removeItem('pms_active_hotel')
}

/** 平台管理员/多店员工登录后注册当前操作酒店（业务接口自动带 hotel_id） */
export function setHotelResolver(fn: () => number | null) {
  hotelResolver = fn
}

// 模块加载即从 localStorage 恢复上一次操作酒店：AuthProvider 的 useEffect 是异步恢复，
// 而页面子组件的 react-query 在挂载时就发首波请求——不在这里同步兜底，刷新后首屏
// 会以「无 hotel_id」请求、后端回落主店，切店后刷新一瞬显示回主店数据（真机踩过）。
hotelResolver = (() => {
  try {
    const raw = localStorage.getItem('pms_active_hotel')
    if (!raw) return hotelResolver
    const active = JSON.parse(raw) as { id: number | null }
    return active?.id != null ? () => active.id : hotelResolver
  } catch { return hotelResolver }
})()

export class ApiError extends Error {
  status: number
  data: any
  constructor(status: number, data: any) {
    super(typeof data === 'string' ? data : (data?.detail?.message ?? data?.detail ?? '请求失败'))
    this.status = status
    this.data = data
  }
}

// CapacitorHttp 启用时 GET 走 WebView 拦截器（带 Chrome WebView UA），而 POST/PATCH/DELETE 走原生
// HttpURLConnection（默认 Dalvik UA），会导致后端基于 IP+UA 的验证码指纹校验在 GET 出题与 POST 校验间恒不匹配。
// 仅在原生容器下通过 Capacitor 约定的 x-cap-user-agent 统一透传浏览器 UA（原生层会转为 User-Agent 并剥离此临时头）。
function withNativeHeaders(headers: Record<string, string> = {}): Record<string, string> {
  if (isNativeApp() && typeof navigator !== 'undefined' && navigator.userAgent) {
    headers['x-cap-user-agent'] = navigator.userAgent
  }
  return headers
}

// 静默续期单飞：并发请求共享同一个 refresh，避免轮换令牌被并发消费
let refreshing: Promise<'ok' | 'unauthorized' | 'network'> | null = null
let redirectingToLogin = false

async function refreshSession(failedToken?: string | null): Promise<'ok' | 'unauthorized' | 'network'> {
  // 若另一并发请求刚刚已经刷新成功并换出新 token，直接复用不再二次轮换
  if (failedToken && token && token !== failedToken) return 'ok'
  if (!refreshToken) return 'unauthorized'
  if (refreshing) return refreshing
  refreshing = (async () => {
    try {
      const res = await fetch(apiUrl('/api/auth/refresh'), {
        method: 'POST',
        headers: withNativeHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ refresh_token: refreshToken }),
      })
      if (!res.ok) {
        if (res.status === 401 || res.status === 403) {
          clearAuthStorage()
          return 'unauthorized'
        }
        return 'network'
      }
      const d = await res.json()
      setAuthToken(d.token)
      setRefreshToken(d.refresh_token)
      setTokenExpiry(Date.now() + d.expires_in * 1000)
      return 'ok'
    } catch {
      // 网络抖动/弱网超时不清空本地登录态，避免误踢下线
      return 'network'
    } finally {
      refreshing = null
    }
  })()
  return refreshing
}

function redirectToLoginOnce() {
  if (redirectingToLogin) return
  redirectingToLogin = true
  clearAuthStorage()
  if (window.location.pathname !== '/login') {
    window.location.href = '/login'
  }
}

async function requestRaw<T = any>(method: string, path: string, body?: any, opts?: { skipHotel?: boolean }): Promise<{ data: T; headers: Headers }> {
  // 访问令牌临近过期（<60s）先主动续期，省一次 401 往返
  if (token && refreshToken && tokenExp && tokenExp - Date.now() < 60_000 && !path.startsWith('/api/auth/')) {
    await refreshSession()
  }

  const send = async () => {
    const usedToken = token
    const headers = withNativeHeaders()
    if (usedToken) headers.Authorization = `Bearer ${usedToken}`
    let url = path
    let payload: string | undefined

    if (body !== undefined) {
      headers['Content-Type'] = 'application/json'
      payload = JSON.stringify(body)
    }
    // 平台管理员/多店员工的业务请求自动注入当前酒店（避免重复拼接 hotel_id 或污染数组 body）
    const activeHotel = hotelResolver()
    if (!opts?.skipHotel && activeHotel !== null) {
      const hasHotelQuery = /(?:[?&])hotel_id=/.test(url)
      if (method === 'GET') {
        if (!hasHotelQuery) url += (url.includes('?') ? '&' : '?') + `hotel_id=${activeHotel}`
      } else if (payload) {
        try {
          const obj = JSON.parse(payload)
          if (obj && typeof obj === 'object' && !Array.isArray(obj)) {
            if (obj.hotel_id === undefined) obj.hotel_id = activeHotel
            payload = JSON.stringify(obj)
          } else if (!hasHotelQuery) {
            url += (url.includes('?') ? '&' : '?') + `hotel_id=${activeHotel}`
          }
        } catch { /* ignore */ }
      } else if (!hasHotelQuery) {
        url += (url.includes('?') ? '&' : '?') + `hotel_id=${activeHotel}`
      }
    }
    const res = await fetch(apiUrl(url), { method, headers, body: payload })
    return { res, usedToken }
  }

  let { res, usedToken } = await send()
  // 登录态失效：先用刷新令牌静默续期并重试一次（鉴权依赖在 handler 前抛 401，重试无副作用）
  if (res.status === 401 && !path.startsWith('/api/auth/')) {
    const status = await refreshSession(usedToken)
    if (status === 'ok') {
      ;({ res } = await send())
    }
    if (status === 'unauthorized' || (status === 'ok' && res.status === 401)) {
      redirectToLoginOnce()
    }
  }
  const text = await res.text()
  let data: any = null
  if (text) {
    try {
      data = JSON.parse(text)
    } catch {
      data = res.ok ? text : `服务器响应异常（HTTP ${res.status}）`
    }
  }
  if (!res.ok) throw new ApiError(res.status, data)
  return { data: data as T, headers: res.headers }
}

async function request<T = any>(method: string, path: string, body?: any, opts?: { skipHotel?: boolean }): Promise<T> {
  const { data } = await requestRaw<T>(method, path, body, opts)
  return data
}

export interface PageResult<T> {
  items: T[]
  total: number
}

export const api = {
  get: <T = any>(p: string, opts?: { skipHotel?: boolean }) => request<T>('GET', p, undefined, opts),
  getPage: async <T = any>(p: string, opts?: { skipHotel?: boolean }): Promise<PageResult<T>> => {
    const { data, headers } = await requestRaw<T[]>('GET', p, undefined, opts)
    const items = Array.isArray(data) ? data : []
    const rawTotal = headers.get('X-Total-Count')
    const parsed = rawTotal !== null ? Number(rawTotal) : NaN
    return { items, total: Number.isFinite(parsed) ? parsed : items.length }
  },
  post: <T = any>(p: string, body?: any, opts?: { skipHotel?: boolean }) => request<T>('POST', p, body ?? {}, opts),
  patch: <T = any>(p: string, body?: any) => request<T>('PATCH', p, body),
  delete: <T = any>(p: string) => request<T>('DELETE', p),
}

// ---------- 类型 ----------
export interface Hotel { id: number; name: string; city: string; address: string; contact_name: string; is_active: boolean; room_count: number; staff_count: number; status: string }
export interface Channel { id: number; name: string; color: string; sort_order: number; is_active: boolean }
/** 收款方式（设置页可配置，各店独立）；payments.method 存稳定 code，默认项 cash/wechat/alipay/card */
export interface PayMethod { id: number; code: string; name: string; remark: string; sort_order: number; is_active: boolean }
/** 钟点价档位：hours=时长（1–12），price=该时长的整单总价（如 2 小时/¥80）；空数组 = 该房型不支持钟点房 */
export interface HourlyTier { hours: number; price: number }
export interface RoomType { id: number; name: string; base_price: number; hourly_price: number; hourly_rates: HourlyTier[]; capacity: number; description: string; room_count: number }
export interface Room { id: number; room_number: string; floor: number; status: string; notes: string; room_type_id: number; room_type_name: string; base_price: number; hourly_price?: number; hourly_tiers?: HourlyTier[] }
export interface CalBlock {
  id: number; code: string; guest_id?: number; guest_name: string
  guest_phone?: string; guest_vip?: string; notes?: string
  channel_id: number | null
  channel_name: string; channel_color: string
  check_in: string; check_out: string; actual_check_out?: string | null; status: string; rate: number
  stay_type?: string; hours?: number
  // 金额分列（退房角标明细卡用）：应收 = Σ folio_items，已收 = Σ payments，余额 = 应收 - 已收
  balance_due: number; items_total: number; paid_total: number
  col_start: number; nights: number
  // 提前退房截断：灰块存根止于实际离店日（stub_cut=末日压左1/3）。
  // 当日入住当日退（stub_nights==1，钟点房/当日往返）由前端聚合为格角「退房」角标；
  // 原「可售」虚纹已退役——截断后右侧空白即可售
  truncated?: boolean; stub_nights?: number; stub_cut?: boolean
  // 前端合并「同一客人、同一房、日期首尾相接」的连住预订后合成的展示方块（后端不产出）：
  // chain = 被合并的多笔原订单（按 check_in 升序），length>0 即表示这是合并长条
  chain?: CalBlock[]
  // 钟点房到时提醒（仅 checked_in 钟点单输出）：到时 = 实际入住时刻 + 购买小时数，
  // overtime_minutes > 0 即「已超时」（前端整块变红 + 右下角提醒卡）
  check_in_at?: string; due_at?: string; overtime_minutes?: number
}
export interface BoardRoom {
  id: number; number: string; floor: number; status: string; notes: string
  room_type_name: string; base_price: number; hourly_price?: number; hourly_tiers?: HourlyTier[]
  current_guest: string | null; current_check_out: string | null; current_code: string | null
  blocks: CalBlock[]
}
export interface BoardGroup { room_type_id: number; name: string; rooms: BoardRoom[] }
export interface Board {
  start: string; days: number
  day_list: { date: string; weekday: string; is_today: boolean }[]
  remain: number[]
  groups: BoardGroup[]
}
export interface Reservation {
  id: number; code: string; guest_id: number; guest_name: string; guest_phone: string
  vip_level: string; room_type_id: number; room_type_name: string
  room_id: number | null; room_number: string | null
  room_status?: string | null
  check_in: string; check_out: string; nights: number; status: string
  actual_check_out?: string | null
  channel_id: number | null; channel_name: string | null; channel_color: string | null
  rate: number; stay_type: string; hours: number
  notes: string; balance_due: number
  /** 多收应退款（max(0, 已收 - 应收)）：超付场景单独暴露，避免被 balance_due 归零吞掉 */
  refund_due?: number
  /** 已收合计（Σ payments）：预订阶段提前收款（押金/预付款）后列表「已收」徽章据此展示 */
  paid_total?: number
  /** 房费合计（Σ room_charge 账目）：连住合并/分段计价后 ≠ rate × nights，
      「房费」展示与「房价总额」初值一律取它 */
  room_charge_total?: number
  /** 仅创建响应：本次开单被并入已有连住订单（未新建订单） */
  merged?: boolean
  operator_name: string | null; created_at: string
}
export interface ReservationStatusCounts {
  all: number
  pending: number
  confirmed: number
  checked_in: number
  checked_out: number
  no_show: number
  cancelled: number
}
export interface BillingSummary {
  total_count: number
  inhouse_count: number
  inhouse_unpaid_count: number
  inhouse_unpaid_amount: number
  unpaid_count: number
  unpaid_amount: number
  overpaid_count: number
  overpaid_amount: number
}
export interface BillingResponse {
  summary: BillingSummary
  total: number
  items: Reservation[]
}
export interface ReportOverview {
  summary: {
    occupancy: number; adr: number; revpar: number
    revenue_total: number; revenue_room: number; revenue_other: number
    sold_nights: number; days: number; rooms: number
  }
  trends: { date: string; occupancy: number; revenue: number; revenue_room: number; revenue_other: number }[]
  room_types: { room_type_id: number; name: string; rooms: number; occupancy: number; adr: number; revenue: number }[]
}
export interface ReportInsightKpi {
  key: 'occupancy' | 'adr' | 'revpar' | 'revenue'
  label: string
  value_text: string
  status: 'good' | 'warn' | 'risk' | 'neutral'
  plain_meaning: string
  diagnosis: string
}
export interface ReportInsightHighlight {
  type: 'positive' | 'warning' | 'risk'
  title: string
  detail: string
}
export interface ReportInsightAction {
  priority: 'high' | 'medium' | 'low'
  category: string
  title: string
  detail: string
  expected_impact: string
}
export interface ReportInsightReport {
  health: 'good' | 'warn' | 'risk' | 'empty'
  health_label: string
  headline: string
  summary: string
  kpi_explainers: ReportInsightKpi[]
  highlights: ReportInsightHighlight[]
  actions: ReportInsightAction[]
  copy_text: string
}
export interface ReportInsightSnapshot {
  fingerprint: string
  context: {
    hotel_name: string
    city: string
    total_rooms: number
    from_date: string
    to_date: string
    days: number
    is_single_day: boolean
    has_data: boolean
  }
  current: {
    occupancy: number; adr: number; revpar: number
    revenue_total: number; revenue_room: number; revenue_other: number
    sold_nights: number; available_nights: number; days: number; rooms: number
  }
  vs_previous: {
    from_date: string; to_date: string
    occupancy: number; adr: number; revpar: number; revenue_total: number; sold_nights: number
    occupancy_diff: number; adr_pct: number | null; revpar_pct: number | null; revenue_pct: number | null
  }
  baseline_30d: {
    from_date: string; to_date: string
    occupancy: number; adr: number; revpar: number; daily_avg_revenue: number
    occupancy_diff: number; adr_pct: number | null; revpar_pct: number | null
  }
  baseline_7d: {
    from_date: string; to_date: string
    occupancy: number; adr: number; revpar: number; daily_avg_revenue: number
    occupancy_diff: number; adr_pct: number | null; revpar_pct: number | null
  } | null
  avg_discount_rate: number | null
  room_types: {
    room_type_id: number; name: string; rooms: number; base_price: number
    sold_nights: number; occupancy: number; adr: number; revpar: number
    revenue: number; revenue_share_pct: number; discount_rate: number | null
  }[]
  channels: {
    name: string; is_ota: boolean; orders: number; sold_nights: number
    revenue: number; adr: number; nights_share_pct: number; revenue_share_pct: number
  }[]
  ota_share_pct: number
  ota_revenue_share_pct: number
  stay_structure: {
    overnight_nights: number; hourly_orders: number; hourly_nights: number
    overnight_revenue: number; hourly_revenue: number; hourly_revenue_share_pct: number
    avg_los: number; avg_lead_days: number
    unique_guests: number; repeat_guests: number; repeat_guest_rate_pct: number
  }
  week_pattern: {
    source: 'period' | 'baseline_30d'
    weekday_days: number; weekend_days: number
    weekday_occ: number; weekend_occ: number; occ_gap: number
    weekday_adr: number; weekend_adr: number; adr_gap: number
  } | null
  risks: {
    total_booked: number; cancelled_count: number; cancel_rate_pct: number
    no_show_count: number; no_show_rate_pct: number
    unpaid_count: number; unpaid_amount: number
    refund_count: number; refund_amount: number
    maintenance_rooms: number; maintenance_pct: number
  }
}
export interface ReportInsightResponse {
  source: 'ai' | 'rule'
  cached: boolean
  llm_enabled: boolean
  can_enhance: boolean
  model: string | null
  generated_at: string
  fallback_reason: string | null
  report: ReportInsightReport
  snapshot: ReportInsightSnapshot
}
export interface OpLog { id: number; time: string; action: string; summary: string; operator: string }
/** 钟点房到时提醒行（GET /api/reservations/overtime，30s 轮询；按超时降序） */
export interface HourlyOvertimeItem {
  reservation_id: number; code: string; room_number: string
  guest_name: string; channel_name: string
  hours: number; check_in_at: string; due_at: string; overtime_minutes: number
  balance_due: number
}
/** 在住登记信息更正（字段为 null 表示不修改） */
export interface RegistrationBody {
  guest_name?: string
  guest_phone?: string
  /** 普通房：改入住天数（离店日 = 入住日 + 天数） */
  nights?: number
  rate?: number
  /** 整单房费总价（直接按原值重算首条房费，避免除不尽丢分） */
  total_amount?: number
  channel_id?: number | null
  notes?: string
}
/** 更正实收：把整单已收金额调整到目标总额 */
export interface PaidTotalBody {
  amount: number
  method?: string
}
export interface Folio {
  items: { id: number; category: string; description: string; amount: number; created_at: string; operator: string }[]
  payments: { id: number; method: string; amount: number; remark: string; created_at: string; operator: string }[]
  total_charge: number
  total_paid: number
  balance_due: number
}
export interface Guest {
  id: number; name: string; phone: string; id_number: string; vip_level: string; notes: string
  stay_count: number; total_spend: number; last_stay: string | null
  history?: { reservation_id: number; room_number: string; check_in: string; check_out: string; status: string; amount: number }[]
}
export interface DashRoomTypeSale {
  room_type_id: number
  name: string
  total_rooms: number
  sold: number
  overnight: number
  hourly: number
}
export interface DashData {
  occupancy_today: number
  sold_today: number
  overnight_today?: number
  hourly_today?: number
  room_type_sales_today?: DashRoomTypeSale[]
  occupancy_yesterday: number
  sold_yesterday: number
  overnight_yesterday?: number
  hourly_yesterday?: number
  room_type_sales_yesterday?: DashRoomTypeSale[]
  occupied: number; total_rooms: number
  arrivals: number; arrivals_ready: number; departures: number
  overdue_departures?: number
  unpaid_count: number; unpaid_amount: number; pending_confirm: number
  refund_count?: number; refund_amount?: number
  maintenance_count: number
  revenue_today: number; revenue_room: number; revenue_other: number
  today_label: string
  yesterday_label?: string
  arrival_items: Reservation[]
  departure_items: Reservation[]
  unpaid_items: Reservation[]
}
export interface HotelBrief { id: number; name: string }
export interface UserRow {
  id: number; name: string; username: string; role: string; role_label: string
  hotel_id: number | null; hotel_name: string | null; is_active: boolean; last_login_at: string | null
  /** 绑定酒店集合（主店在前）；platform_admin 为空数组 */
  hotels?: HotelBrief[]
}

/** 金额显示：统一两位小数（保留到分） */
export function fmtMoney(n: number): string {
  return '¥' + n.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

/** 金额按分取整（四舍五入 half-up）：Math.round(v*100) 有二进制尾差（4.025*100=402.4999…），
 *  走 e 记法字符串中转规避；金额输入解析 / 整单总额折算单价统一走此函数 */
export function round2(v: number): number {
  return Number(Math.round(parseFloat(`${v}e2`)) + 'e-2')
}

/** 金额输入过滤：只留数字与一个小数点（「最多保留到分」由提交时 round2 兜底） */
export function moneyInputText(v: string): string {
  const s = v.replace(/[^\d.]/g, '')
  const i = s.indexOf('.')
  return i === -1 ? s : s.slice(0, i + 1) + s.slice(i + 1).replace(/\./g, '')
}

export function maskPhone(p: string): string {
  return p && p.length === 11 ? p.slice(0, 3) + '****' + p.slice(7) : p
}

export function md(iso: string): string {
  const [y, m, d] = iso.split('-')
  return `${Number(m)}/${Number(d)}`
}

/** 带时间的 iso（账目/收款 created_at）→ 「M/D」短日期 */
export function mdt(iso: string): string {
  return iso.slice(5, 10).replace('-', '/')
}

export function addDaysIso(iso: string, n: number): string {
  const [y, m, d] = iso.split('-').map(Number)
  const dt = new Date(y, m - 1, d + n)
  const pad = (x: number) => (x < 10 ? '0' : '') + x
  return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}`
}

export function todayIso(): string {
  const dt = new Date()
  const pad = (x: number) => (x < 10 ? '0' : '') + x
  return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}`
}

export const RES_STATUS_LABEL: Record<string, string> = {
  pending: '待确认', confirmed: '已确认', checked_in: '已入住',
  checked_out: '已离店', cancelled: '已取消', no_show: '未到店',
}

export const ROOM_STATUS_LABEL: Record<string, string> = {
  vacant_clean: '空净 · 可售', vacant_dirty: '空脏 · 待清洁',
  occupied: '在住', maintenance: '维修',
}

/** 老 code 兜底映射：收款方式被物理删除后，历史账单仍可读 */
export const PAY_METHOD_LABEL: Record<string, string> = {
  cash: '现金', wechat: '微信', alipay: '支付宝', card: '刷卡',
}

/** 收款方式展示名：配置名优先（改名后历史记录也显示新名），再走老 code 兜底 */
export function payMethodLabel(pms: PayMethod[] | undefined | null, code: string): string {
  return pms?.find(m => m.code === code)?.name ?? PAY_METHOD_LABEL[code] ?? code
}

/** 各处收款下拉共用（只含启用项）；staleTime 0——设置页改完，收款弹层立即生效 */
export function usePayMethods() {
  return useQuery({
    queryKey: ['pay-methods'],
    queryFn: () => api.get<PayMethod[]>('/api/payment-methods'),
    staleTime: 0,
  })
}

/** 操作日志 action → 中文标签（报表页与预订详情共用） */
export const OP_ACTION_LABEL: Record<string, string> = {
  reservation_create: '创建预订', reservation_confirm: '确认预订', reservation_cancel: '取消预订',
  reservation_no_show: '标记未到店', reservation_no_show_undo: '撤销未到店',
  reservation_move: '编辑预订', reservation_extend: '延住', reservation_edit: '编辑登记',
  reservation_merge: '连住并入',
  check_in: '办理入住', check_in_undo: '撤销入住', check_out: '退房结算', check_out_undo: '撤销退房',
  payment: '收款', payment_adjust: '更正实收', payment_delete: '删除收款', folio_add: '加收费用',
  room_status: '房态调整', room_create: '新增客房', room_update: '编辑客房', room_delete: '删除客房',
  room_type_create: '新增房型', room_type_update: '更新房型',
  guest_create: '新增客人', guest_update: '更新客人',
  hotel_create: '新增酒店', hotel_update: '更新酒店',
  user_create: '新增员工', user_update: '更新员工',
  channel_create: '新增渠道', channel_update: '更新渠道',
  channel_disable: '停用渠道', channel_delete: '删除渠道',
  paymethod_create: '新增收款方式', paymethod_update: '更新收款方式',
  paymethod_disable: '停用收款方式', paymethod_delete: '删除收款方式',
  // 历史库遗留的清洁任务日志（功能已下线，保住旧记录的展示）
  housekeeping_create: '清洁任务', housekeeping_start: '清洁任务', housekeeping_done: '清洁任务',
}

/** 操作日志 action → 徽章颜色 */
export const OP_ACTION_COLOR: Record<string, string> = {
  reservation_create: 'blue', reservation_confirm: 'green', reservation_cancel: 'red',
  reservation_no_show: 'orange', reservation_no_show_undo: 'blue',
  reservation_move: 'blue', reservation_extend: 'purple', reservation_edit: 'blue',
  reservation_merge: 'purple',
  check_in: 'green', check_in_undo: 'orange', check_out: 'gray', check_out_undo: 'orange',
  payment: 'green', payment_adjust: 'blue', payment_delete: 'red', folio_add: 'orange',
  room_status: 'gray', room_create: 'blue', room_update: 'blue', room_delete: 'red',
  room_type_create: 'blue', room_type_update: 'blue',
  guest_create: 'blue', guest_update: 'blue',
  hotel_create: 'blue', hotel_update: 'blue',
  user_create: 'blue', user_update: 'blue',
  channel_create: 'blue', channel_update: 'blue',
  channel_disable: 'gray', channel_delete: 'red',
  paymethod_create: 'blue', paymethod_update: 'blue',
  paymethod_disable: 'gray', paymethod_delete: 'red',
  // 历史库遗留的清洁任务日志（功能已下线，保住旧记录的展示）
  housekeeping_create: 'gray', housekeeping_start: 'gray', housekeeping_done: 'gray',
}
