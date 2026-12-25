import { useEffect } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { useToast } from './ui'

/**
 * 渠道同步刷新：美团同步插件在本页以页面身份写入（建单 / 取消 / 更正姓名）后，
 * 向 window 派发 `pms:ota-sync` 事件；这里让所有查询失效，当前页面立即重拉，
 * 并 toast 一句发生了什么——前台不用手动刷新就能看到新单。AppShell 挂载，无界面。
 */
const OTA_AFFECTED_KEYS = [
  ['board'],
  ['rooms'],
  ['reservations'],
  ['reservation-status-counts'],
  ['billing-list'],
  ['billing-modal'],
  ['dashboard'],
  ['hourly-overtime'],
  ['fd-arrivals'],
  ['fd-inhouse'],
] as const

export default function OtaSyncListener() {
  const qc = useQueryClient()
  const toast = useToast()
  useEffect(() => {
    const onSync = (e: Event) => {
      const raw = (e as CustomEvent<{ message?: unknown }>).detail?.message
      const msg = typeof raw === 'string' ? raw.trim() : ''
      for (const queryKey of OTA_AFFECTED_KEYS) {
        qc.invalidateQueries({ queryKey })
      }
      if (msg) toast(msg)
    }
    window.addEventListener('pms:ota-sync', onSync)
    return () => window.removeEventListener('pms:ota-sync', onSync)
  }, [qc, toast])
  return null
}
