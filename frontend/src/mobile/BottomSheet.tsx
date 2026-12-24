import { useEffect, useRef } from 'react'
import { createPortal } from 'react-dom'
import { X } from 'lucide-react'
import { useBackHandler } from './platform'

/* 叠层 BottomSheet 的 Esc LIFO 栈：按 Esc 只关最顶层，不一次关闭两层 */
const escStack: { id: number; onClose: () => void }[] = []
let nextEscId = 1
let escListening = false
function onGlobalEsc(e: KeyboardEvent) {
  if (e.key !== 'Escape' || !escStack.length) return
  e.stopPropagation()
  escStack[escStack.length - 1].onClose()
}
function ensureEscListener() {
  if (escListening) return
  document.addEventListener('keydown', onGlobalEsc)
  escListening = true
}
function maybeRemoveEscListener() {
  if (!escListening || escStack.length > 0) return
  document.removeEventListener('keydown', onGlobalEsc)
  escListening = false
}

export interface BottomSheetProps {
  open: boolean
  onClose: () => void
  title?: React.ReactNode
  sub?: React.ReactNode
  /** 自定义头部（订单详情双 Tab 用）；传入时覆盖 title/sub */
  head?: React.ReactNode
  /** 头部右侧附加徽章（放在关闭按钮左侧） */
  headExtra?: React.ReactNode
  children: React.ReactNode
  foot?: React.ReactNode
  /** 二级叠层（收款 / 延住 / 更多菜单 / 危险确认），z-index 高于主抽屉 */
  layer2?: boolean
  bodyStyle?: React.CSSProperties
}

export function BottomSheet({
  open,
  onClose,
  title,
  sub,
  head,
  headExtra,
  children,
  foot,
  layer2 = false,
  bodyStyle,
}: BottomSheetProps) {
  useBackHandler(open, onClose)

  const onCloseRef = useRef(onClose)
  onCloseRef.current = onClose

  useEffect(() => {
    if (!open) return
    const id = nextEscId++
    escStack.push({ id, onClose: () => onCloseRef.current() })
    ensureEscListener()
    return () => {
      const idx = escStack.findIndex(x => x.id === id)
      if (idx >= 0) escStack.splice(idx, 1)
      maybeRemoveEscListener()
    }
  }, [open])

  if (!open) return null

  return createPortal(
    <div
      className={`m-sheet-scrim open${layer2 ? ' top-layer' : ''}`}
      onMouseDown={(e) => { if (e.target === e.currentTarget) onClose() }}
    >
      <div className="m-sheet" role="dialog" aria-modal="true">
        <div className="m-sheet-handle" />
        {head !== undefined ? (
          head
        ) : (
          <div className="m-sheet-hd">
            <div style={{ minWidth: 0 }}>
              {title && <div className="m-sheet-title">{title}</div>}
              {sub && <div className="m-sheet-sub">{sub}</div>}
            </div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexShrink: 0 }}>
              {headExtra}
              <button type="button" className="m-sheet-x" aria-label="关闭" onClick={onClose}>
                <X size={16} strokeWidth={2.2} />
              </button>
            </div>
          </div>
        )}
        <div className="m-sheet-body" style={bodyStyle}>{children}</div>
        {foot && <div className="m-sheet-ft">{foot}</div>}
      </div>
    </div>,
    document.body,
  )
}
