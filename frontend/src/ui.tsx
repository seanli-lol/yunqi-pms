import { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react'
import { X } from 'lucide-react'
import { useBackHandler } from './mobile/platform'

/* ---------- Toast ---------- */
const ToastCtx = createContext<(msg: string) => void>(() => {})
export const useToast = () => useContext(ToastCtx)

export function ToastProvider({ children }: { children: React.ReactNode }) {
  const [msg, setMsg] = useState<string | null>(null)
  const timer = useRef<number>(0)
  const toast = useCallback((m: string) => {
    setMsg(m)
    clearTimeout(timer.current)
    timer.current = window.setTimeout(() => setMsg(null), 2400)
  }, [])
  return (
    <ToastCtx.Provider value={toast}>
      {children}
      <div className={`toast${msg ? ' show' : ''}`} role="status">{msg}</div>
    </ToastCtx.Provider>
  )
}

/* ---------- Overlay（对话框 / 抽屉） ---------- */
/* 滚动锁引用计数：叠层弹层（抽屉 + 对话框）关闭内层时不会误解锁背景 */
let overlayOpenCount = 0
function lockBodyScroll() {
  overlayOpenCount += 1
  document.body.style.overflow = 'hidden'
}
function unlockBodyScroll() {
  overlayOpenCount = Math.max(0, overlayOpenCount - 1)
  if (overlayOpenCount === 0) document.body.style.overflow = ''
}

export function Overlay({ open, onClose, children, drawer = false, passthrough = false }: {
  open: boolean
  onClose: () => void
  children: React.ReactNode
  drawer?: boolean
  /** 透明遮罩 + 点击穿透到背景（房态盘抽屉开着仍可点日历）；此时不加 body 滚动锁 */
  passthrough?: boolean
}) {
  // Android 硬件/手势返回键统一拦截：收款、入住、延住、编辑预订等共享 Dialog 打开时按返回只关弹层不退 App
  useBackHandler(open && !passthrough, onClose)

  useEffect(() => {
    if (!open || passthrough) return
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose() }
    document.addEventListener('keydown', onKey)
    lockBodyScroll()
    return () => {
      document.removeEventListener('keydown', onKey)
      unlockBodyScroll()
    }
  }, [open, onClose, passthrough])
  if (!open) return null
  return (
    <div
      className={`overlay${drawer ? ' drawer-wrap open' : ''}${passthrough ? ' passthrough' : ''}`}
      onMouseDown={(e) => { if (e.target === e.currentTarget) onClose() }}
    >
      {children}
    </div>
  )
}

export function Dialog({ open, onClose, title, sub, children, foot, wide = false }: {
  open: boolean
  onClose: () => void
  title: React.ReactNode
  sub?: React.ReactNode
  children: React.ReactNode
  foot?: React.ReactNode
  wide?: boolean
}) {
  return (
    <Overlay open={open} onClose={onClose}>
      <div className={`dialog${wide ? ' wide' : ''}`} role="dialog" aria-modal="true">
        <div className="dialog-head">
          <div>
            <div className="dialog-title">{title}</div>
            {sub && <div className="dialog-sub">{sub}</div>}
          </div>
          <button className="icon-btn" aria-label="关闭" onClick={onClose}><X size={15} /></button>
        </div>
        <div className="dialog-body">{children}</div>
        {foot && <div className="dialog-foot">{foot}</div>}
      </div>
    </Overlay>
  )
}

/** 应用内确认弹层：替代 window.confirm 的统一危险操作确认（问句 + info-row + danger-note 由调用方组织） */
export function ConfirmDialog({ open, onClose, onConfirm, title, sub, children, confirmText, busy = false }: {
  open: boolean
  onClose: () => void
  onConfirm: () => void
  title: React.ReactNode
  sub?: React.ReactNode
  children?: React.ReactNode
  confirmText: React.ReactNode
  busy?: boolean
}) {
  return (
    <Dialog open={open} onClose={onClose} title={title} sub={sub}
      foot={
        <>
          <button className="btn btn-ghost" onClick={onClose}>取消</button>
          <button className="btn btn-danger-ghost" disabled={busy} onClick={onConfirm}>{confirmText}</button>
        </>
      }>
      {children}
    </Dialog>
  )
}

export function Drawer({ open, onClose, title, sub, children, foot, passthrough = false, lg = false, head, bodyClass, footClass }: {
  open: boolean
  onClose: () => void
  title?: React.ReactNode
  sub?: React.ReactNode
  children: React.ReactNode
  foot?: React.ReactNode
  /** 透传给 Overlay：抽屉开着时点击穿透到日历（房态盘多房预订依赖） */
  passthrough?: boolean
  /** 加宽抽屉（订单详情 540px），不传 = 默认 460px */
  lg?: boolean
  /** 自定义抽屉头（订单详情双 tab 用）；传入时忽略 title/sub 的默认排版 */
  head?: React.ReactNode
  /** 覆盖内容区类名（订单详情用 .order-body） */
  bodyClass?: string
  /** 追加到 .dialog-foot 的类（订单详情左右分组用 .order-foot） */
  footClass?: string
}) {
  return (
    <Overlay open={open} onClose={onClose} drawer passthrough={passthrough}>
      <aside className={`drawer${lg ? ' drawer-lg' : ''}`} role="dialog" aria-modal="true">
        {head !== undefined ? (
          head
        ) : (
          <div className="dialog-head" style={{ paddingBottom: 16, borderBottom: '1px solid var(--hairline-soft)' }}>
            <div>
              {title && <div className="dialog-title">{title}</div>}
              {sub && <div className="dialog-sub">{sub}</div>}
            </div>
            <button className="icon-btn" aria-label="关闭" onClick={onClose}><X size={15} /></button>
          </div>
        )}
        <div className={bodyClass ?? 'card-body'} style={{ flex: 1, overflowY: 'auto' }}>{children}</div>
        {foot && <div className={footClass ? `dialog-foot ${footClass}` : 'dialog-foot'} style={{ borderTop: '1px solid var(--hairline-soft)' }}>{foot}</div>}
      </aside>
    </Overlay>
  )
}

