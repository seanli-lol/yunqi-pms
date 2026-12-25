import { useEffect, useState } from 'react'
import { Capacitor } from '@capacitor/core'
import { App as CapApp } from '@capacitor/app'
import { Haptics, ImpactStyle } from '@capacitor/haptics'
import { Keyboard } from '@capacitor/keyboard'
import { StatusBar, Style } from '@capacitor/status-bar'

const MOBILE_MQ = '(max-width: 767px)'

/** 是否运行在 Capacitor 原生容器（Android / iOS APK）内 */
export function isNativeApp(): boolean {
  try {
    return Capacitor.isNativePlatform()
  } catch {
    return false
  }
}

/** 启用移动 App 壳层与竖屏房态盘的统一口径：Capacitor 原生 App 或手机窄屏（≤767px） */
export function useIsMobileApp(): boolean {
  const [narrow, setNarrow] = useState(() =>
    typeof window !== 'undefined' ? window.matchMedia(MOBILE_MQ).matches : false,
  )
  useEffect(() => {
    if (isNativeApp()) return
    const mq = window.matchMedia(MOBILE_MQ)
    const onChange = () => setNarrow(mq.matches)
    onChange()
    mq.addEventListener?.('change', onChange)
    return () => mq.removeEventListener?.('change', onChange)
  }, [])
  return isNativeApp() || narrow
}

/** 同步 Android 原生状态栏底色与文字图标深浅（随深浅主题联动） */
export function syncNativeStatusBar(resolved: 'light' | 'dark') {
  if (!isNativeApp()) return
  void StatusBar.setStyle({ style: resolved === 'dark' ? Style.Dark : Style.Light }).catch(() => {})
  void StatusBar.setBackgroundColor({ color: resolved === 'dark' ? '#1c1c1e' : '#ffffff' }).catch(() => {})
}

/** 轻触感反馈（空白格点选 / 长按进调房 / 设净成功） */
export function hapticLight() {
  if (!isNativeApp()) return
  void Haptics.impact({ style: ImpactStyle.Light }).catch(() => {})
}

/** 主动收起软键盘（打开验证码/全屏弹层前调用，避免视口被输入法压矮裁切弹窗） */
export function hideNativeKeyboard() {
  if (typeof document !== 'undefined') {
    const active = document.activeElement
    if (active instanceof HTMLElement) active.blur()
  }
  if (!isNativeApp()) return
  void Keyboard.hide().catch(() => {})
}

/* ==================== Android 硬件/手势返回键 LIFO 栈 ==================== */
type BackHandler = () => boolean | void
const backStack: { id: number; fn: BackHandler }[] = []
let nextHandlerId = 1

export function pushBackHandler(fn: BackHandler): () => void {
  const id = nextHandlerId++
  backStack.push({ id, fn })
  return () => {
    const idx = backStack.findIndex(x => x.id === id)
    if (idx >= 0) backStack.splice(idx, 1)
  }
}

/** 声明式注册返回键拦截（弹窗/抽屉/选格态/调房态打开时自动压栈，关闭自动出栈） */
export function useBackHandler(active: boolean, onBack: () => void) {
  useEffect(() => {
    if (!active) return
    return pushBackHandler(() => {
      onBack()
      return true
    })
  }, [active, onBack])
}

/** 绑定全局 Capacitor backButton 监听（在 MobileShell 挂载一次） */
export function bindAndroidBackButton(fallback: () => void): () => void {
  if (!isNativeApp()) return () => {}
  const handlePromise = CapApp.addListener('backButton', () => {
    for (let i = backStack.length - 1; i >= 0; i--) {
      const handled = backStack[i].fn()
      if (handled !== false) return
    }
    fallback()
  })
  return () => {
    void handlePromise.then(h => h.remove()).catch(() => {})
  }
}

export function exitNativeApp() {
  if (!isNativeApp()) return
  void CapApp.exitApp().catch(() => {})
}