/* ---------- 基础元素 ---------- */
export function PageHead({ title, desc, actions }: { title: string; desc?: React.ReactNode; actions?: React.ReactNode }) {
  return (
    <div className="page-head">
      <div>
        <h1 className="page-title">{title}</h1>
        {desc && <p className="page-desc">{desc}</p>}
      </div>
      {actions && <div className="page-actions">{actions}</div>}
    </div>
  )
}

export function Stat({ label, value, unit, sub }: { label: string; value: React.ReactNode; unit?: string; sub?: React.ReactNode }) {
  return (
    <div className="card stat">
      <div className="stat-label">{label}</div>
      <div className="stat-value">{value}{unit && <span className="unit">{unit}</span>}</div>
      {sub && <div className="stat-sub">{sub}</div>}
    </div>
  )
}

const BADGE_COLORS: Record<string, string> = {
  green: 'badge-green', orange: 'badge-orange', red: 'badge-red',
  blue: 'badge-blue', gray: 'badge-gray', purple: 'badge-purple',
}

export function Badge({ color = 'gray', children }: { color?: keyof typeof BADGE_COLORS; children: React.ReactNode }) {
  return <span className={`badge ${BADGE_COLORS[color]}`}>{children}</span>
}

export const RES_STATUS_BADGE: Record<string, { color: keyof typeof BADGE_COLORS; label: string }> = {
  pending: { color: 'orange', label: '待确认' },
  confirmed: { color: 'green', label: '已确认' },
  checked_in: { color: 'blue', label: '已入住' },
  checked_out: { color: 'gray', label: '已离店' },
  cancelled: { color: 'gray', label: '已取消' },
  no_show: { color: 'gray', label: '未到店' },
}

export function Segmented<T extends string>({ value, options, onChange }: {
  value: T
  options: { key: T; label: React.ReactNode }[]
  onChange: (v: T) => void
}) {
  return (
    <div className="segmented" role="tablist">
      {options.map(o => (
        <button key={o.key} className={value === o.key ? 'active' : ''} onClick={() => onChange(o.key)}>
          {o.label}
        </button>
      ))}
    </div>
  )
}

export function Field({ label, required, hint, children }: {
  label: string; required?: boolean; hint?: string; children: React.ReactNode
}) {
  return (
    <div className="field">
      <label className="label">{label}{required && <span className="req">*</span>}</label>
      {children}
      {hint && <span className="hint">{hint}</span>}
    </div>
  )
}

export function Empty({ text }: { text: string }) {
  return <div className="empty">{text}</div>
}

export function Spinner() {
  return (
    <div style={{ display: 'grid', placeItems: 'center', padding: '48px 0', color: 'var(--text-tertiary)' }}>
      加载中…
    </div>
  )
}

/** 输入防抖：避免搜索框每次按键都打后端 */
export function useDebounce<T>(value: T, delayMs = 300): T {
  const [debounced, setDebounced] = useState(value)
  useEffect(() => {
    const t = window.setTimeout(() => setDebounced(value), delayMs)
    return () => window.clearTimeout(t)
  }, [value, delayMs])
  return debounced
}

/** 轻量分页栏：展示总数与当前页范围，单页不占位 */
export function Pagination({ page, pageSize, total, onChange }: {
  page: number
  pageSize: number
  total: number
  onChange: (nextPage: number) => void
}) {
  const totalPages = Math.max(1, Math.ceil(total / pageSize))
  if (total <= pageSize) return null
  const from = (page - 1) * pageSize + 1
  const to = Math.min(total, page * pageSize)
  return (
    <div style={{
      display: 'flex', alignItems: 'center', justifyContent: 'space-between',
      padding: '12px 16px', borderTop: '1px solid var(--hairline-soft)',
      fontSize: 13, color: 'var(--text-secondary)', gap: 12, flexWrap: 'wrap',
    }}>
      <span>第 {from}–{to} 条，共 {total} 条</span>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
        <button type="button" className="btn btn-ghost btn-sm" disabled={page <= 1} onClick={() => onChange(page - 1)}>上一页</button>
        <span style={{ fontVariantNumeric: 'tabular-nums' }}>{page} / {totalPages}</span>
        <button type="button" className="btn btn-ghost btn-sm" disabled={page >= totalPages} onClick={() => onChange(page + 1)}>下一页</button>
      </div>
    </div>
  )
}
